#!/usr/bin/env python3
"""Dual-camera bench test (plans/dual-camera-module.md, step 0).

Runs camera_base's capture pipeline on one or both Pi 5 camera connectors, one
process per camera, and measures what the Pi can hold: encoder drops (CSV rows
vs container frames), capture-interval jitter, CPU per core, SoC temperature
and throttling. Needs only the main env (picamera2, OpenCV, numpy) + ffprobe.
Stop SAVIOUR first (`sudo systemctl stop saviour`): it holds camera 0.

    # the encode-load grid, both cameras at once (30 min a point by default)
    env/bin/python tools/dual_camera_bench.py grid --out ~/dual_bench
    # a one-camera baseline for comparison, short points
    env/bin/python tools/dual_camera_bench.py grid --cameras 0 --duration-s 300 \
        --out ~/dual_bench_single
    # framesync: camera 0 server + camera 1 client here, a client on another Pi
    env/bin/python tools/dual_camera_bench.py grid --points 1920x1080@30 \
        --sync server,client --out ~/dual_sync
    #   (other Pi)  tools/dual_camera_bench.py run --camera 0 --sync client \
    #                   --width 1920 --height 1080 --fps 30 --out ~/dual_sync/...
    # then: env2/bin/python tools/analyse_framesync.py <point dir>

Each grid point writes `<out>/<label>/` holding per camera
`<label>_<host>_c<N>_timestamps.csv` (camera_base's columns; the camera tag
analyse_framesync.py derives is `<host>_c<N>`), the `.ts`, `cN_summary.json`,
plus `system.csv` (1 s samples). `<out>/results.csv` gets one row per camera
per point.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import queue
import re
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

# Camera Module 3 (IMX708) sensor modes: 1536x864 @120 (a 3072x1728 centre crop,
# so a narrower view), 2304x1296 @56 (full view, 2x2 binned), 4608x2592 @14.
# pick_sensor_mode serves each point from the smallest mode that holds it.
DEFAULT_POINTS = [
    "1536x864@30", "1536x864@60", "1920x1080@30", "2304x1296@30", "2304x1296@50",
]
CSV_COLUMNS = [
    "frame_id", "timestamp_ns", "timestamp_utc", "wall_mono_offset_s",
    "delta_ms", "dropped_before", "sync_lag_us", "exposure_time_us",
    "analogue_gain", "colour_gain_r", "colour_gain_b",
]
BUFFER_COUNT = 16  # camera_base._BUFFER_COUNT
STREAM_FPS = 24  # preview throttle above 35 fps, as camera_base._STREAM_FPS
HOST = socket.gethostname().replace("_", "-")
LOCK_PATH = Path("/tmp/dual_camera_bench.lock")
WORKER_ENV = "DUAL_BENCH_WORKER"  # set on a grid's own workers: they skip the lock


def parse_point(text: str) -> tuple[int, int, float]:
    m = re.fullmatch(r"(\d+)x(\d+)@(\d+(?:\.\d+)?)", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad point {text!r}, want WxH@FPS")
    return int(m[1]), int(m[2]), float(m[3])


# ---------------------------------------------------------------------------
# Worker: one camera, one process
# ---------------------------------------------------------------------------

def pick_sensor_mode(modes: list[dict], width: int, height: int, fps: float) -> dict:
    """Smallest mode covering the output size at the frame rate (else largest)."""
    fits = [
        m for m in modes
        if m["size"][0] >= width and m["size"][1] >= height
        and float(m.get("fps", 0)) >= fps
    ]
    if fits:
        return min(fits, key=lambda m: m["size"][0] * m["size"][1])
    return max(modes, key=lambda m: m["size"][0] * m["size"][1])


def run_camera(args: argparse.Namespace) -> int:
    import cv2
    from libcamera import controls as lc
    from picamera2 import MappedArray, Picamera2
    from picamera2.encoders import H264Encoder
    from picamera2.outputs import PyavOutput

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{args.label}_{HOST}_c{args.camera}"
    nominal_ms = 1000.0 / args.fps

    picam2 = Picamera2(args.camera)
    mode = pick_sensor_mode(picam2.sensor_modes, args.width, args.height, args.fps)
    scale = min(1.0, 640 / max(args.width, args.height))
    lores_size = (
        max(2, int(args.width * scale) // 2 * 2),
        max(2, int(args.height * scale) // 2 * 2),
    )
    sync = {
        "server": lc.rpi.SyncModeEnum.Server,
        "client": lc.rpi.SyncModeEnum.Client,
    }.get(args.sync, lc.rpi.SyncModeEnum.Off)
    controls = {
        "FrameRate": args.fps,
        "AeEnable": False,
        "AnalogueGain": 1.0,
        "ExposureTime": int(1_000_000 / args.fps),
        "NoiseReductionMode": 1,
        "SyncMode": sync,
    }
    config = picam2.create_video_configuration(
        main={"size": (args.width, args.height), "format": "RGB888"},
        lores={"size": lores_size, "format": "RGB888"},
        sensor={"output_size": mode["size"], "bit_depth": mode["bit_depth"]},
        controls=controls,
        buffer_count=BUFFER_COUNT,
    )
    picam2.configure(config)

    rows: queue.SimpleQueue = queue.SimpleQueue()
    state = {
        "frame_id": 0, "last_ts": None, "dropped": 0, "deltas": [],
        "cb_ms": [], "sync_ready_frame": None, "encoding": False,
        "last_preview": 0.0, "preview_frames": 0,
    }
    preview_interval = 0.0 if args.fps <= 35 else 1.0 / STREAM_FPS

    def wall_mono_offset_ns() -> int:
        return int((time.time() - time.monotonic()) * 1e9)

    def pre_callback(request) -> None:
        t0 = time.perf_counter()
        md = request.get_metadata()
        sensor_ts = md.get("SensorTimestamp")
        if sensor_ts is None:
            return
        off = wall_mono_offset_ns()
        ts = sensor_ts + off
        if state["sync_ready_frame"] is None and md.get("SyncReady"):
            state["sync_ready_frame"] = state["frame_id"]
        delta = 0.0 if state["last_ts"] is None else (ts - state["last_ts"]) / 1e6
        dropped = max(0, round(delta / nominal_ms) - 1) if delta else 0
        state["last_ts"] = ts
        text = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts / 1e9))
        with MappedArray(request, "main") as m:
            cv2.putText(m.array, f"{text} c{args.camera}", (10, 40),
                        cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        if state["encoding"]:
            state["frame_id"] += 1
            if delta:
                state["deltas"].append(delta)
            state["dropped"] += dropped
            rows.put([
                state["frame_id"], ts,
                time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts / 1e9))
                + f".{ts % 1_000_000_000:09d}Z",
                f"{off / 1e9:.6f}", f"{delta:.3f}", dropped,
                md.get("SyncTimer", ""), md.get("ExposureTime", ""),
                md.get("AnalogueGain", ""),
                *(md.get("ColourGains") or ("", "")),
            ])
        state["cb_ms"].append((time.perf_counter() - t0) * 1000)

    def post_callback(request) -> None:
        now = time.monotonic()
        if now - state["last_preview"] < preview_interval:
            return
        state["last_preview"] = now
        with MappedArray(request, "lores") as m:
            cv2.imencode(".jpg", m.array, [cv2.IMWRITE_JPEG_QUALITY, 70])
        state["preview_frames"] += 1

    picam2.pre_callback = pre_callback
    picam2.post_callback = post_callback

    csv_path = out / f"{stem}_timestamps.csv"
    stop = threading.Event()

    def writer() -> None:
        with csv_path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_COLUMNS)
            while not stop.is_set() or not rows.empty():
                try:
                    w.writerow(rows.get(timeout=0.2))
                except queue.Empty:
                    continue

    threading.Thread(target=writer, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    picam2.start()
    time.sleep(args.settle_s)  # let AE/sync settle before the file starts
    ts_path = out / f"{stem}.ts"
    encoder = H264Encoder(bitrate=int(args.bitrate_mb * 1_000_000))
    picam2.start_encoder(encoder, PyavOutput(str(ts_path), format="mpegts"),
                         name="main")
    state["encoding"] = True
    t_start = time.monotonic()
    while not stop.is_set() and time.monotonic() - t_start < args.duration_s:
        time.sleep(0.5)
    state["encoding"] = False
    picam2.stop_encoder()
    picam2.stop()
    picam2.close()
    stop.set()
    time.sleep(0.5)

    deltas = sorted(state["deltas"])
    cb = sorted(state["cb_ms"])

    def pct(xs: list[float], p: float) -> float | None:
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None

    summary = {
        "camera": args.camera, "host": HOST, "label": args.label,
        "width": args.width, "height": args.height, "fps": args.fps,
        "sensor_mode": {"size": list(mode["size"]), "bit_depth": mode["bit_depth"]},
        "sync": args.sync, "bitrate_mb": args.bitrate_mb,
        "duration_s": round(time.monotonic() - t_start, 1),
        "csv_rows": state["frame_id"],
        "container_frames": count_ts_frames(ts_path),
        "dropped_before_total": state["dropped"],
        "delta_ms_median": round(statistics.median(deltas), 3) if deltas else None,
        "delta_ms_p99": pct(deltas, 0.99), "delta_ms_max": pct(deltas, 1.0),
        "callback_ms_median": pct(cb, 0.5), "callback_ms_p99": pct(cb, 0.99),
        "preview_frames": state["preview_frames"],
        "sync_ready_frame": state["sync_ready_frame"],
    }
    if summary["container_frames"] is not None:
        summary["encoder_drops"] = summary["csv_rows"] - summary["container_frames"]
    (out / f"c{args.camera}_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))
    return 0


def count_ts_frames(path: Path) -> int | None:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=600,
        )
        # MPEG-TS prints the stream once under its program and once on its own
        # ("1801\n\n1801\n"): take the first value.
        return int(r.stdout.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------------------
# System sampler + grid orchestration
# ---------------------------------------------------------------------------

def read_cpu() -> list[tuple[int, int]]:
    """(busy, total) jiffies per core from /proc/stat."""
    cores = []
    with open("/proc/stat") as f:
        for line in f:
            if re.match(r"cpu\d+ ", line):
                v = [int(x) for x in line.split()[1:]]
                idle = v[3] + v[4]
                cores.append((sum(v) - idle, sum(v)))
    return cores


def read_temp_c() -> float | None:
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        return None


def get_throttled() -> str:
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                           text=True, timeout=5)
        return r.stdout.strip().split("=")[-1]
    except (OSError, subprocess.TimeoutExpired):
        return ""


def read_meminfo_kb(*keys: str) -> list[int | None]:
    vals: dict[str, int] = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                name, _, rest = line.partition(":")
                vals[name] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return [vals.get(k) for k in keys]


def block_device_of(path: Path) -> str | None:
    """Kernel name (e.g. mmcblk0p2) of the block device holding `path`."""
    st = path.stat()
    dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    try:
        for line in Path(f"/sys/dev/block/{dev}/uevent").read_text().splitlines():
            if line.startswith("DEVNAME="):
                return line.split("=", 1)[1]
    except OSError:
        pass
    return None


def read_diskstats_raw(dev: str) -> list[int] | None:
    """/proc/diskstats counters for `dev` (index 0 = reads completed; 4 writes
    completed, 6 sectors written, 7 ms spent writing, 8 requests in flight)."""
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                p = line.split()
                if p[2] == dev:
                    return [int(x) for x in p[3:]]
    except (OSError, ValueError, IndexError):
        pass
    return None


def read_diskstats(dev: str) -> tuple[int, int] | None:
    """(reads + writes completed, requests in flight) for `dev`."""
    raw = read_diskstats_raw(dev)
    return (raw[0] + raw[4], raw[8]) if raw else None


def disk_rates(prev: list[int] | None, cur: list[int] | None,
               dt: float) -> list[float | int | None]:
    """[write MB/s, mean write latency ms (iostat w_await), in flight] between
    two samples: the latency is what a camera's file write waits on."""
    if not prev or not cur or dt <= 0:
        return [None, None, None]
    writes = cur[4] - prev[4]
    mb_s = (cur[6] - prev[6]) * 512 / 1e6 / dt
    await_ms = (cur[7] - prev[7]) / writes if writes else 0.0
    return [round(mb_s, 2), round(await_ms, 1), cur[8]]


DISK_POLL_S = 0.05
DISK_STALL_MS = 100.0


def watch_disk(dev: str, path: Path, stop: threading.Event) -> dict:
    """Log every interval of >= DISK_STALL_MS in which `dev` had requests in
    flight but completed none: the storage stall that would hold up a camera's
    file writes (and, past its ~0.5 s of buffers, drop frames on every camera
    writing to that device at once). Only reads kernel counters."""
    stalls: list[float] = []
    last = read_diskstats(dev)
    if last is None:
        return {}
    stall_start = None  # (monotonic, wall, dirty_kb, writeback_kb)
    max_inflight = 0
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["start_utc", "duration_ms", "max_in_flight",
                    "dirty_kb_at_start", "writeback_kb_at_start"])
        while not stop.wait(DISK_POLL_S):
            cur = read_diskstats(dev)
            if cur is None:
                continue
            done, inflight = cur
            if inflight > 0 and done == last[0]:
                if stall_start is None:
                    stall_start = (time.monotonic(), time.time(),
                                   *read_meminfo_kb("Dirty", "Writeback"))
                    max_inflight = 0
                max_inflight = max(max_inflight, inflight)
            elif stall_start is not None:
                ms = (time.monotonic() - stall_start[0]) * 1000
                if ms >= DISK_STALL_MS:
                    stalls.append(ms)
                    wall = stall_start[1]
                    w.writerow([
                        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(wall))
                        + f".{int(wall % 1 * 1000):03d}Z",
                        round(ms), max_inflight, stall_start[2], stall_start[3],
                    ])
                    f.flush()
                stall_start = None
            last = cur
    return {
        "disk_dev": dev,
        "disk_stalls": len(stalls),
        "disk_stall_max_ms": round(max(stalls)) if stalls else 0,
    }


def _watch_disk_into(result: dict, dev: str, path: Path,
                     stop: threading.Event) -> None:
    result.update(watch_disk(dev, path, stop))


def sample_system(path: Path, stop: threading.Event,
                  dev: str | None = None) -> dict:
    prev = read_cpu()
    disk_prev = read_diskstats_raw(dev) if dev else None
    awaits: list[float] = []
    busy_means: list[float] = []
    temps: list[float] = []
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "temp_c"] + [f"cpu{i}_pct" for i in range(len(prev))]
                   + ["dirty_kb", "writeback_kb", "write_mb_s", "write_await_ms",
                      "disk_in_flight"])
        t0 = time.monotonic()
        t_prev = t0
        while not stop.wait(1.0):
            cur = read_cpu()
            now = time.monotonic()
            disk_cur = read_diskstats_raw(dev) if dev else None
            disk = disk_rates(disk_prev, disk_cur, now - t_prev)
            disk_prev, t_prev = disk_cur, now
            if disk[1] is not None:
                awaits.append(disk[1])
            pcts = [
                100 * (b1 - b0) / max(1, t1 - t0_)
                for (b0, t0_), (b1, t1) in zip(prev, cur)
            ]
            prev = cur
            temp = read_temp_c()
            if temp is not None:
                temps.append(temp)
            busy_means.append(sum(pcts) / len(pcts))
            w.writerow([round(time.monotonic() - t0, 1), temp]
                       + [round(p, 1) for p in pcts]
                       + read_meminfo_kb("Dirty", "Writeback") + disk)
            f.flush()
    return {
        "cpu_mean_pct": round(statistics.mean(busy_means), 1) if busy_means else None,
        "cpu_max_pct": round(max(busy_means), 1) if busy_means else None,
        "temp_max_c": max(temps) if temps else None,
        "write_await_max_ms": max(awaits) if awaits else None,
    }


def _sample_into(result: dict, path: Path, stop: threading.Event,
                 dev: str | None) -> None:
    result.update(sample_system(path, stop, dev))


def run_grid(args: argparse.Namespace) -> int:
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    cameras = [int(c) for c in args.cameras.split(",")]
    syncs = args.sync.split(",") if args.sync else ["none"] * len(cameras)
    if len(syncs) != len(cameras):
        sys.exit("--sync needs one role per camera, e.g. server,client")
    results = out / "results.csv"
    new = not results.exists()
    fields = [
        "label", "camera", "sync", "width", "height", "fps", "csv_rows",
        "container_frames", "encoder_drops", "dropped_before_total",
        "delta_ms_median", "delta_ms_p99", "delta_ms_max", "callback_ms_p99",
        "sync_ready_frame", "cpu_mean_pct", "cpu_max_pct", "temp_max_c",
        "disk_dev", "disk_stalls", "disk_stall_max_ms", "write_await_max_ms",
        "throttled_before", "throttled_after",
    ]
    for point in args.points:
        width, height, fps = parse_point(point)
        label = f"{width}x{height}p{fps:g}_" + "-".join(
            f"c{c}{s[0]}" for c, s in zip(cameras, syncs))
        pdir = out / label
        print(f"=== {label}: {args.duration_s:g} s", flush=True)
        throttled_before = get_throttled()
        stop = threading.Event()
        sys_result: dict = {}
        pdir.mkdir(parents=True, exist_ok=True)
        disk_dev = block_device_of(pdir)
        sampler = threading.Thread(
            target=_sample_into,
            args=(sys_result, pdir / "system.csv", stop, disk_dev),
            daemon=True,
        )
        disk_watcher = threading.Thread(
            target=_watch_disk_into,
            args=(sys_result, disk_dev, pdir / "disk_stalls.csv", stop),
            daemon=True,
        ) if disk_dev else None
        procs = [
            subprocess.Popen([
                sys.executable, __file__, "run", "--camera", str(cam),
                "--width", str(width), "--height", str(height), "--fps", str(fps),
                "--sync", sync, "--bitrate-mb", str(args.bitrate_mb),
                "--duration-s", str(args.duration_s), "--settle-s",
                str(args.settle_s), "--label", label, "--out", str(pdir),
            ], env={**os.environ, WORKER_ENV: "1"})
            for cam, sync in zip(cameras, syncs)
        ]
        sampler.start()
        if disk_watcher:
            disk_watcher.start()
        try:
            for p in procs:
                p.wait()
        except KeyboardInterrupt:
            for p in procs:
                p.send_signal(signal.SIGTERM)
            for p in procs:
                p.wait()
            stop.set()
            sampler.join()
            if disk_watcher:
                disk_watcher.join()
            return 130
        stop.set()
        sampler.join()
        if disk_watcher:
            disk_watcher.join()
        for cam, p in zip(cameras, procs):
            if p.returncode:
                print(f"    camera {cam} worker exited {p.returncode}", flush=True)
        throttled_after = get_throttled()
        with results.open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
                new = False
            for cam in cameras:
                sp = pdir / f"c{cam}_summary.json"
                s = json.loads(sp.read_text()) if sp.exists() else {"camera": cam}
                w.writerow({**s, **sys_result, "label": label,
                            "throttled_before": throttled_before,
                            "throttled_after": throttled_after})
        print(f"    cpu {sys_result} throttled {throttled_after}", flush=True)
        time.sleep(args.cooldown_s)
    print(f"results: {results}")
    return 0


def take_lock():
    """One bench at a time: a second copy would fight the first for the cameras
    (`Device or resource busy`) and skew its drops and CPU figures."""
    fh = LOCK_PATH.open("a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.seek(0)
        holder = fh.read().strip() or "?"
        sys.exit(f"another dual_camera_bench is running (pid {holder}); "
                 f"wait for it or stop it first")
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh  # held until this process exits


def main() -> int:
    # libcamera logs every stream configuration at INFO, burying the summaries;
    # LIBCAMERA_LOG_LEVELS=*:INFO in the environment brings it back.
    os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:ERROR")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bitrate-mb", type=float, default=5.0,
                        help="H.264 bitrate, Mbit/s (camera_base default 5)")
    common.add_argument("--duration-s", type=float, default=1800.0)
    common.add_argument("--settle-s", type=float, default=5.0)
    common.add_argument("--out", required=True)

    r = sub.add_parser("run", parents=[common], help="one camera (worker)")
    r.add_argument("--camera", type=int, default=0)
    r.add_argument("--width", type=int, required=True)
    r.add_argument("--height", type=int, required=True)
    r.add_argument("--fps", type=float, required=True)
    r.add_argument("--sync", choices=["none", "server", "client"], default="none")
    r.add_argument("--label", default="bench")

    g = sub.add_parser("grid", parents=[common], help="grid of points, all cameras")
    g.add_argument("--cameras", default="0,1")
    g.add_argument("--points", nargs="+", default=DEFAULT_POINTS)
    g.add_argument("--sync", default="",
                   help="roles per camera, e.g. server,client (default none)")
    g.add_argument("--cooldown-s", type=float, default=60.0)

    args = ap.parse_args()
    lock = None if os.environ.get(WORKER_ENV) else take_lock()  # noqa: F841 -- held open
    return run_camera(args) if args.cmd == "run" else run_grid(args)


if __name__ == "__main__":
    sys.exit(main())
