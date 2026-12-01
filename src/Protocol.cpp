#include "Protocol.h"

#include <cstdarg>
#include <cstdlib>
#include <cstring>

#include "Host.h"

namespace protocol {
namespace {

constexpr char kCancel = 0x18;  // Ctrl-X
constexpr uint32_t kMaxTag = 0x7FFFFFFF;
constexpr uint32_t kReplayWindow = 1ul << 30;
// Serial.write never blocks with this much free: availableForWrite() leaves
// out the buffer being filled, and transfers complete in order.
constexpr size_t kTxChunk = 4096;
constexpr uint32_t kTxWaitMs = 50;

char rxBuf[kMaxLineBytes];
size_t rxLen = 0;
bool rxOverflow = false;

// Set by parse(): fields[0] is the tag, fields[1] the command, fields[2..]
// the arguments, all null-terminated in place inside rxBuf.
const char* fields[kMaxFields];
size_t fieldCount = 0;
uint32_t requestTag = 0;

// USB line state (DTR/RTS) as last seen; any change is a new opener or the
// last close.
uint32_t seenLineMs = 0;
uint8_t seenLine = 0;

// Replay check, from a hello until the line state changes. Hellos are exempt
// until the session's first other request: a hello an earlier opener left
// queued must not lock out the new opener's.
bool sessionActive = false;
bool sessionWorking = false;
uint32_t lastTag = 0;

uint32_t nDiscarded = 0;
uint32_t nTxDropped = 0;
uint32_t nReplayed = 0;
uint32_t nJunk = 0;         // untagged lines since the last junk log
uint32_t junkLogMs = 0;
bool junkLogged = false;

// The reply under construction; DMAMEM keeps 32 kB out of the fast RAM.
DMAMEM char txBuf[kMaxReplyBytes];
size_t txLen = 0;
bool txOpen = false;
bool txOverflow = false;
// Set when the host stopped draining for kTxWaitMs: later lines are dropped
// at once until it drains again or a new opener arrives.
bool txStalled = false;

bool hasReplied = false;

char faultBuf[256];
bool faultSet = false;

void discardPartialLine() {
  if (rxLen > 0) nDiscarded++;
  rxLen = 0;
  rxOverflow = false;
}

void checkLineState() {
  const uint32_t ms = usb_cdc_line_rtsdtr_millis;
  const uint8_t state = usb_cdc_line_rtsdtr;
  if (ms == seenLineMs && state == seenLine) return;
  seenLineMs = ms;
  seenLine = state;
  if (state & USB_SERIAL_DTR) {
    // A new opener: a partial line belongs to the previous one. (At the last
    // close the line is kept: a one-shot writer's bytes were all sent first.)
    discardPartialLine();
    txStalled = false;
  }
  sessionActive = false;
  sessionWorking = false;
  host::onLineStateChange();
}

// "$<1-10 digits>/", value 1..kMaxTag.
bool leadingTag(const char* s, uint32_t& tag) {
  if (s[0] != '$') return false;
  uint64_t v = 0;
  size_t n = 0;
  for (const char* p = s + 1; *p >= '0' && *p <= '9'; p++) {
    if (++n > 10) return false;
    v = v * 10 + (uint64_t)(*p - '0');
  }
  if (n == 0 || s[1 + n] != '/' || v == 0 || v > kMaxTag) return false;
  tag = (uint32_t)v;
  return true;
}

// Splits rxBuf on '/' in place. Returns false on structural problems.
bool parse() {
  fieldCount = 0;
  char* p = rxBuf + 1;  // skip '$'
  while (true) {
    if (fieldCount >= kMaxFields) return false;
    fields[fieldCount++] = p;
    char* slash = strchr(p, '/');
    if (slash == nullptr) break;
    *slash = '\0';
    p = slash + 1;
  }
  return fieldCount >= 2 && fields[1][0] != '\0';
}

void noteJunk() {
  nJunk++;
  const uint32_t now = millis();
  if (junkLogged && now - junkLogMs < 1000) return;
  logf("ERROR: dropped %lu malformed line(s) (a request is a dollar sign, a tag, then "
       "/<command>...)", (unsigned long)nJunk);
  nJunk = 0;
  junkLogMs = now;
  junkLogged = true;
}

// A complete line in rxBuf. Returns true if it is a request to dispatch.
bool acceptLine(bool overflowed) {
  uint32_t tag;
  if (!leadingTag(rxBuf, tag)) {
    if (strncmp(rxBuf, "$0/", 3) != 0) noteJunk();  // else our own log, echoed
    return false;
  }
  requestTag = tag;
  if (overflowed) {
    replyErr("request too long");
    return false;
  }
  if (!parse()) {
    replyErr("malformed request");
    return false;
  }
  const char* cmd = fields[1];
  if (strcmp(cmd, "ok") == 0 || strcmp(cmd, "err") == 0 || strcmp(cmd, "log") == 0) {
    return false;  // a reply, echoed
  }
  // Once the session has done anything, a hello is checked too, so an old
  // one cannot rewind the window (the driver's resent and reconnecting
  // hellos carry on its tag count).
  const bool hello = strcmp(cmd, "hello") == 0;
  if (sessionActive && (sessionWorking || !hello)) {
    const uint32_t d = tag >= lastTag ? tag - lastTag : tag + (kMaxTag - lastTag);
    if (d == 0 || d >= kReplayWindow) {
      nReplayed++;
      return false;
    }
    lastTag = tag;
  }
  if (sessionActive && !hello) sessionWorking = true;
  return true;
}

// Room for n bytes in the USB buffers. Waits up to kTxWaitMs for the host to
// drain them, once: after a timeout it fails at once until room reappears.
bool txRoom(size_t n) {
  if ((size_t)Serial.availableForWrite() >= n) {
    txStalled = false;
    return true;
  }
  if (txStalled) return false;
  const uint32_t start = millis();
  while (millis() - start < kTxWaitMs) {
    if (!Serial.dtr()) return false;
    yield();
    if ((size_t)Serial.availableForWrite() >= n) return true;
  }
  txStalled = true;
  return false;
}

// Sends one or more whole lines. Nothing is queued without a reader.
void emit(const char* buf, size_t len) {
  if (!Serial.dtr()) {
    nTxDropped++;
    return;
  }
  for (size_t off = 0; off < len;) {
    const size_t n = min(len - off, kTxChunk);
    if (!txRoom(n)) {
      nTxDropped++;
      return;
    }
    Serial.write((const uint8_t*)buf + off, n);
    off += n;
  }
  // Skip the core's 75 us flush timer, unless more requests are queued:
  // their replies then share USB packets.
  if (Serial.available() == 0) Serial.send_now();
}

// Appends to the reply; one byte stays free for the '\n'.
void put(const char* s, size_t n) {
  if (txOverflow || txLen + n > kMaxReplyBytes - 1) {
    txOverflow = true;
    return;
  }
  memcpy(txBuf + txLen, s, n);
  txLen += n;
}

void put(const char* s) { put(s, strlen(s)); }

void beginReply(const char* kind) {
  txLen = 0;
  txOverflow = false;
  txOpen = true;
  char buf[16];
  const int n = snprintf(buf, sizeof(buf), "$%lu/", (unsigned long)requestTag);
  put(buf, (size_t)n);
  put(kind);
  hasReplied = true;
}

}  // namespace

bool poll() {
  while (true) {
    // Once per batch, not per byte: a line state change (a USB control
    // request) always arrives before any byte the new opener sends.
    checkLineState();
    int n = Serial.available();
    if (n <= 0) return false;
    while (n-- > 0) {
      const char c = (char)Serial.read();
      if (c == '\r') continue;
      if (c == kCancel) {
        discardPartialLine();
        continue;
      }
      if (c == '$') discardPartialLine();
      if (c != '\n') {
        if (rxLen < kMaxLineBytes - 1) {
          rxBuf[rxLen++] = c;
        } else {
          rxOverflow = true;
        }
        continue;
      }
      // Full line received.
      rxBuf[rxLen] = '\0';
      const bool overflowed = rxOverflow;
      const bool blank = rxLen == 0;
      rxLen = 0;
      rxOverflow = false;
      if (!blank && acceptLine(overflowed)) return true;
    }
  }
}

const char* command() { return fields[1]; }

size_t argCount() { return fieldCount - 2; }

const char* argRaw(size_t i) {
  return (i < argCount()) ? fields[2 + i] : nullptr;
}

int32_t argInt(size_t i) {
  const char* s = argRaw(i);
  if (s == nullptr) {
    fault("missing argument %u for %s", (unsigned)i, command());
    return 0;
  }
  char* end = nullptr;
  const long v = strtol(s, &end, 10);
  if (end == s || *end != '\0') {
    fault("argument %u of %s: expected integer, got '%s'", (unsigned)i, command(), s);
    return 0;
  }
  return (int32_t)v;
}

float argFloat(size_t i) {
  const char* s = argRaw(i);
  if (s == nullptr) {
    fault("missing argument %u for %s", (unsigned)i, command());
    return 0.0f;
  }
  char* end = nullptr;
  const float v = strtof(s, &end);
  if (end == s || *end != '\0') {
    fault("argument %u of %s: expected float, got '%s'", (unsigned)i, command(), s);
    return 0.0f;
  }
  return v;
}

bool argBool(size_t i) {
  const char* s = argRaw(i);
  if (s == nullptr) {
    fault("missing argument %u for %s", (unsigned)i, command());
    return false;
  }
  if (strcmp(s, "0") == 0) return false;
  if (strcmp(s, "1") == 0) return true;
  fault("argument %u of %s: expected 0 or 1, got '%s'", (unsigned)i, command(), s);
  return false;
}

void beginSession() {
  sessionActive = true;
  sessionWorking = false;
  lastTag = requestTag;
}

void ensureSession() {
  if (sessionActive) return;
  sessionActive = true;
  sessionWorking = true;
  lastTag = requestTag;
}

uint32_t discardedLines() { return nDiscarded; }
uint32_t droppedLines() { return nTxDropped; }
uint32_t replayedLines() { return nReplayed; }

void beginOk() { beginReply("ok"); }

void addInt(int32_t v) {
  char buf[16];
  const int n = snprintf(buf, sizeof(buf), "/%ld", (long)v);
  put(buf, (size_t)n);
}

void addUint(uint32_t v) {
  char buf[16];
  const int n = snprintf(buf, sizeof(buf), "/%lu", (unsigned long)v);
  put(buf, (size_t)n);
}

void addFloat(float v) {
  char buf[32];
  const int n = snprintf(buf, sizeof(buf), "/%.7g", (double)v);
  put(buf, (size_t)n);
}

void addStr(const char* s) {
  put("/", 1);
  put(s);
}

void endReply() {
  if (!txOpen) return;
  txOpen = false;
  if (txOverflow) {
    beginReply("err/reply too long");
    txOpen = false;
  }
  txBuf[txLen++] = '\n';
  emit(txBuf, txLen);
}

void endPendingReply() { endReply(); }

void replyOk() {
  beginOk();
  endReply();
}

void replyErr(const char* msg) {
  beginReply("err/");
  put(msg);
  endReply();
}

bool replied() { return hasReplied; }

void beginRequestCycle() {
  hasReplied = false;
  faultSet = false;
}

void fault(const char* fmt, ...) {
  if (faultSet) return;  // keep the first, most specific fault
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(faultBuf, sizeof(faultBuf), fmt, ap);
  va_end(ap);
  faultSet = true;
}

bool faultPending() { return faultSet; }

const char* faultMessage() { return faultBuf; }

void clearFault() { faultSet = false; }

void logf(const char* fmt, ...) {
  if (!Serial.dtr()) {  // nobody to read it; the hello reply counts it
    nTxDropped++;
    return;
  }
  char buf[300] = "$0/log/";
  constexpr size_t kPrefix = 7;
  constexpr size_t kRoom = sizeof(buf) - kPrefix - 1;  // one byte for '\n'
  va_list ap;
  va_start(ap, fmt);
  const int n = vsnprintf(buf + kPrefix, kRoom, fmt, ap);
  va_end(ap);
  size_t len = kPrefix + (n < 0 ? 0 : min((size_t)n, kRoom - 1));
  buf[len++] = '\n';
  emit(buf, len);
}

}  // namespace protocol
