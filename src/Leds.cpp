#include "Leds.h"

#include "Calibration.h"
#include "Chips.h"
#include "Host.h"
#include "Io.h"
#include "LinearFit.h"
#include "Pins.h"
#include "Protocol.h"
#include "State.h"
#include "digitalWriteFast.h"

namespace leds {
namespace {

// Current sense: 3 mOhm shunt into a gain-50 amplifier, so ADC volts per amp.
constexpr float kCurrentGainVPerA = 0.003f * 50.0f;
// Fraction of the user's max current actually mapped to level 1.0.
constexpr float kMaxCurrentUsed = 0.95f;
// Empirical turn-on/settling delay, used to make short exposures accurate.
constexpr uint32_t kLedDelayUs = 5;
// Levels above this may not stay on without a timer (heat risk).
constexpr float kMaxUntimedLevel = 0.3f;

// Which signal the ADC-readback mux (per channel) currently routes:
// true = current sense, false = optical power monitor.
bool outputIsCurrent[kNumLeds];
// Which signal the analog control loop regulates.
bool feedbackIsCurrent[kNumLeds];

float levelSet[kNumLeds] = {0.0f};

uint32_t timedEndUs[kNumLeds] = {0};
bool timedActive[kNumLeds] = {false};

bool validChannel(int channel) {
  if (channel < 1 || channel > kNumLeds) {
    protocol::fault("LED channel %d out of range 1..8", channel);
    return false;
  }
  return true;
}

// Selects what the per-channel ADC readback pin carries (signal DB).
// PWM channels 9..16 on the LED board's PCA9685.
void setOutputMux(int channel, bool current) {
  outputIsCurrent[channel - 1] = current;
  chips::pca9685SetDuty(chips::kLedPwmAddr, channel + 8, current ? 0.0f : 1.0f);
}

// Selects which signal the control loop regulates (signal DA).
// PWM channels 1..8.
void setFeedbackMux(int channel, bool current) {
  feedbackIsCurrent[channel - 1] = current;
  chips::pca9685SetDuty(chips::kLedPwmAddr, channel, current ? 0.0f : 1.0f);
}

float readOutput(int channel, bool current) {
  if (outputIsCurrent[channel - 1] != current) setOutputMux(channel, current);
  return io::readAdcVolts(channel, 1);
}

// Sets the raw DAC setpoint voltage for a channel.
void setRawVolts(int channel, float volts) {
  if (volts < 0.0f) volts = 0.0f;
  if (volts > 3.2f) {
    // 3.2 V leaves headroom below the 3V3 rail for the sense circuits.
    protocol::fault("LED raw setpoint above 3.2 V; the calibrated range should never reach here");
    volts = 3.2f;
  }
  chips::ad5669Set(chips::kLedDacAddr, channel, volts);
}

void switchRaw(int channel, bool on) {
  digitalWriteFast(pins::kLedEnable[channel - 1], on ? HIGH : LOW);
}

void cancelTimed(int channel) { timedActive[channel - 1] = false; }

float avgAdcReads(int channel, bool current, int count) {
  float sum = 0.0f;
  for (int i = 0; i < count; i++) sum += readOutput(channel, current);
  return sum / (float)count;
}

}  // namespace

void init() { calibration::load(); }

float levelOf(int channel) { return levelSet[channel - 1]; }

void setLevel(int channel, float level, bool currentFeedback) {
  if (!validChannel(channel)) return;
  if (level < 0.0f || level > 1.0f) {
    protocol::fault("LED level %.3f out of range 0..1", (double)level);
    return;
  }
  if (feedbackIsCurrent[channel - 1] != currentFeedback) {
    setFeedbackMux(channel, currentFeedback);
  }

  float volts = 0.0f;
  if (level > 0.0f) {
    const calibration::LedCal& cal = calibration::led(channel);
    const bool valid = currentFeedback ? cal.validCurrent() : cal.validPower();
    if (!valid) {
      // Force the setpoint to zero so a stale previous level cannot fire at
      // full power through a later switch-on, then report the problem.
      setRawVolts(channel, 0.0f);
      levelSet[channel - 1] = 0.0f;
      protocol::fault(
          currentFeedback
              ? "LED %d is not calibrated; run calibrateLed first"
              : "LED %d has no optical calibration (uncalibrated, or no optical sensor)",
          channel);
      return;
    }
    volts = currentFeedback
                ? cal.turnOnVCurrent + level * (cal.maxVCurrent - cal.turnOnVCurrent)
                : cal.turnOnVPower + level * (cal.maxVPower - cal.turnOnVPower);
  }
  setRawVolts(channel, volts);
  levelSet[channel - 1] = level;
}

void switchOn(int channel, bool on, bool force) {
  if (!validChannel(channel)) return;
  // Guarded here (not only in the command handlers) because the signal
  // engine and imaging call in directly.
  if (!gLedAttached) {
    protocol::fault("LED board not attached");
    return;
  }
  if (on && !force && levelSet[channel - 1] > kMaxUntimedLevel) {
    protocol::fault(
        "refusing to leave LED %d on untimed above %.0f%% power (heat risk if the host "
        "crashes); use switchLedTimed",
        channel, (double)(kMaxUntimedLevel * 100.0f));
    return;
  }
  switchRaw(channel, on);
  if (!on) cancelTimed(channel);
}

void switchTimed(int channel, float durationMs) {
  if (!validChannel(channel)) return;
  if (!gLedAttached) {
    protocol::fault("LED board not attached");
    return;
  }
  // The 30 min cap keeps the end-time comparison safely inside the 32-bit
  // micros() wrap window.
  if (durationMs <= 0.0f || durationMs > 30.0f * 60.0f * 1000.0f) {
    protocol::fault("LED on-time %.1f ms out of range (0, 30 min]", (double)durationMs);
    return;
  }
  if (timedActive[channel - 1]) {
    protocol::fault("LED %d is already on a timer", channel);
    return;
  }
  if (levelSet[channel - 1] > kMaxUntimedLevel && durationMs > 10000.0f) {
    protocol::fault(
        "refusing to run LED %d above %.0f%% power for more than 10 s (heat risk)",
        channel, (double)(kMaxUntimedLevel * 100.0f));
    return;
  }
  if (levelSet[channel - 1] == 0.0f) {
    protocol::logf("WARNING: LED %d turned on with level 0", channel);
  }

  const uint32_t durationUs = (uint32_t)(durationMs * 1000.0f) + kLedDelayUs;
  switchRaw(channel, true);
  const uint32_t startUs = micros();

  if (durationUs < 100) {
    // Too short for the main loop to time accurately; busy-wait inline.
    delayMicroseconds(durationUs);
    switchRaw(channel, false);
    return;
  }
  timedActive[channel - 1] = true;
  timedEndUs[channel - 1] = startUs + durationUs;
}

void allOff() {
  for (int i = 0; i < kNumLeds; i++) {
    digitalWriteFast(pins::kLedEnable[i], LOW);
    timedActive[i] = false;
  }
}

void reset(bool hardwareActive) {
  allOff();
  for (int ch = 1; ch <= kNumLeds; ch++) {
    if (hardwareActive && gLedAttached) {
      setFeedbackMux(ch, true);
      setOutputMux(ch, true);
      setRawVolts(ch, 0.0f);
    } else {
      // Keep the RAM mirrors consistent with the chips' power-on defaults.
      feedbackIsCurrent[ch - 1] = true;
      outputIsCurrent[ch - 1] = true;
    }
    levelSet[ch - 1] = 0.0f;
  }
}

void tick() {
  const uint32_t now = micros();
  for (int i = 0; i < kNumLeds; i++) {
    if (timedActive[i] && (int32_t)(now - timedEndUs[i]) >= 0) {
      switchRaw(i + 1, false);
      timedActive[i] = false;
    }
  }
}

void measure(int channel, float result[2]) {
  result[0] = -1.0f;
  result[1] = -1.0f;
  if (!validChannel(channel)) return;
  const calibration::LedCal& cal = calibration::led(channel);
  if (!cal.validCurrent()) {
    protocol::fault("LED %d is not calibrated; zero references are unknown", channel);
    return;
  }
  const float currentV = avgAdcReads(channel, true, 50);
  result[0] = (currentV - cal.zeroCurrent) / kCurrentGainVPerA;
  const float powerV = avgAdcReads(channel, false, 50);
  result[1] = (powerV - cal.zeroPower) * 1000.0f;
}

float measurePhotodiode(int channel) {
  if (!validChannel(channel)) return 0.0f;
  const float volts = readOutput(channel, false);
  // Generic 0.3 V dark-level offset; not individually calibrated.
  return (volts - 0.3f) * 1000.0f;
}

void getSetup(int channel, float result[4]) {
  if (!validChannel(channel)) return;
  const calibration::LedCal& cal = calibration::led(channel);
  const float level = levelSet[channel - 1];
  result[0] = level;
  if (level == 0.0f) {
    result[1] = result[2] = result[3] = 0.0f;
    protocol::fault("LED %d has no level set; nothing meaningful to report", channel);
    return;
  }
  result[1] = cal.fullScaleA * level;
  result[2] = (cal.maxVPower - cal.turnOnVPower) * level * 1000.0f;
  result[3] = cal.fullScaleA;
}

const CalSweep* calibrate(int channel, float maxCurrentA) {
  if (!validChannel(channel)) return nullptr;

  constexpr int kNumPoints = 40;
  static float measCurrent[kNumPoints];
  static float measPower[kNumPoints];
  static CalSweep sweep;
  static_assert(CalSweep::kMaxPoints == 2 * kNumPoints, "one point per reading of both phases");
  sweep.count = 0;

  setFeedbackMux(channel, true);  // calibrate under current feedback

  // ---- Phase 1: find the turn-on voltage (expected near 0.3 V) ------------
  float startV = 0.25f;
  float endV = 0.35f;
  for (int i = 0; i < kNumPoints; i++) {
    if (host::abortRequested()) {
      switchRaw(channel, false);
      setRawVolts(channel, 0.0f);
      return nullptr;  // previous calibration kept
    }
    const float v = startV + (endV - startV) * i / (kNumPoints - 1);
    setRawVolts(channel, v);
    switchRaw(channel, true);
    io::heartbeatPulse(3);  // keeps expansion boards alive + settling time
    measCurrent[i] = avgAdcReads(channel, true, 20);
    measPower[i] = avgAdcReads(channel, false, 20);
    switchRaw(channel, false);
  }

  // Baseline statistics over the first quarter, assumed fully off.
  const int nBase = kNumPoints / 4;
  float zeroCurrent = 0, zeroPower = 0;
  float cMin = measCurrent[0], cMax = measCurrent[0];
  float pMin = measPower[0], pMax = measPower[0];
  for (int i = 0; i < nBase; i++) {
    zeroCurrent += measCurrent[i];
    zeroPower += measPower[i];
    if (measCurrent[i] < cMin) cMin = measCurrent[i];
    if (measCurrent[i] > cMax) cMax = measCurrent[i];
    if (measPower[i] < pMin) pMin = measPower[i];
    if (measPower[i] > pMax) pMax = measPower[i];
  }
  zeroCurrent /= nBase;
  zeroPower /= nBase;
  const float onThreshold = (cMax - cMin) + zeroCurrent;

  int turnOnIndex = -1;
  for (int i = 0; i < kNumPoints; i++) {
    const float v = startV + (endV - startV) * i / (kNumPoints - 1);
    if (measCurrent[i] > onThreshold && v > 0.3f) {
      turnOnIndex = i;
      break;
    }
  }
  if (turnOnIndex < 0 || turnOnIndex >= kNumPoints - 2) {
    protocol::fault(
        "LED %d calibration failed: no turn-on detected below %.2f V. Is a LED connected "
        "to that channel?",
        channel, (double)endV);
    return nullptr;
  }

  // Fit the on-region and intersect with the off-baseline to place turn-on
  // precisely. Voltages regenerated from the sweep parameters.
  static float sweepV[kNumPoints];
  for (int i = 0; i < kNumPoints; i++) {
    sweepV[i] = startV + (endV - startV) * i / (kNumPoints - 1);
  }

  // Keeps the readings of the phase just measured for the caller.
  const auto record = [&](float fromV, float toV) {
    for (int i = 0; i < kNumPoints; i++) {
      const int k = sweep.count++;
      sweep.setV[k] = fromV + (toV - fromV) * i / (kNumPoints - 1);
      sweep.currentA[k] = (measCurrent[i] - zeroCurrent) / kCurrentGainVPerA;
      sweep.opticalMv[k] = (measPower[i] - zeroPower) * 1000.0f;
    }
  };
  record(startV, endV);

  float slope, intercept;
  linearFit(sweepV, measCurrent, turnOnIndex, kNumPoints, slope, intercept);
  const float turnOnVCurrent = (zeroCurrent - intercept) / slope;
  linearFit(sweepV, measPower, turnOnIndex, kNumPoints, slope, intercept);
  float turnOnVPower = (zeroPower - intercept) / slope;

  // ---- Phase 2: ramp to the max allowed current ---------------------------
  // Start clear of the turn-on knee (0.2 A), but always below the requested
  // max: a start above it would ramp downward and overshoot that max.
  const float spanV = maxCurrentA * kMaxCurrentUsed * kCurrentGainVPerA;
  startV = turnOnVCurrent + fminf(0.03f, 0.5f * spanV);
  endV = turnOnVCurrent + spanV;

  float measPowerMax = 0.0f;
  for (int i = 0; i < kNumPoints; i++) {
    if (host::abortRequested()) {
      switchRaw(channel, false);
      setRawVolts(channel, 0.0f);
      return nullptr;  // previous calibration kept
    }
    const float v = startV + (endV - startV) * i / (kNumPoints - 1);
    setRawVolts(channel, v);
    switchRaw(channel, true);
    io::heartbeatPulse(1);
    measCurrent[i] = avgAdcReads(channel, true, 10);
    measPower[i] = avgAdcReads(channel, false, 10);
    if (measPower[i] > measPowerMax) measPowerMax = measPower[i];
    switchRaw(channel, false);
  }

  record(startV, endV);

  // Under current feedback the readback rises above zero by as much as the
  // setpoint rises above turn-on, so a reading collapsing below half of that
  // means the hardware over-current protection cut the channel off.
  int limitIndex = -1;
  for (int i = 2; i < kNumPoints; i++) {
    const float v = startV + (endV - startV) * i / (kNumPoints - 1);
    if (measCurrent[i] < zeroCurrent + 0.5f * (v - turnOnVCurrent)) {
      limitIndex = i;
      break;
    }
  }

  const int endIndex = limitIndex >= 0 ? limitIndex : kNumPoints;
  if (limitIndex >= 0 && limitIndex < kNumPoints - 2) {
    const float vTrip = startV + (endV - startV) * limitIndex / (kNumPoints - 1);
    protocol::logf(
        "WARNING: LED %d tripped its hardware over-current protection near %.3f A; "
        "calibration truncated there. Lower maxCurrent or change the limiter resistors.",
        channel, (double)((vTrip - turnOnVCurrent) / kCurrentGainVPerA));
  }

  // Level 1.0 is the highest point whose measured current is within the
  // target. The ADC and DAC disagree by a few mV, so the target is judged on
  // the measured current, and the point's DAC setpoint is stored, so that
  // setLevel(1.0) reproduces that current exactly.
  const float targetA = maxCurrentA * kMaxCurrentUsed;
  int lastGood = -1;
  for (int i = 0; i < endIndex; i++) {
    if ((measCurrent[i] - zeroCurrent) / kCurrentGainVPerA <= targetA) lastGood = i;
  }
  const float fullScaleA =
      lastGood >= 0 ? (measCurrent[lastGood] - zeroCurrent) / kCurrentGainVPerA : 0.0f;
  if (!(fullScaleA > 0.0f)) {
    switchRaw(channel, false);
    setRawVolts(channel, 0.0f);
    protocol::fault(
        "LED %d calibration failed: no sweep point measured between 0 and %.3f A; "
        "previous calibration kept",
        channel, (double)targetA);
    return nullptr;
  }
  float maxVCurrent = startV + (endV - startV) * lastGood / (kNumPoints - 1);
  float maxVPower = measPower[lastGood];

  if (measPowerMax < 0.32f) {
    // No optical sensor response: forbid optical feedback by zeroing its cal.
    protocol::logf(
        "WARNING: LED %d shows no optical sensor response; optical feedback disabled "
        "for this channel.",
        channel);
    turnOnVPower = 0.0f;
    maxVPower = 0.0f;
    zeroPower = 0.0f;
  }

  calibration::LedCal& cal = calibration::led(channel);
  cal.turnOnVCurrent = turnOnVCurrent;
  cal.maxVCurrent = maxVCurrent;
  cal.zeroCurrent = zeroCurrent;
  cal.turnOnVPower = turnOnVPower;
  cal.maxVPower = maxVPower;
  cal.zeroPower = zeroPower;
  cal.fullScaleA = fullScaleA;
  calibration::storeLed(channel);
  protocol::logf("LED %d calibrated: level 1.0 measured %.3f A (max %.3f A)", channel,
                 (double)fullScaleA, (double)maxCurrentA);

  levelSet[channel - 1] = 0.0f;
  setRawVolts(channel, 0.0f);

  sweep.turnOnV = turnOnVCurrent;
  sweep.levelOneV = maxVCurrent;
  sweep.fullScaleA = fullScaleA;
  sweep.opticalOk = cal.validPower();
  return &sweep;
}

}  // namespace leds
