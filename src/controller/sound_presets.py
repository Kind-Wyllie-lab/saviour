"""Common stimulus sounds every rig starts with (the sound library's presets).

Each is a recipe for src/shared/sound_generator.py, so the controller renders
it once into its library (source "preset") and sound modules get it through
the usual library sync, rendering it at a protocol step's own length.
Presets are added once: one the user deletes stays deleted, and a library
sound already using a preset's name is left alone (SoundLibrary.seed_presets).

Levels are dBFS (RMS over the plateau; a click's is its peak), not dB SPL:
an output must be calibrated before a level means anything at the animal.
The output runs at 48 kHz, so nothing here is above ~21.6 kHz (no 22 kHz
alarm-call mimic, no ultrasound).
"""

_TONE = {"type": "tone", "duration_s": 1.0, "level_dbfs": -20.0, "ramp_ms": 5.0}
_BROADBAND = {"type": "noise", "colour": "white", "low_hz": 100.0, "high_hz": 21000.0}

PRESETS: dict[str, dict] = {
    # Pure tones, the usual conditioning / discrimination cues. 1 s here; a
    # protocol step's duration_s renders any length.
    **{f"tone_{k}kHz.wav": {**_TONE, "freq_hz": k * 1000.0}
       for k in (2, 4, 8, 12, 16, 20)},
    # Pulsed tone (8 kHz, 10 Hz full AM): a second cue type for discrimination.
    "tone_8kHz_pulsed_10Hz.wav": {"type": "am_tone", "carrier_hz": 8000.0,
                                  "mod_hz": 10.0, "depth": 1.0, "duration_s": 1.0,
                                  "level_dbfs": -20.0, "ramp_ms": 5.0},
    # Frequency sweeps, up and down (log).
    "sweep_up_2-20kHz.wav": {"type": "fm_sweep", "start_hz": 2000.0, "end_hz": 20000.0,
                             "sweep": "log", "duration_s": 0.5, "level_dbfs": -20.0,
                             "ramp_ms": 5.0},
    "sweep_down_20-2kHz.wav": {"type": "fm_sweep", "start_hz": 20000.0, "end_hz": 2000.0,
                               "sweep": "log", "duration_s": 0.5, "level_dbfs": -20.0,
                               "ramp_ms": 5.0},
    # Broadband white noise (a noise cue or masker) and quieter pink noise
    # for a continuous background.
    "noise_white_broadband.wav": {**_BROADBAND, "duration_s": 1.0, "level_dbfs": -20.0,
                                  "ramp_ms": 5.0, "seed": 1001},
    "noise_pink_background.wav": {"type": "noise", "colour": "pink", "low_hz": 100.0,
                                  "high_hz": 21000.0, "duration_s": 10.0,
                                  "level_dbfs": -35.0, "ramp_ms": 50.0, "seed": 1002},
    # Acoustic startle: a 40 ms broadband burst with a fast (0.5 ms) rise,
    # and a 20 ms prepulse 20 dB below it.
    "startle_pulse_40ms.wav": {**_BROADBAND, "duration_s": 0.04, "level_dbfs": -14.0,
                               "ramp_ms": 0.5, "seed": 1003},
    "prepulse_20ms.wav": {**_BROADBAND, "duration_s": 0.02, "level_dbfs": -34.0,
                          "ramp_ms": 0.5, "seed": 1004},
    # A 100 µs click (a sharp marker; also for checking output timing).
    "click_100us.wav": {"type": "click", "click_us": 100.0, "polarity": "positive",
                        "level_dbfs": -6.0},
}
