# Camera image: sensor mode → crop → scale → fps

Agreed 2026-12-11. Replace "pick a width × height × fps and let the card
choose a sensor mode" with the order the hardware works in, set in the
crop editor (now the **view editor**, the one place to set the image):

1. **Sensor mode**, picked directly from the camera's list (size, max fps,
   field of view as a share of the sensor, binning).
2. **Crop**, in full-sensor pixels (libcamera `ScalerCrop` space), so it
   survives a mode change (clipped to what the new mode sees). Default and
   **Full view** = the mode's whole field of view. Helpers: aspect presets,
   typed size (mode pixels), drag, 3 × 3 alignment.
3. **Output scale** (100 / 75 / 50 / 25 %, or fit a width): the ISP shrinks
   the cropped region; never upscales. Output size = crop in mode pixels ×
   scale, width a multiple of 32, height even, aspect = crop aspect.
4. **Frame rate**, up to the mode's maximum and the Pi's caps
   (`camera_limits`) at that output size.

The card's Image tab shows a summary and opens the editor; Custom
resolution and the preset list go.

## Config

- `camera.sensor_mode_index`: the user's choice (null on a fresh config:
  the module picks the largest full-view mode that reaches `camera.fps`).
- `camera.crop_rect`: `{"v": 3, "x", "y", "width", "height"}` in sensor
  pixels, or `{"v": 3, "full": true}`; plus `aspect` for the editor.
- `camera.output_scale`: 0 < s ≤ 1.
- `camera.width` / `camera.height`: still stored (session metadata, compose,
  NWB, Hailo read them), written by the module from 2-3. Re-derived only when
  the view changes or no longer fits (aspect off by > 0.5 %, or larger than
  the mode reads), so an existing size isn't nudged by alignment.
- Migration (module start): a `crop_rect` that is null, v2 or legacy is
  turned into the v3 rectangle of the view it records today (the centred
  band for a mismatched aspect, or the saved crop), and `output_scale` from
  the current width; width/height are kept. Nothing a rig records changes.
- FrameSync pins a client's `sensor_mode_index` and `fps` as before; the
  client's crop and scale follow.

## Commands

- `set_camera_view {sensor_mode_index, crop_rect, output_scale, fps}`:
  validates (mode range, caps), derives width/height, saves together,
  restarts the camera once. Refused while recording.
- `set_crop_editing {enabled, mode_index?}`: as before, plus previewing
  another mode while the editor is open (the camera reconfigures to it,
  unsaved; put back on close or after 90 s).
- `set_camera_crop` kept for scripts: maps onto `set_camera_view`.

## Not yet

- Checked on the rig: a CM3 and an HQ camera, a framesync client, the
  dual_camera caps, a migrated APA (1:1) and Loom config.
- Presets as shortcuts (e.g. "16:9 full width, 30 fps"), if wanted.
