#pragma once
#include <Arduino.h>

// Host liveness. The board only stays enabled while a host is demonstrably
// connected; anything else turns it off with the normal teardown:
//
//   port closed  no process has the USB port open (DTR low)      at once
//   lease        no well-formed request for leaseMs              5 s default
//   hold expired an explicit hold ran out, unless the session that owns the
//                board is still connected
//
// A request's own run time never counts against the lease: it is stamped
// both when dispatch starts and when the handler returns. Partial lines,
// junk and echoed replies are not activity.
//
// The only way to stay enabled with no host is a hold (hold/<ms>), and every
// hold expires. While held, the port-closed rule, the lease, the enable guard
// and abortRequested() are all disarmed. When it runs out the board turns
// off, unless the session that enabled it (or adopted it) is still connected:
// then the rules apply again, the lease counting from then.
//
// Sessions: a driver sends hello/<nonce>/<lease_ms>/<mode> first. The nonce
// names its session; enable makes that session the owner. Mode 0 (take over)
// turns off a board some other session left enabled, mode 1 (adopt) keeps it
// on, mode 2 (observe) changes nothing. Modes 0 and 1 end a hold and turn
// on the replay check (Protocol.h). Every DTR/RTS change (a new opener, or
// the last close) ends the session and restores the default lease.

namespace host {

// Why the system last turned off. Values are part of the wire protocol.
enum class Off : uint8_t {
  kNone = 0,         // boot (not counted)
  kHost = 1,         // disable or resetConfig
  kLease = 2,        // no request for leaseMs
  kPortClosed = 3,   // DTR dropped: the host closed the port or died
  kTakeover = 4,     // a new session's hello (mode 0)
  kImaging = 5,      // image sequence timeout
  kHoldExpired = 6,  // a hold ran out
};

constexpr uint32_t kDefaultLeaseMs = 5000;
constexpr uint32_t kMinLeaseMs = 250;
constexpr uint32_t kMaxLeaseMs = 600000;
constexpr uint32_t kMinHoldMs = 1000;
constexpr uint32_t kMaxHoldMs = 12ul * 3600 * 1000;
// Holds longer than this get a warning on the log channel.
constexpr uint32_t kHoldWarnMs = 5ul * 60 * 1000;
// Session nonces: 1..20 decimal digits.
constexpr size_t kMaxNonceLen = 20;

// What a hello found, for its reply.
enum class PrevOwner : uint8_t { kNone = 0, kThisSession = 1, kOther = 2 };

// Called by dispatch() around every well-formed request.
void beginRequest();
void endRequest();

// Called by protocol::poll() when the USB line state (DTR/RTS) changes.
void onLineStateChange();

// The three rules above; call on every loop pass.
void tick();

// cmdEnable: faults and returns false when no host has the port open and
// the board is not held (a dead client's queued enable).
bool enableAllowed();
// After a successful enable: the current session becomes the owner.
void claim();

// Recorded by system_::setEnabled at every off transition.
void noteOff(Off why);

// hello/<nonce>/<lease>/<mode>; leaseMs 0 keeps the current lease. May turn
// the system off (mode 0). Returns what it found.
PrevOwner hello(const char* nonce, uint32_t leaseMs, int mode);
void setLease(uint32_t ms);
// 0 releases; otherwise kMinHoldMs..kMaxHoldMs (callers range-check).
void setHold(uint32_t ms);

uint32_t leaseMs();
uint32_t holdLeftMs();
uint32_t offCount();
Off lastOff();
uint32_t lastOffAgeMs();  // 0 if never off since boot

// "<reason>, 12.4 s ago" for the last off transition, or "" if none.
void describeLastOff(char* buf, size_t size);

// For long handlers: true when the host that sent the running request has
// gone (the port closed, or a different process opened it) and the board is
// not held. It then records the fault "aborted: ..." itself; the handler
// only cleans up and returns.
bool abortRequested();

}  // namespace host
