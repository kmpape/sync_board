#pragma once

#include "Host.h"

// System-level orchestration: the enable/disable sequence and soft resets.
// (Named system_ because <cstdlib> owns ::system.)

namespace system_ {

// Enable: brings up buses and IO, applies the stored GPIO config, resets the
// LED driver, and starts trigger detection. Disable: stops all activity,
// puts every output into a safe state, and powers down expansion chips.
// Both are no-ops when already in the requested state.
//
// The heartbeat stops at disable, and the SyncBoard's watchdog (STWD100NY,
// timeout 1.12-2.24 s) only drops HB to the attached boards once it times
// out. So enable first waits until the heartbeat has been off for 2.5 s,
// which guarantees they saw the drop, then pumps it for 0.32 s, which
// guarantees HB is back up (the watchdog ignores the heartbeat for up to
// 0.28 s at a time while it is stopped). It faults instead if the host goes
// meanwhile (host::abortRequested). Disable returns at once.
//
// why is recorded for the host (Host.h); it only matters for disable.
void setEnabled(bool enable, host::Off why = host::Off::kHost);

// The unconditional safe-state pass run once from setup(): pin states after
// reset/reflash are unknown, so this always performs the full teardown.
void bootSafeState();

// Soft reset of all configuration (GPIOs, signals, image sequence, LED
// levels) — equivalent to a power cycle, minus the EEPROM. Leaves the
// system disabled.
void resetConfig();

}  // namespace system_
