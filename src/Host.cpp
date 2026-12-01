#include "Host.h"

#include <cstring>

#include "Protocol.h"
#include "State.h"
#include "System.h"

namespace host {
namespace {

uint32_t lease = kDefaultLeaseMs;
uint32_t lastHostMs = 0;  // last request start or end

bool held = false;
uint32_t holdUntilMs = 0;

// Nonce of the last hello since the line state last changed, and of the
// session that enabled the system ("" = none, or a terminal without hello).
char session[kMaxNonceLen + 1] = "";
char owner[kMaxNonceLen + 1] = "";

uint32_t offs = 0;
Off lastOffWhy = Off::kNone;
uint32_t lastOffMs = 0;

// USB line state when the running request was dispatched.
uint32_t lineMsAtDispatch = 0;

// A hold that has run out still counts until tick() clears it; handlers
// (which run between ticks) use this instead of `held`.
bool holdActive() { return held && (int32_t)(millis() - holdUntilMs) < 0; }

void shutdown(Off why) {
  // Outputs first; the log line can wait for the teardown.
  const uint32_t idleMs = millis() - lastHostMs;
  system_::setEnabled(false, why);
  switch (why) {
    case Off::kLease:
      protocol::logf("WARNING: no request for %lu ms (lease %lu ms); system disabled",
                     (unsigned long)idleMs, (unsigned long)lease);
      break;
    case Off::kHoldExpired:  // dropped unless an observer has the port
      protocol::logf("WARNING: hold expired; system disabled");
      break;
    default:  // kPortClosed: nobody to tell (the next hello reports it)
      break;
  }
}

const char* reasonText(Off why) {
  switch (why) {
    case Off::kHost: return "disabled by the host";
    case Off::kLease: return "lease expired: no request in time";
    case Off::kPortClosed: return "the host closed the port";
    case Off::kTakeover: return "taken over by a new session";
    case Off::kImaging: return "image sequence timed out";
    case Off::kHoldExpired: return "hold expired";
    case Off::kNone: break;
  }
  return "";
}

}  // namespace

void beginRequest() {
  lastHostMs = millis();
  lineMsAtDispatch = usb_cdc_line_rtsdtr_millis;
}

void endRequest() { lastHostMs = millis(); }

void onLineStateChange() {
  session[0] = '\0';
  lease = kDefaultLeaseMs;
}

void tick() {
  const uint32_t now = millis();
  if (held && (int32_t)(now - holdUntilMs) >= 0) {
    // The normal rules apply again, the lease counting from now: the host
    // that owns the board, still connected, keeps it on.
    held = false;
    lastHostMs = now;
    // Only the session that owns the board keeps it (an observer does not).
    if (gSystemEnabled && (!Serial.dtr() || strcmp(session, owner) != 0)) {
      shutdown(Off::kHoldExpired);
      return;
    }
  }
  if (!gSystemEnabled || held) return;
  if (!Serial.dtr()) {
    shutdown(Off::kPortClosed);
  } else if (now - lastHostMs > lease) {
    shutdown(Off::kLease);
  }
}

bool enableAllowed() {
  if (holdActive() || Serial.dtr()) return true;
  protocol::fault("no host has the port open (DTR low); send hold/<ms> first to run without "
                  "a host");
  return false;
}

void claim() {
  strlcpy(owner, session, sizeof(owner));
  if (session[0] != '\0') protocol::ensureSession();  // an observer enabling
}

void noteOff(Off why) {
  owner[0] = '\0';
  held = false;
  if (why == Off::kNone) return;
  offs++;
  lastOffWhy = why;
  lastOffMs = millis();
}

PrevOwner hello(const char* nonce, uint32_t leaseMs, int mode) {
  PrevOwner prev = PrevOwner::kNone;
  if (gSystemEnabled) {
    prev = (owner[0] != '\0' && strcmp(owner, nonce) == 0) ? PrevOwner::kThisSession
                                                           : PrevOwner::kOther;
  }
  strlcpy(session, nonce, sizeof(session));
  if (mode == 2) return prev;  // observe: no ownership, nor replay check
  protocol::beginSession();
  if (mode == 0 && prev == PrevOwner::kOther) system_::setEnabled(false, Off::kTakeover);
  if (mode == 1 && gSystemEnabled) claim();
  held = false;
  if (leaseMs != 0) lease = leaseMs;
  lastHostMs = millis();
  return prev;
}

void setLease(uint32_t ms) {
  lease = ms;
  lastHostMs = millis();
}

void setHold(uint32_t ms) {
  held = ms != 0;
  holdUntilMs = millis() + ms;
  lastHostMs = millis();
}

uint32_t leaseMs() { return lease; }

uint32_t holdLeftMs() {
  if (!held) return 0;
  const int32_t left = (int32_t)(holdUntilMs - millis());
  return left > 0 ? (uint32_t)left : 0;
}

uint32_t offCount() { return offs; }

Off lastOff() { return lastOffWhy; }

uint32_t lastOffAgeMs() { return offs == 0 ? 0 : millis() - lastOffMs; }

void describeLastOff(char* buf, size_t size) {
  if (offs == 0) {
    buf[0] = '\0';
    return;
  }
  snprintf(buf, size, "%s, %.1f s ago", reasonText(lastOffWhy), lastOffAgeMs() / 1000.0);
}

bool abortRequested() {
  if (holdActive()) return false;
  if (Serial.dtr() && usb_cdc_line_rtsdtr_millis == lineMsAtDispatch) return false;
  protocol::fault("aborted: the host closed the port");
  return true;
}

}  // namespace host
