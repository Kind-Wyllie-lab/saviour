#!/usr/bin/env python3
"""
Benchmark a Lightning Pose .hef on a hailo_camera's Hailo: accuracy on
hand-labelled frames and throughput on a video, through the same detector
and decoder the camera runs (modules/hailo_infer.HailoLPPoseDetector,
modules/lp_decode.decode).

Run ON THE CAMERA PI with the module's env, after pausing the camera's own
inference (a Hailo-8L opens one model at a time):
  PATCH /api/v1/modules/<id>/config {"hailo": {"infer_enabled": false}}
and set it back to true afterwards.

  env/bin/python tools/lp_hailo_bench.py frames --labels-dir training_labels \\
      [--hef hailo_models/rat_lp_384x640.hef] [--out DIR]
      training_labels/ = CollectedData_<view>.csv + frames/<view>/<image>
      (the LP3D_hailo_extras layout). Every labelled image goes through the
      model and is decoded both ways (exact, windowed); errors are against
      the hand labels in image pixels, split into the frames the model was
      trained on and the held-out ones. The held-out moments are recomputed
      exactly as prepare_lp_pooled.py chose them (same --seed and
      --heldout-frac, frame ids from every CSV in the folder), so keep all
      the views' CSVs in the folder even with --views.

  env/bin/python tools/lp_hailo_bench.py video --video test_cam1.mp4 \\
      [--max-frames N] [--decode windowed] [--out DIR] [--overlay]
      Every frame through the model: per-stage timings (video decode,
      resize, Hailo, keypoint decode), the rate the camera's worker would
      sustain (Hailo + decode, one after the other, as on the camera) and a
      keypoints CSV in the camera's kp_<name>_x/_y/_conf columns. --overlay
      also writes an mp4 with the keypoints drawn (confidence >= --thr).

Writes <out>/summary.json plus a per-frame CSV; prints a short report.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import cv2  # noqa: E402 -- after the sys.path insert, like the module
import numpy as np  # noqa: E402

from modules.lp_decode import decode, load_meta  # noqa: E402

DEFAULT_HEF = REPO / "hailo_models" / "rat_lp_384x640.hef"
PCK_PX = (5, 10, 20, 40)


def die(msg: str) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr)
    sys.exit(1)


def pct(values, q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return float(v[min(len(v) - 1, int(round(q / 100 * (len(v) - 1))))])


def stats_ms(values) -> dict:
    return {"n": len(values), "p50": pct(values, 50), "p95": pct(values, 95),
            "mean": statistics.fmean(values) if values else None}


def open_detector(hef: Path):
    from modules.hailo_infer import HailoLPPoseDetector
    side = hef.with_suffix(".json")
    if not side.is_file():
        die(f"no metadata sidecar {side}")
    meta = load_meta(str(side))
    try:
        det = HailoLPPoseDetector(str(hef), meta, "exact")
    except Exception as e:  # device busy (camera still running it), no driver
        die(f"couldn't open the Hailo with {hef.name}: {type(e).__name__}: {e}\n"
            "Is the camera's own inference paused (hailo.infer_enabled=false)?")
    return det, meta


# ── labelled frames ──────────────────────────────────────────────────────────

def read_labels(path: Path):
    rows = list(csv.reader(path.open(newline="")))
    if len(rows) < 4 or rows[0][0] != "scorer" or rows[2][0] != "coords":
        die(f"{path}: not an LP/DLC label file (expected scorer/bodyparts/coords)")
    return rows[:3], rows[3:]


def heldout_ids(labels_dir: Path, frac: float, seed: int) -> set[str]:
    """prepare_lp_pooled.py's hold-out, recomputed: frame ids (file names)
    from every view's CSV, sorted, then random.Random(seed).sample."""
    names = set()
    for f in sorted(labels_dir.glob("CollectedData_*.csv")):
        _, rows = read_labels(f)
        names.update(Path(r[0]).name for r in rows)
    ids = sorted(names)
    return set(random.Random(seed).sample(ids, round(len(ids) * frac)))


def summarise_errors(errs: list[float]) -> dict:
    if not errs:
        return {"n": 0}
    out = {"n": len(errs), "median_px": pct(errs, 50), "mean_px": statistics.fmean(errs),
           "p90_px": pct(errs, 90)}
    for t in PCK_PX:
        out[f"pck{t}"] = sum(e <= t for e in errs) / len(errs)
    return out


def cmd_frames(a) -> None:
    det, meta = open_detector(a.hef)
    names = list(meta.keypoint_names)
    views = a.views or sorted(f.stem[len("CollectedData_"):]
                              for f in a.labels_dir.glob("CollectedData_*.csv"))
    if not views:
        die(f"no CollectedData_<view>.csv in {a.labels_dir}")
    held = heldout_ids(a.labels_dir, a.heldout_frac, a.seed)
    a.out.mkdir(parents=True, exist_ok=True)

    # errs[method][split][kp] -> list of px errors
    errs = {m: {s: {k: [] for k in names} for s in ("heldout", "train")}
            for m in ("exact", "windowed")}
    exact_vs_windowed = {"conf_ge_thr": [], "conf_lt_thr": []}
    t_hailo, t_dec = [], {"exact": [], "windowed": []}
    sizes = set()
    per_row = []
    for view in views:
        header, rows = read_labels(a.labels_dir / f"CollectedData_{view}.csv")
        bodyparts = header[1][1::2]
        if list(bodyparts) != names:
            die(f"{view}: label keypoints {bodyparts} != model's {names}")
        for r in rows:
            name = Path(r[0]).name
            vals = r[1:]
            if not any(v.strip() for v in vals):
                continue
            img = cv2.imread(str(a.labels_dir / "frames" / view / name))
            if img is None:
                die(f"can't read {a.labels_dir / 'frames' / view / name}")
            h, w = img.shape[:2]
            sizes.add((w, h))
            t0 = time.perf_counter()
            raw = det.infer(img)
            t1 = time.perf_counter()
            t_hailo.append((t1 - t0) * 1000)
            res = {}
            for m in ("exact", "windowed"):
                t2 = time.perf_counter()
                res[m] = decode(raw, meta, out_size=(w, h), method=m)
                t_dec[m].append((time.perf_counter() - t2) * 1000)
            split = "heldout" if name in held else "train"
            row = {"view": view, "image": name, "split": split}
            for i, k in enumerate(names):
                xs, ys = vals[2 * i].strip(), vals[2 * i + 1].strip()
                ex, ey, ec = (float(v) for v in res["exact"][i])
                wx, wy, _ = (float(v) for v in res["windowed"][i])
                row[f"{k}_conf"] = round(ec, 4)
                band = "conf_ge_thr" if ec >= a.thr else "conf_lt_thr"
                exact_vs_windowed[band].append(float(np.hypot(ex - wx, ey - wy)))
                if not (xs and ys):
                    continue
                gx, gy = float(xs), float(ys)
                for m, (px, py) in (("exact", (ex, ey)), ("windowed", (wx, wy))):
                    e = float(np.hypot(px - gx, py - gy))
                    errs[m][split][k].append(e)
                    if m == "exact":
                        row[f"{k}_err_px"] = round(e, 2)
            per_row.append(row)
    det.close()

    summary = {"hef": a.hef.name, "views": views, "image_sizes": sorted(sizes),
               "heldout_moments": len(held), "images": len(per_row),
               "timing_ms": {"hailo": stats_ms(t_hailo),
                             "decode_exact": stats_ms(t_dec["exact"]),
                             "decode_windowed": stats_ms(t_dec["windowed"])},
               "exact_vs_windowed_px": {"thr": a.thr, **{
                   b: summarise_errors(v) for b, v in exact_vs_windowed.items()}},
               "accuracy": {}}
    for m in errs:
        summary["accuracy"][m] = {}
        for s in errs[m]:
            allk = [e for k in names for e in errs[m][s][k]]
            summary["accuracy"][m][s] = {
                "all": summarise_errors(allk),
                "per_keypoint": {k: summarise_errors(errs[m][s][k]) for k in names}}
    (a.out / "summary.json").write_text(json.dumps(summary, indent=2))
    cols = sorted({c for r in per_row for c in r},
                  key=lambda c: (c not in ("view", "image", "split"), c))
    with (a.out / "per_image.csv").open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=cols)
        wr.writeheader()
        wr.writerows(per_row)

    print(f"{len(per_row)} labelled images, {len(views)} views, "
          f"{len(held)} held-out moments; image sizes {sorted(sizes)}")
    tm = summary["timing_ms"]
    print(f"Hailo p50 {tm['hailo']['p50']:.1f} ms, decode exact p50 "
          f"{tm['decode_exact']['p50']:.1f} ms, windowed p50 "
          f"{tm['decode_windowed']['p50']:.1f} ms")
    for m in ("exact", "windowed"):
        for s in ("heldout", "train"):
            x = summary["accuracy"][m][s]["all"]
            if x["n"]:
                print(f"  {m:8s} {s:7s}: median {x['median_px']:.1f} px, p90 "
                      f"{x['p90_px']:.1f} px, PCK@10 {x['pck10']:.0%}, @20 "
                      f"{x['pck20']:.0%} (n={x['n']})")
    print("  held-out, exact, per keypoint (median px):")
    pk = summary["accuracy"]["exact"]["heldout"]["per_keypoint"]
    print("   " + ", ".join(f"{k} {v['median_px']:.1f}" for k, v in pk.items() if v["n"]))
    ew = summary["exact_vs_windowed_px"]
    for b, lab in (("conf_ge_thr", ">="), ("conf_lt_thr", "<")):
        x = ew[b]
        if x["n"]:
            print(f"  exact vs windowed, conf {lab} {a.thr}: median "
                  f"{x['median_px']:.2f} px, p90 {x['p90_px']:.2f} px (n={x['n']})")
    print(f"→ {a.out}/summary.json, per_image.csv")


# ── video throughput ─────────────────────────────────────────────────────────

def cmd_video(a) -> None:
    det, meta = open_detector(a.hef)
    names = list(meta.keypoint_names)
    cap = cv2.VideoCapture(str(a.video))
    if not cap.isOpened():
        die(f"can't open {a.video}")
    fps_in = cap.get(cv2.CAP_PROP_FPS) or 0.0
    a.out.mkdir(parents=True, exist_ok=True)
    writer = None
    t_read, t_prep, t_hailo, t_dec, t_total = [], [], [], [], []
    rows = []
    conf_sum = np.zeros(len(names))
    n = 0
    from modules.lp_decode import prepare_input
    wall0 = time.perf_counter()
    while a.max_frames is None or n < a.max_frames:
        t0 = time.perf_counter()
        ok, frame = cap.read()
        if not ok:
            break
        t1 = time.perf_counter()
        inp = prepare_input(frame, meta.input_size)
        t2 = time.perf_counter()
        raw = np.asarray(det._hailo.run(inp), dtype=np.float32)
        t3 = time.perf_counter()
        h, w = frame.shape[:2]
        kp = decode(raw, meta, out_size=(w, h), method=a.decode)
        t4 = time.perf_counter()
        t_read.append((t1 - t0) * 1000)
        t_prep.append((t2 - t1) * 1000)
        t_hailo.append((t3 - t2) * 1000)
        t_dec.append((t4 - t3) * 1000)
        t_total.append((t4 - t0) * 1000)
        conf_sum += kp[:, 2]
        row = [n]
        for x, y, c in kp:
            row += [f"{x:.3f}", f"{y:.3f}", f"{c:.4f}"]
        rows.append(row)
        if a.overlay:
            if writer is None:
                writer = cv2.VideoWriter(str(a.out / f"{a.video.stem}_lp.mp4"),
                                         cv2.VideoWriter_fourcc(*"mp4v"),
                                         fps_in or 30, (w, h))
            idx = {k: i for i, k in enumerate(names)}
            for p, q in meta.skeleton:
                if kp[idx[p], 2] >= a.thr and kp[idx[q], 2] >= a.thr:
                    cv2.line(frame, tuple(int(v) for v in kp[idx[p], :2]),
                             tuple(int(v) for v in kp[idx[q], :2]), (255, 200, 0), 3)
            for x, y, c in kp:
                if c >= a.thr:
                    cv2.circle(frame, (int(x), int(y)), 7, (0, 0, 255), -1)
            writer.write(frame)
        n += 1
        if n % 300 == 0:
            print(f"  {n} frames, {n / (time.perf_counter() - wall0):.1f} fps so far",
                  flush=True)
    wall = time.perf_counter() - wall0
    cap.release()
    if writer is not None:
        writer.release()
    det.close()
    if not n:
        die("no frames read")

    worker = [h + d for h, d in zip(t_hailo, t_dec)]
    summary = {"hef": a.hef.name, "video": a.video.name, "frames": n,
               "video_fps": fps_in, "decode": a.decode, "wall_s": wall,
               "end_to_end_fps": n / wall,
               "camera_worker_fps_p50": 1000 / pct(worker, 50),
               "timing_ms": {"video_read": stats_ms(t_read), "resize": stats_ms(t_prep),
                             "hailo": stats_ms(t_hailo), "decode": stats_ms(t_dec),
                             "hailo_plus_decode": stats_ms(worker),
                             "total": stats_ms(t_total)},
               "mean_conf": {k: float(c / n) for k, c in zip(names, conf_sum)}}
    (a.out / "summary.json").write_text(json.dumps(summary, indent=2))
    with (a.out / f"{a.video.stem}_keypoints.csv").open("w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["frame"] + [f"kp_{k}_{c}" for k in names for c in ("x", "y", "conf")])
        wr.writerows(rows)

    tm = summary["timing_ms"]
    print(f"{n} frames of {a.video.name} ({fps_in:.0f} fps source) in {wall:.1f} s "
          f"= {summary['end_to_end_fps']:.1f} fps end to end")
    print(f"  p50 ms: read {tm['video_read']['p50']:.1f}, resize "
          f"{tm['resize']['p50']:.1f}, Hailo {tm['hailo']['p50']:.1f}, decode "
          f"({a.decode}) {tm['decode']['p50']:.1f}")
    print(f"  camera worker (Hailo + decode) p50 {tm['hailo_plus_decode']['p50']:.1f} ms "
          f"= {summary['camera_worker_fps_p50']:.1f} frames/s")
    print("  mean confidence: " + ", ".join(f"{k} {v:.2f}"
                                             for k, v in summary["mean_conf"].items()))
    print(f"→ {a.out}/summary.json, {a.video.stem}_keypoints.csv"
          + (f", {a.video.stem}_lp.mp4" if a.overlay else ""))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("frames", "video"):
        s = sub.add_parser(name)
        s.add_argument("--hef", type=Path, default=DEFAULT_HEF)
        s.add_argument("--out", type=Path, default=Path(f"lp_bench_{name}"))
        if name == "frames":
            s.add_argument("--labels-dir", type=Path, required=True)
            s.add_argument("--views", nargs="+")
            s.add_argument("--heldout-frac", type=float, default=0.15)
            s.add_argument("--seed", type=int, default=0)
        else:
            s.add_argument("--video", type=Path, required=True)
            s.add_argument("--max-frames", type=int)
            s.add_argument("--decode", choices=("exact", "windowed"), default="windowed")
            s.add_argument("--overlay", action="store_true")
        s.add_argument("--thr", type=float, default=0.4,
                       help="confidence threshold for drawing / comparing keypoints")
    a = p.parse_args()
    (cmd_frames if a.cmd == "frames" else cmd_video)(a)


if __name__ == "__main__":
    main()
