#pragma once
#include <Arduino.h>

// Serial wire protocol, v2.
//
// Every message is one ASCII line terminated by '\n' (a trailing '\r' is
// ignored). Fields are separated by '/'.
//
//   request : $<tag>/<command>[/<arg>...]
//   reply   : $<tag>/ok[/<value>...]        exactly one reply per request
//             $<tag>/err/<message>          message may itself contain '/'
//   async   : $0/log/<text>                 unsolicited; informational only
//
// <tag> is a positive integer (1..2147483647, plain digits) chosen by the
// host and echoed verbatim, so the host can always match a reply to its
// request. Tag 0 is reserved for unsolicited output.
//
// Argument conventions: integers in decimal, booleans as 0/1, floats in any
// strtof-compatible form (replies use %.7g).
//
// Framing rules, so that a stale or garbled line can never run:
// - '$' is reserved: it always starts a new line, discarding any partial
//   one. No argument or firmware string may contain it.
// - Ctrl-X (CAN, 0x18) discards the partial line, for hand typing.
// - A new opener of the port (DTR raised) discards the partial line the
//   previous one left.
// - Lines starting "$0/", and ok/err/log lines, are our own output echoed
//   back by a cooked-mode terminal: dropped silently.
// - A tagged line that is too long or malformed gets an err on its tag;
//   untagged junk is logged at most once a second.
// - After a hello that takes over or adopts (Host.h), or once a session that
//   only observed enables the board, tags must increase until the line state
//   changes: a request whose tag is not 1..2^30 ahead of the last one is a
//   replay and is dropped silently. Hellos are exempt until the session's
//   first other request, so that one an earlier opener left queued cannot
//   lock out the next.
//
// The host must assert DTR (every serial library does by default): the
// board turns itself off when DTR drops, and sends nothing while it is low.
//
// Replies are built in RAM and sent whole, or not at all: no reader (DTR
// low), or a reader that stops draining for 50 ms, drops the line instead of
// blocking or truncating it. Only a reply over 4 kB (readSignal) can be cut
// short, and only if the host stops reading part way through.

namespace protocol {

// Sized for the largest request: a full signal upload of 2000 value/timing
// pairs is ~50 kB. Static allocation; the Teensy 4.1 has RAM to spare.
constexpr size_t kMaxLineBytes = 64 * 1024;
constexpr size_t kMaxFields = 2 + 2 * 2000 + 8;
// The largest reply: readSignal's 2000 values at up to 15 characters each.
constexpr size_t kMaxReplyBytes = 32 * 1024;

// ---- Receiving -------------------------------------------------------------

// Pump the serial port. Returns true once a complete request line has been
// assembled and parsed; the accessors below are then valid until the next
// call. Malformed lines are answered with an err reply internally.
bool poll();

const char* command();
size_t argCount();

// Argument accessors. On a missing or malformed argument they record a fault
// (see below) and return a dummy value, so handlers can read all arguments
// first and check faultPending() once.
int32_t argInt(size_t i);
float argFloat(size_t i);
bool argBool(size_t i);
const char* argRaw(size_t i);  // no validation; nullptr if missing

// Called by a hello: the replay check starts at the current request's tag
// and stays on until the line state next changes. ensureSession() starts it
// only if it is off (an observing session that enables the board).
void beginSession();
void ensureSession();

// Counters for the hello reply.
uint32_t discardedLines();  // partial lines dropped (restart, cancel, new opener)
uint32_t droppedLines();    // output lines not sent (no reader, or it stalled)
uint32_t replayedLines();   // requests dropped by the replay check

// ---- Replying --------------------------------------------------------------

// A reply is built with beginOk / add* / endReply, or the one-shot helpers,
// and goes out whole at endReply. The dispatcher uses replied() to guarantee
// the one-reply-per-request invariant, and endPendingReply() to finish a
// reply a handler began but did not end.
void beginOk();
void addInt(int32_t v);
void addUint(uint32_t v);
void addFloat(float v);
void addStr(const char* s);
void endReply();
void endPendingReply();

void replyOk();                 // "$tag/ok"
void replyErr(const char* msg); // "$tag/err/msg"
bool replied();
void beginRequestCycle();       // clears replied + fault state before dispatch

// ---- Faults ----------------------------------------------------------------

// Deep code reports problems with fault(); the dispatcher turns a pending
// fault into the err reply for the current request. Only the first fault per
// request is kept. Outside a request cycle, use logf for async errors.
void fault(const char* fmt, ...);
bool faultPending();
const char* faultMessage();
void clearFault();

// ---- Async output ----------------------------------------------------------

// "$0/log/<text>". The only legitimate way to print anything that is not a
// reply; never use Serial.print directly elsewhere.
void logf(const char* fmt, ...);

}  // namespace protocol
