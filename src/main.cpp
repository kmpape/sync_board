// SyncBoard firmware: command dispatch and the main loop.
//
// Everything here is a thin protocol layer; the actual behaviour lives in
// the subsystem modules (Io, Leds, Magnet, Screener, FieldSensor, AirSensor,
// Signals, Imaging, System).

#include <Arduino.h>

#include "AirSensor.h"
#include "Calibration.h"
#include "Chips.h"
#include "FieldSensor.h"
#include "Host.h"
#include "Imaging.h"
#include "Io.h"
#include "Leds.h"
#include "Magnet.h"
#include "Pins.h"
#include "Protocol.h"
#include "Screener.h"
#include "Signals.h"
#include "State.h"
#include "System.h"
#include "digitalWriteFast.h"

namespace {

using protocol::argBool;
using protocol::argFloat;
using protocol::argInt;
using protocol::fault;
using protocol::faultPending;

constexpr uint32_t kHeartbeatPeriodMs = 100;

bool requireEnabled() {
  if (!gSystemEnabled) {
    char why[80];
    host::describeLastOff(why, sizeof(why));
    if (why[0] != '\0') {
      fault("system is disabled (%s); send 'enable' first", why);
    } else {
      fault("system is disabled; send 'enable' first");
    }
    return false;
  }
  return true;
}

bool requireDisabled() {
  if (gSystemEnabled) {
    fault("not allowed while the system is enabled; send 'disable' first");
    return false;
  }
  return true;
}

bool requireLed() {
  if (!requireEnabled()) return false;
  if (!gLedAttached) {
    fault("LED board not attached (send attachLed/1 before enabling)");
    return false;
  }
  return true;
}

bool requireScreener() {
  if (!requireEnabled()) return false;
  if (!gScreenerAttached) {
    fault("screener board not attached (send attachScreener/1 before enabling)");
    return false;
  }
  return true;
}

// ---- Host session (Host.h) ---------------------------------------------------

bool validLease(int32_t ms) {
  if (ms < (int32_t)host::kMinLeaseMs || ms > (int32_t)host::kMaxLeaseMs) {
    fault("lease must be %lu..%lu ms", (unsigned long)host::kMinLeaseMs,
          (unsigned long)host::kMaxLeaseMs);
    return false;
  }
  return true;
}

// hello/<nonce>[/<lease_ms>[/<mode>]]: opens a session. Mode 0 takes over
// (turning off a board another session left enabled), 1 adopts it, 2 only
// observes. The reply reports what the board was doing before.
void cmdHello() {
  const char* nonce = protocol::argRaw(0);
  const size_t len = nonce != nullptr ? strlen(nonce) : 0;
  if (len == 0 || len > host::kMaxNonceLen || strspn(nonce, "0123456789") != len) {
    fault("hello needs a nonce of 1..%u digits", (unsigned)host::kMaxNonceLen);
    return;
  }
  const bool hasLease = protocol::argCount() > 1;
  const int32_t lease = hasLease ? argInt(1) : 0;
  const int32_t mode = protocol::argCount() > 2 ? argInt(2) : 0;
  if (faultPending() || (hasLease && !validLease(lease))) return;
  if (mode < 0 || mode > 2) {
    fault("hello mode %ld not recognised (0 take over, 1 adopt, 2 observe)", (long)mode);
    return;
  }
  const host::PrevOwner prev = host::hello(nonce, (uint32_t)lease, mode);
  protocol::beginOk();
  protocol::addStr("syncboard");
  protocol::addStr(kFirmwareVersion);
  protocol::addStr(nonce);
  protocol::addUint(millis());
  protocol::addInt(gSystemEnabled ? 1 : 0);
  protocol::addUint(host::leaseMs());
  protocol::addUint(host::holdLeftMs());
  protocol::addUint(host::offCount());
  protocol::addInt((int32_t)host::lastOff());
  protocol::addUint(host::lastOffAgeMs());
  protocol::addInt((int32_t)prev);
  protocol::addUint(protocol::droppedLines());
  protocol::addUint(protocol::discardedLines());
  protocol::addUint(protocol::replayedLines());
  protocol::endReply();
}

// Keepalive for an idle host: enabled, off count, last off reason.
void cmdKa() {
  protocol::beginOk();
  protocol::addInt(gSystemEnabled ? 1 : 0);
  protocol::addUint(host::offCount());
  protocol::addInt((int32_t)host::lastOff());
  protocol::endReply();
}

// lease[/<ms>]: how long the board stays enabled without a request.
void cmdLease() {
  if (protocol::argCount() > 0) {
    const int32_t ms = argInt(0);
    if (faultPending() || !validLease(ms)) return;
    host::setLease((uint32_t)ms);
  }
  protocol::beginOk();
  protocol::addUint(host::leaseMs());
  protocol::endReply();
}

// hold/<ms>: stay enabled with no host for up to ms (0 releases).
void cmdHold() {
  const int32_t ms = argInt(0);
  if (faultPending()) return;
  if (ms != 0 && (ms < (int32_t)host::kMinHoldMs || ms > (int32_t)host::kMaxHoldMs)) {
    fault("hold must be 0 (release) or %lu..%lu ms", (unsigned long)host::kMinHoldMs,
          (unsigned long)host::kMaxHoldMs);
    return;
  }
  if ((uint32_t)ms > host::kHoldWarnMs) {
    protocol::logf("WARNING: hold of %.1f min: the board stays enabled with no host until it "
                   "expires; is that really wanted? (hold/0 releases it)", ms / 60000.0);
  }
  host::setHold((uint32_t)ms);
  protocol::beginOk();
  protocol::addUint(host::holdLeftMs());
  protocol::endReply();
}

// ---- System ----------------------------------------------------------------

void cmdPing() {
  protocol::beginOk();
  protocol::addStr("syncboard");
  protocol::addStr(kFirmwareVersion);
  protocol::addUint(millis());
  protocol::endReply();
}

void cmdStatus() {
  protocol::beginOk();
  protocol::addInt(gSystemEnabled ? 1 : 0);
  protocol::addInt(gLedAttached ? 1 : 0);
  protocol::addInt(gMagnetAttached ? 1 : 0);
  protocol::addInt(imaging::syncMode());
  protocol::addInt(gScreenerAttached ? 1 : 0);
  protocol::addUint(host::leaseMs());
  protocol::addUint(host::holdLeftMs());
  protocol::addUint(host::offCount());
  protocol::addInt((int32_t)host::lastOff());
  protocol::addUint(host::lastOffAgeMs());
  protocol::endReply();
}

// Cheap poll target for hosts waiting on finite work to complete.
void cmdActivity() {
  uint32_t signalMask = 0;
  for (int i = 0; i < signals::kNumSignals; i++) {
    if (signals::isActive(i)) signalMask |= (1u << i);
  }
  protocol::beginOk();
  protocol::addUint(signalMask);
  protocol::addInt(imaging::sequenceRunning() ? 1 : 0);
  protocol::endReply();
}

void cmdEnable() {
  if (!host::enableAllowed()) return;
  system_::setEnabled(true);
  if (gSystemEnabled) host::claim();
}

void cmdDisable() {
  host::setHold(0);
  system_::setEnabled(false);
}
void cmdResetConfig() { system_::resetConfig(); }

void cmdFactoryReset() {
  calibration::factoryReset();
  protocol::logf("EEPROM cleared; all LED calibrations lost");
}

void cmdAttachLed() {
  const bool present = argBool(0);
  if (faultPending() || !requireDisabled()) return;
  gLedAttached = present;
}

void cmdAttachMagnet() {
  const bool present = argBool(0);
  if (faultPending() || !requireDisabled()) return;
  gMagnetAttached = present;
}

void cmdAttachScreener() {
  const bool present = argBool(0);
  if (faultPending() || !requireDisabled()) return;
  gScreenerAttached = present;
}

void cmdScanI2c() {
  if (!requireEnabled()) return;
  uint8_t found[16];
  const size_t n = chips::i2cScan(found, 16);
  protocol::beginOk();
  protocol::addUint((uint32_t)n);
  for (size_t i = 0; i < n; i++) protocol::addUint(found[i]);
  protocol::endReply();
}

// ---- Basic IO --------------------------------------------------------------

void cmdReadDi() {
  const int ch = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  const bool value = io::readDigitalIn(ch);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addInt(value ? 1 : 0);
  protocol::endReply();
}

void cmdWriteDo() {
  const int ch = argInt(0);
  const bool high = argBool(1);
  if (faultPending() || !requireEnabled()) return;
  io::writeDigitalOut(ch, high);
}

void cmdPulseDo() {
  const int ch = argInt(0);
  const float ms = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  io::pulseDigitalOut(ch, ms);
}

void cmdSetupGpio() {
  const int label = argInt(0);
  const bool enabled = argBool(1);
  const bool isInput = argBool(2);
  if (faultPending() || !requireDisabled()) return;
  if (gMagnetAttached && enabled && (label == 29 || label == 30 || label == 5 || label == 6)) {
    fault("GPIO29/30 carry the magnet board's enable/select lines while it is attached");
    return;
  }
  if (gScreenerAttached && enabled && (label == 31 || label == 7)) {
    fault("GPIO31 carries the screener board's RF switch line while it is attached");
    return;
  }
  const int index = io::gpioIndexFromLabel(label);
  if (index < 0) return;
  io::setGpioConfig(index, enabled, isInput);
}

void cmdWriteGpio() {
  const int label = argInt(0);
  const bool high = argBool(1);
  if (faultPending() || !requireEnabled()) return;
  const int index = io::gpioIndexFromLabel(label);
  if (index < 0) return;
  io::writeGpio(index, high);
}

void cmdReadGpio() {
  const int label = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  const int index = io::gpioIndexFromLabel(label);
  if (index < 0) return;
  const bool value = io::readGpio(index);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addInt(value ? 1 : 0);
  protocol::endReply();
}

void cmdReadAdc() {
  const int ch = argInt(0);
  // Optional second argument selects the board: 0 sync (default), 1 LED, 2 magnet.
  const int adcId = (protocol::argCount() >= 2) ? argInt(1) : 0;
  if (faultPending() || !requireEnabled()) return;
  const float volts = io::readAdcVolts(ch, adcId);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(volts);
  protocol::endReply();
}

void cmdSetDac() {
  const int ch = argInt(0);
  const float volts = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  io::setDacVolts(ch, volts);
}

void cmdSetSwitch() {
  const int ch = argInt(0);
  const float duty = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  io::setSwitch(ch, duty);
}

// ---- LEDs ------------------------------------------------------------------

void cmdCalibrateLed() {
  const int ch = argInt(0);
  const float maxCurrent = argFloat(1);
  if (faultPending() || !requireLed()) return;
  if (!(maxCurrent > 0.0f && maxCurrent <= 15.0f)) {
    fault("max current %.2f A out of range (0, 15]", (double)maxCurrent);
    return;
  }
  const leds::CalSweep* sweep = leds::calibrate(ch, maxCurrent);
  if (sweep == nullptr) return;  // fault pending
  protocol::beginOk();
  protocol::addFloat(sweep->turnOnV);
  protocol::addFloat(sweep->levelOneV);
  protocol::addFloat(sweep->fullScaleA);
  protocol::addInt(sweep->opticalOk ? 1 : 0);
  protocol::addInt(sweep->count);
  for (int i = 0; i < sweep->count; i++) {
    protocol::addFloat(sweep->setV[i]);
    protocol::addFloat(sweep->currentA[i]);
    protocol::addFloat(sweep->opticalMv[i]);
  }
  protocol::endReply();
}

void cmdSetLedLevel() {
  const int ch = argInt(0);
  const float level = argFloat(1);
  const int feedback = argInt(2);  // 0 = current, 1 = optical power
  if (faultPending() || !requireLed()) return;
  if (feedback != 0 && feedback != 1) {
    fault("feedback mode %d not recognised (0 = current, 1 = optical)", feedback);
    return;
  }
  leds::setLevel(ch, level, feedback == 0);
}

void cmdSwitchLed() {
  const int ch = argInt(0);
  const bool on = argBool(1);
  if (faultPending() || !requireLed()) return;
  leds::switchOn(ch, on);
}

void cmdSwitchLedTimed() {
  const int ch = argInt(0);
  const float ms = argFloat(1);
  if (faultPending() || !requireLed()) return;
  leds::switchTimed(ch, ms);
}

void cmdDisableLeds() {
  if (!requireLed()) return;
  leds::allOff();
}

void cmdMeasureLed() {
  const int ch = argInt(0);
  if (faultPending() || !requireLed()) return;
  float result[2];
  leds::measure(ch, result);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(result[0]);
  protocol::addFloat(result[1]);
  protocol::endReply();
}

void cmdMeasurePhotodiode() {
  const int ch = argInt(0);
  if (faultPending() || !requireLed()) return;
  const float mv = leds::measurePhotodiode(ch);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(mv);
  protocol::endReply();
}

void cmdGetLedSetup() {
  const int ch = argInt(0);
  if (faultPending() || !requireLed()) return;
  float result[4];
  leds::getSetup(ch, result);
  if (faultPending()) return;
  protocol::beginOk();
  for (int i = 0; i < 4; i++) protocol::addFloat(result[i]);
  protocol::endReply();
}

// ---- Magnet ----------------------------------------------------------------

void cmdSetupMagnet() {
  if (!requireEnabled()) return;
  magnet::setup();
}

void cmdEnableMagnet() {
  const bool on = argBool(0);
  if (faultPending() || !requireEnabled()) return;
  magnet::enable(on);
}

void cmdSelectMagnetOutput() {
  const bool nc = argBool(0);
  if (faultPending() || !requireEnabled()) return;
  magnet::selectOutput(nc);
}

void cmdCalibrateMagnet() {
  if (!requireEnabled()) return;
  magnet::calibrate();
}

void cmdCalibrateHall() {
  const int id = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  magnet::calibrateHall(id);
}

void cmdSetMagnetCurrent() {
  const bool nc = argBool(0);
  const float value = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  magnet::setCurrent(nc, value);
}

void cmdSetMagnetField() {
  const bool nc = argBool(0);
  const float mT = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  magnet::setField(nc, mT);
}

void cmdReadHall() {
  const int id = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  const float mT = magnet::readHallMilliTesla(id);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(mT);
  protocol::endReply();
}

void cmdReadMagnetAdc() {
  const int ch = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  const float volts = magnet::readAdcVolts(ch);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(volts);
  protocol::endReply();
}

void cmdSetMagnetDac() {
  const int ch = argInt(0);
  const float volts = argFloat(1);
  if (faultPending() || !requireEnabled()) return;
  magnet::setDacVolts(ch, volts);
}

// ---- Screener board --------------------------------------------------------

void cmdSetupScreener() {
  if (!requireScreener()) return;
  screener::setup();
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addInt(screener::pwmFound() ? 1 : 0);
  protocol::addInt(screener::rfAdcFound() ? 1 : 0);
  protocol::addInt(screener::adcFound() ? 1 : 0);
  protocol::endReply();
}

void cmdSetScreenerSwitch() {
  const int ch = argInt(0);
  const float duty = argFloat(1);
  if (faultPending() || !requireScreener()) return;
  screener::setSwitch(ch, duty);
}

void cmdSetScreenerEnable() {
  const int which = argInt(0);
  const bool on = argBool(1);
  if (faultPending() || !requireScreener()) return;
  // Range-check before the cast: enum conversion would wrap mod 256.
  if (which < 0 || which > (int)screener::Enable::kSensors) {
    fault("screener enable %d not recognised (0 rf, 1 rf spare, 2 fluxgate, 3 sensors)", which);
    return;
  }
  screener::setEnable((screener::Enable)which, on);
}

void cmdSetScreenerPwm() {
  const int ch = argInt(0);
  const float duty = argFloat(1);
  if (faultPending() || !requireScreener()) return;
  screener::setPwm(ch, duty);
}

void cmdSetScreenerRfSwitch() {
  const bool on = argBool(0);
  if (faultPending() || !requireScreener()) return;
  screener::setRfSwitch(on);
}

void cmdReadScreenerRf() {
  const int ch = argInt(0);
  if (faultPending() || !requireScreener()) return;
  const float volts = screener::readRfVolts(ch);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(volts);
  protocol::endReply();
}

void cmdReadScreenerAdc() {
  const int ainp = argInt(0);
  const int ainn = argInt(1);
  const int ref = argInt(2);
  const int gain = argInt(3);
  if (faultPending() || !requireScreener()) return;
  if (ref < 0 || ref > (int)screener::Ref::kInternal) {
    fault("ADC reference %d not recognised (0 RTD, 1 Hall, 2 internal)", ref);
    return;
  }
  int32_t code;
  const float ratio = screener::readAdcRatio(ainp, ainn, (screener::Ref)ref, gain, code);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addInt(code);
  protocol::addFloat(ratio);
  protocol::endReply();
}

void cmdReadScreenerRtd() {
  const int ch = argInt(0);
  // No polarity: the chopped reading; with one, a single conversion.
  const bool chopped = protocol::argCount() < 2;
  const bool polarityHigh = !chopped && argBool(1);
  if (faultPending() || !requireScreener()) return;
  const float ohms =
      chopped ? screener::readRtdOhms(ch) : screener::readRtdOhms(ch, polarityHigh);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(ohms);
  protocol::endReply();
}

void cmdReadScreenerSupply() {
  const int which = argInt(0);  // 0 = AVDD (5 V analog), 1 = DVDD (3.3 V digital)
  if (faultPending() || !requireScreener()) return;
  if (which != 0 && which != 1) {
    fault("supply %d not recognised (0 = AVDD, 1 = DVDD)", which);
    return;
  }
  const float volts = screener::readSupplyVolts(which == 0);
  if (faultPending()) return;
  protocol::beginOk();
  protocol::addFloat(volts);
  protocol::endReply();
}

// ---- Sensor boards on the screener's Con_S ---------------------------------
//
// Each reading powers the rail it needs only while it runs, then switches it
// off again (screener::PoweredRail). The optional last argument is how long
// the rail must have been on before converting, in ms.

uint32_t argSettleMs(size_t i, uint32_t defaultMs) {
  if (protocol::argCount() <= i) return defaultMs;
  const int ms = argInt(i);
  if (ms < 0 || ms > (int)screener::kMaxSettleMs) {
    fault("settle time %d ms out of range 0..%lu", ms, (unsigned long)screener::kMaxSettleMs);
    return 0;
  }
  return (uint32_t)ms;
}

void replyFloats(const float* values, int count) {
  protocol::beginOk();
  for (int i = 0; i < count; i++) protocol::addFloat(values[i]);
  protocol::endReply();
}

void cmdReadFieldFluxgate() {
  const int count = argInt(0);
  const uint32_t settleMs = argSettleMs(1, field_sensor::kFluxgateSettleMs);
  if (faultPending() || !requireScreener()) return;
  float volts[field_sensor::kMaxCount];
  field_sensor::readFluxgateVolts(count, settleMs, volts);
  if (faultPending()) return;
  replyFloats(volts, count);
}

void cmdReadFieldHall() {
  const int count = argInt(0);
  const uint32_t settleMs = argSettleMs(1, field_sensor::kHallSettleMs);
  if (faultPending() || !requireScreener()) return;
  float ratios[field_sensor::kMaxCount];
  field_sensor::readHallRatio(count, settleMs, ratios);
  if (faultPending()) return;
  replyFloats(ratios, count);
}

void cmdReadFieldSupply() {
  const uint32_t settleMs = argSettleMs(0, field_sensor::kHallSettleMs);
  if (faultPending() || !requireScreener()) return;
  const float volts = field_sensor::readSupplyVolts(settleMs);
  if (faultPending()) return;
  replyFloats(&volts, 1);
}

void cmdReadAirHumidity() {
  const int ref = argInt(0);
  const uint32_t settleMs = argSettleMs(1, air_sensor::kHumiditySettleMs);
  if (faultPending() || !requireScreener()) return;
  if (ref < 0 || ref > (int)air_sensor::Reference::kOffset) {
    fault("humidity reference %d not recognised (0 flex supply, 1 offset)", ref);
    return;
  }
  float outputs[2];
  air_sensor::readOutputs((air_sensor::Reference)ref, settleMs, outputs[0], outputs[1]);
  if (faultPending()) return;
  replyFloats(outputs, 2);
}

// ---- Signals ---------------------------------------------------------------

void cmdSetupSignal() {
  const int index = argInt(0);
  const int mode = argInt(1);
  const int option = argInt(2);
  const bool repeat = argBool(3);
  const bool isSlave = argBool(4);
  if (faultPending()) return;
  // Range-check before the cast: enum conversion would wrap mod 256.
  if (mode < 0 || mode > (int)signals::Mode::kGpioWrite) {
    fault("unsupported signal mode %d", mode);
    return;
  }
  if (option < 0) {
    fault("option must be non-negative");
    return;
  }
  signals::configure(index, (signals::Mode)mode, (uint32_t)option, repeat, isSlave);
}

void cmdLoadSignal() {
  static float values[signals::kMaxLength];
  static float delays[signals::kMaxLength];
  const int index = argInt(0);
  const int count = argInt(1);
  if (faultPending()) return;
  if (count < 1 || count > signals::kMaxLength) {
    fault("signal length %d out of range 1..%d", count, signals::kMaxLength);
    return;
  }
  if ((int)protocol::argCount() != 2 + 2 * count) {
    fault("expected %d value/delay pairs but got %d extra arguments", count,
          (int)protocol::argCount() - 2);
    return;
  }
  for (int i = 0; i < count; i++) {
    values[i] = argFloat(2 + 2 * i);
    delays[i] = argFloat(3 + 2 * i);
  }
  if (faultPending()) return;
  signals::load(index, count, values, delays);
}

void cmdLoadSignalUniform() {
  const int index = argInt(0);
  const int count = argInt(1);
  const float intervalMs = argFloat(2);
  if (faultPending()) return;
  signals::loadUniform(index, count, intervalMs);
}

void cmdStartSignal() {
  const int index = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  signals::start(index);
}

void cmdStopSignal() {
  const int index = argInt(0);
  if (faultPending()) return;
  signals::stop(index);
}

// Note: sending a full 2000-sample buffer (~18-28 kB, in 4 kB chunks) blocks
// the loop (and any running signals) for the USB transfer, ~6 ms. A host
// that stops reading holds it up for at most 50 ms; the reply is then cut
// short. Prefer reading stopped signals.
void cmdReadSignal() {
  const int index = argInt(0);
  if (faultPending() || !signals::validIndex(index)) return;
  const int n = signals::length(index);
  const float* data = signals::data(index);
  protocol::beginOk();
  protocol::addInt(n);
  for (int i = 0; i < n; i++) protocol::addFloat(data[i]);
  protocol::endReply();
}

// ---- Imaging ---------------------------------------------------------------

// Raw camera interface inputs; for bring-up and camera integration debugging.
void cmdReadCameraInputs() {
  if (!requireEnabled()) return;
  protocol::beginOk();
  protocol::addInt(digitalReadFast(pins::kCameraTriggerReady) ? 1 : 0);
  protocol::addInt(digitalReadFast(pins::kCameraReading) ? 1 : 0);
  for (int i = 0; i < 4; i++) {
    protocol::addInt(digitalReadFast(pins::kCameraLed[i]) ? 1 : 0);
  }
  protocol::endReply();
}

void cmdSetSyncMode() {
  const int mode = argInt(0);
  const bool ledByCamera = argBool(1);
  if (faultPending()) return;
  imaging::setSyncMode(mode, ledByCamera);
}

void cmdSetupImaging() {
  bool active[imaging::kMaxImages];
  int led[imaging::kMaxImages];
  uint32_t exposureUs[imaging::kMaxImages];
  for (int i = 0; i < imaging::kMaxImages; i++) {
    active[i] = argBool(i * 3);
    led[i] = argInt(i * 3 + 1);
    const float ms = argFloat(i * 3 + 2);
    if (ms < 0.0f) {
      fault("frame %d exposure must be >= 0 ms", i);
      return;
    }
    exposureUs[i] = (uint32_t)(ms * 1000.0f);
  }
  if (faultPending()) return;
  imaging::setupSequence(active, led, exposureUs);
}

void cmdStartImaging() {
  const int n = argInt(0);
  if (faultPending() || !requireEnabled()) return;
  imaging::startSequence(n);
}

// ---- Dispatch --------------------------------------------------------------

struct CommandEntry {
  const char* name;
  void (*handler)();
};

constexpr CommandEntry kCommands[] = {
    {"ka", cmdKa},
    {"hello", cmdHello},
    {"lease", cmdLease},
    {"hold", cmdHold},
    {"ping", cmdPing},
    {"status", cmdStatus},
    {"activity", cmdActivity},
    {"enable", cmdEnable},
    {"disable", cmdDisable},
    {"resetConfig", cmdResetConfig},
    {"factoryReset", cmdFactoryReset},
    {"attachLed", cmdAttachLed},
    {"attachMagnet", cmdAttachMagnet},
    {"attachScreener", cmdAttachScreener},
    {"scanI2c", cmdScanI2c},
    {"readDi", cmdReadDi},
    {"writeDo", cmdWriteDo},
    {"pulseDo", cmdPulseDo},
    {"setupGpio", cmdSetupGpio},
    {"writeGpio", cmdWriteGpio},
    {"readGpio", cmdReadGpio},
    {"readAdc", cmdReadAdc},
    {"setDac", cmdSetDac},
    {"setSwitch", cmdSetSwitch},
    {"calibrateLed", cmdCalibrateLed},
    {"setLedLevel", cmdSetLedLevel},
    {"switchLed", cmdSwitchLed},
    {"switchLedTimed", cmdSwitchLedTimed},
    {"disableLeds", cmdDisableLeds},
    {"measureLed", cmdMeasureLed},
    {"measurePhotodiode", cmdMeasurePhotodiode},
    {"getLedSetup", cmdGetLedSetup},
    {"setupMagnet", cmdSetupMagnet},
    {"enableMagnet", cmdEnableMagnet},
    {"selectMagnetOutput", cmdSelectMagnetOutput},
    {"calibrateMagnet", cmdCalibrateMagnet},
    {"calibrateHall", cmdCalibrateHall},
    {"setMagnetCurrent", cmdSetMagnetCurrent},
    {"setMagnetField", cmdSetMagnetField},
    {"readHall", cmdReadHall},
    {"readMagnetAdc", cmdReadMagnetAdc},
    {"setMagnetDac", cmdSetMagnetDac},
    {"setupScreener", cmdSetupScreener},
    {"setScreenerSwitch", cmdSetScreenerSwitch},
    {"setScreenerEnable", cmdSetScreenerEnable},
    {"setScreenerPwm", cmdSetScreenerPwm},
    {"setScreenerRfSwitch", cmdSetScreenerRfSwitch},
    {"readScreenerRf", cmdReadScreenerRf},
    {"readScreenerAdc", cmdReadScreenerAdc},
    {"readScreenerRtd", cmdReadScreenerRtd},
    {"readScreenerSupply", cmdReadScreenerSupply},
    {"readFieldFluxgate", cmdReadFieldFluxgate},
    {"readFieldHall", cmdReadFieldHall},
    {"readFieldSupply", cmdReadFieldSupply},
    {"readAirHumidity", cmdReadAirHumidity},
    {"setupSignal", cmdSetupSignal},
    {"loadSignal", cmdLoadSignal},
    {"loadSignalUniform", cmdLoadSignalUniform},
    {"startSignal", cmdStartSignal},
    {"stopSignal", cmdStopSignal},
    {"readSignal", cmdReadSignal},
    {"readCameraInputs", cmdReadCameraInputs},
    {"setSyncMode", cmdSetSyncMode},
    {"setupImaging", cmdSetupImaging},
    {"startImaging", cmdStartImaging},
};

void runCommand() {
  const char* name = protocol::command();
  for (const CommandEntry& entry : kCommands) {
    if (strcmp(name, entry.name) == 0) {
      entry.handler();
      protocol::endPendingReply();
      if (protocol::faultPending() && !protocol::replied()) {
        protocol::replyErr(protocol::faultMessage());
      } else if (!protocol::replied()) {
        protocol::replyOk();
      }
      protocol::clearFault();
      return;
    }
  }
  protocol::replyErr("unknown command");
}

// The handler's run time never counts against the host's lease.
void dispatch() {
  host::beginRequest();
  protocol::beginRequestCycle();
  runCommand();
  host::endRequest();
}

void tickHeartbeat() {
  static uint32_t lastToggleMs = 0;
  const uint32_t now = millis();
  if (now - lastToggleMs >= kHeartbeatPeriodMs) {
    digitalWriteFast(pins::kHeartbeat, !digitalReadFast(pins::kHeartbeat));
    lastToggleMs = now;
  }
}

}  // namespace

void setup() {
  Serial.begin(2000000);  // USB CDC: the rate is nominal
  leds::init();           // load calibration from EEPROM
  system_::bootSafeState();
  protocol::logf("syncboard %s booted", kFirmwareVersion);
}

void loop() {
  if (protocol::poll()) dispatch();
  host::tick();  // may turn the system off: the host has gone

  if (gSystemEnabled) {
    tickHeartbeat();
    imaging::tick();
    signals::tick();
    leds::tick();
    io::tickDoPulses();
  }

  // Errors raised outside a request (e.g. from the signal engine or a
  // trigger edge) have no reply to ride on; surface them on the log channel.
  // Repeats are throttled: a persistent condition (a misbehaving trigger, a
  // fast signal with a bad target) would otherwise flood the link at the
  // event rate and starve real traffic.
  if (protocol::faultPending()) {
    static char lastError[256] = "";
    static uint32_t lastErrorMs = 0;
    static uint32_t suppressed = 0;
    const uint32_t now = millis();
    if (strcmp(protocol::faultMessage(), lastError) == 0 && now - lastErrorMs < 1000) {
      suppressed++;
    } else {
      if (suppressed > 0) {
        protocol::logf("ERROR: (last message repeated %lu more times)",
                       (unsigned long)suppressed);
        suppressed = 0;
      }
      protocol::logf("ERROR: %s", protocol::faultMessage());
      strlcpy(lastError, protocol::faultMessage(), sizeof(lastError));
      lastErrorMs = now;
    }
    protocol::clearFault();
  }
}
