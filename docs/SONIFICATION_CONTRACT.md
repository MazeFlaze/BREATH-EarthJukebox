# BREATHE – Sonification Contract

> **Primary Owners:** N03 (Sonification) & N02 (Scientific Research)  
> **Interface Consumers:** N04 (Frontend Development)  
> **Status:** Stable Interface Baseline (v1.0.0)

---

## 1. Overview

The sonification subsystem transforms atmospheric physical measurements into acoustic output using the browser's native **Web Audio API**. This contract defines the data payloads, audio lifecycle states, acoustic mapping algorithms, and synchronization rules between the frontend timeline and the audio engine.

---

## 2. Shared Types and Signatures

Defined in [frontend/src/types/audio.ts](../frontend/src/types/audio.ts) and [frontend/src/types/breathe.ts](../frontend/src/types/breathe.ts):

### SonificationInput
```typescript
export interface SonificationInput {
  /** Primary metric measurement to map to pitch and density. */
  value: number;
  min: number;
  max: number;
  timestamp?: string;
  label?: string;
  variable?: string;
}
```

### PlaybackState
```typescript
export type PlaybackState =
  | "idle"
  | "playing"
  | "paused"
  | "stopped"
  | "error";
```

### SonificationConfig & SonificationMapping
```typescript
export interface SonificationConfig {
  volume: number;              // Base output gain (0.0 - 1.0)
  waveform: "sine" | "triangle" | "sawtooth" | "square";
  minFrequencyHz: number;      // Lower bound of audible scale (Hz)
  maxFrequencyHz: number;      // Upper bound of audible scale (Hz)
  enableHarmonics: boolean;    // Secondary harmonic oscillator toggle
}

export interface SonificationMapping {
  density: number;             // 0..1 intensity -> rhythmic pulse subdivision
  brightness: number;          // 0..1 intensity -> lowpass filter cutoff & overtone presence
  pitchSensitivity: number;    // 0..1 intensity -> scale degree excursion
  spatialSpread: number;       // 0..1 intensity -> stereo pan width
  tempo: number;               // BPM (48 - 180)
  musicalKey: string;          // "A minor" | "C major" | "D minor" | "G major" | "E minor"
  waveform: OscillatorWaveform;
  volume: number;
}
```

---

## 3. Data-to-Sound Mapping Mathematics

### Normalized Observation Value ($N$)
Given observation value $V \in [V_{\min}, V_{\max}]$:

$$N = \frac{\text{clamp}(V, V_{\min}, V_{\max}) - V_{\min}}{V_{\max} - V_{\min}}$$

### Musical Scale Quantization & Sequencer Matrix (`sonificationService.ts`)
1. **16-Step Composition Sequencer (`playComposition` / `computeScheduleMatrix`):**
   - Atmospheric series are interpolated across 16 steps (`STEPS = 16`) and mapped onto a $3 \times 16$ velocity matrix (`[rowPrimary, rowTimbre, rowDelta]`).
   - Normalized concentration $N \in [0, 1]$ and `pitchSensitivity` select a musical scale degree from `KEY_SCALES[musicalKey]`.
   - `brightness` modulates the master lowpass `BiquadFilterNode` cutoff ($420 + 3600 \cdot \text{brightness} + 900 \cdot \text{timbreVel}\text{ Hz}$), while `spatialSpread` drives alternating stereo pan.
   - When `enableHarmonics = true` and temporal gradient `deltaVel > 0.24`, a secondary triangle oscillator adds an upper fifth harmonic shimmer ($1.5 \times f_{\text{scale}}$).
2. **2D Spatial Scan Polyphonic Chimes (`triggerSpatialScanColumn`):**
   - Vertical latitude bands map bottom-to-top onto a 16-note extended scale (`getExtendedScaleFrequencies`), while horizontal sweep progress drives stereo panning and live analyser visual frames.
3. **Scientific Session AudioWorklet Renderer (`GeosCfStreamAudio` & `/api/v1/scientific/*`):**
   - Consumes backend-prepared `breathe-session-plan-v1` feature arrays (`mean`, `p90`, `spread`, `coverage`, `contrast`, `contextGradient`, `contextCurvature`, `stepWindows`) using continuous `detail-continuous-log99-v1` normalization in an `AudioWorkletNode` (`/audio/geos-cf-stream.worklet.mjs`).
   - Borrows the shared `AudioContext` from `sonificationService.useScientificRenderer(stopCallback)` on every `play()` call so standard sequencer playback and Scientific Session worklet rendering never output simultaneously.

---

## 4. Web Audio Lifecycle & Memory Rules

To comply with browser autoplay restrictions and prevent audio clicks or resource exhaustion:

```mermaid
stateDiagram-v2
    [*] --> Idle: Page Load
    Idle --> Playing: play(input) [User Interaction]
    Playing --> Paused: pause() [Smooth Gain Ramp]
    Paused --> Playing: resume() [Smooth Gain Restore]
    Playing --> Stopped: stop() [Oscillators Disconnected]
    Paused --> Stopped: stop()
    Stopped --> Playing: play(input)
    Stopped --> [*]: destroy() / Unmount
```

1. **User Gesture Requirement:** The `AudioContext` is never activated until the user interacts with the UI.
2. **Smooth Gain Ramping:** Never abruptly set gain values to 0 or 1. Use `exponentialRampToValueAtTime()` or `setTargetAtTime()` with a 40–80 ms ramp to eliminate clicking transients.
3. **Resource Teardown:** When stopping or switching tracks, `oscillator.stop()` and `gain.disconnect()` must be called to allow garbage collection.

---

## 5. Synchronization Contract with Frontend (N04)

- When the user steps forward or backward on the timeline while playback is active, `AudioPlayer` passes the updated `SonificationInput` into `sonificationService.play(input)`.
- The service dynamically schedules frequency glide without stopping the oscillator:
  ```typescript
  oscillator.frequency.exponentialRampToValueAtTime(targetFreq, now + 0.08);
  ```
- Real-time telemetry (`currentFrequencyHz`, `normalizedValue`) is broadcast via `onTelemetry()` listeners so UI meters and visualizations update seamlessly.
