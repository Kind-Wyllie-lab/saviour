# Dual Camera Module

A `dual_camera` module is one Raspberry Pi 5 with two cameras, one on each
camera connector. Each camera appears in SAVIOUR as its own module (for
example `dual_camera_2904c0` and `dual_camera_2904c1`), with its own
settings card, preview and recordings, so the two can be named, grouped and
placed independently.

## How fast and how big

Both cameras share the Pi's processor and image pipeline, so each camera
has a limit: **width x height x frame rate at most 89.6 million pixels a
second (2304x1296 at 30 fps), and at most 60 fps.** A frame rate over the
limit (from the settings card or the REST API) is lowered to the highest
the resolution allows, and options over it are greyed out on the card. The
card's Image tab draws the same chart as below, with a ring at the
camera's current setting that moves as you change it.

![Dual camera recording limits](images/dual_camera_limits.png)

Any setting on or left of the line is allowed. The points are settings
measured on a dual camera Pi (on PoE power) with both cameras recording:

| Per camera | Result |
|---|---|
| 1536x864 at 30 or 60 fps | clean |
| 1920x1080 at 30 fps | clean |
| 1920x1080 at 40 fps | clean over 1 h (2 of 144,000 frames dropped) |
| 2304x1296 at 30 fps | 0.3% of frames dropped over 24 h |
| 2304x1296 at 40 or 50 fps | over the limit: only about 32 fps delivered |

Settings near the line leave the Pi little spare capacity. Watching both
live previews while recording costs extra processing, and at 2304x1296 @30
it pushed frame drops from about 0.2% to between 0.5% and 1.7%. If every
frame matters, choose a setting well inside the line (1920x1080 @30 uses
about 40% of the Pi) or keep previews closed while recording.

## Good to know

- The two cameras restart together when the Pi's service restarts; if one
  camera's process stops on its own, the other keeps recording and the
  stopped one rejoins the session automatically (the gap is recorded in the
  session's `session_gaps.json`).
- Frame sync works between the two cameras on one Pi and with cameras on
  other Pis.
- Writing other large files to the Pi's SD card while recording can stall
  both cameras at once; keep the card for recordings.
