#include "System.h"

#include <Arduino.h>

#include "Imaging.h"
#include "Io.h"
#include "Leds.h"
#include "Magnet.h"
#include "Screener.h"
#include "Signals.h"
#include "State.h"

bool gSystemEnabled = false;
bool gLedAttached = false;
bool gMagnetAttached = false;
bool gScreenerAttached = false;

namespace system_ {

namespace {

// Longer than the watchdog's maximum timeout (2.24 s), plus time for the
// attached boards to power down.
constexpr uint32_t kHeartbeatOffMs = 2500;
// With the heartbeat stopped, the watchdog asserts its output (clearing the
// HB latch, which then ignores heartbeat edges) for 140-280 ms every
// 1.12-2.24 s. Pumping the heartbeat for longer than that at enable makes
// sure HB is up, for the boards' rails, when enable returns.
constexpr uint32_t kHeartbeatOnMs = 320;

// When the teardown last stopped the heartbeat (io::configure pulses it).
uint32_t heartbeatStoppedMs = 0;

void teardownToSafeState(host::Off why) {
  // Stop all activity first so nothing re-drives an output mid-shutdown.
  signals::stopAll();
  imaging::hardReset();
  leds::allOff();
  io::configure(false);
  leds::reset(false);
  magnet::invalidateSetup();  // its control pins were just torn down
  screener::invalidateSetup();
  heartbeatStoppedMs = millis();
  gSystemEnabled = false;
  host::noteOff(why);
}

}  // namespace

void setEnabled(bool enable, host::Off why) {
  if (enable == gSystemEnabled) return;  // reconfiguring a live system would
                                         // glitch it
  if (enable) {
    // Let attached boards see the heartbeat drop since the last disable.
    while (millis() - heartbeatStoppedMs < kHeartbeatOffMs) {
      if (host::abortRequested()) return;
      delay(1);
    }
    io::configure(true);
    if (!io::waitServiced(kHeartbeatOnMs)) {  // the host has gone
      teardownToSafeState(host::Off::kNone);
      return;
    }
    imaging::latchTriggerBaseline();
    if (gLedAttached) leds::reset(true);
    gSystemEnabled = true;
  } else {
    teardownToSafeState(why);
  }
}

void bootSafeState() { teardownToSafeState(host::Off::kNone); }

void resetConfig() {
  setEnabled(false);
  imaging::resetSequenceConfig();
  io::resetGpioConfig();
  signals::resetAll();
}

}  // namespace system_
