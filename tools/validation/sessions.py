"""Find SAVIOUR sessions and their files under a share root (shared by the
validation scripts in this folder).

Layout: <root>/<session>/session_metadata.json, session_events.log,
session_gaps.json, <date>/<module>/{config.json, *_timestamps.csv, *.ts|.mp4,
*_recording.json, *_health_metadata_*.csv, *.flac + *_timestamps.txt, ...}.
"""

from __future__ import annotations

import csv
import glob
import json
import os
from dataclasses import dataclass, field

VIDEO_EXT = (".ts", ".mp4", ".mkv", ".h264")
AUDIO_EXT = (".flac", ".wav")


@dataclass
class ModuleDir:
    session: str
    date: str
    module: str
    path: str
    files: list[str] = field(default_factory=list)

    def match(self, *needles: str, ext: tuple[str, ...] | None = None) -> list[str]:
        out = []
        for f in self.files:
            b = os.path.basename(f)
            if all(n in b for n in needles) and (ext is None or b.endswith(ext)):
                out.append(f)
        return sorted(out)

    @property
    def videos(self):
        return self.match(ext=VIDEO_EXT)

    @property
    def audio(self):
        return self.match(ext=AUDIO_EXT)

    @property
    def frame_csvs(self):
        return [f for f in self.match("_timestamps", ext=(".csv",))]

    @property
    def health_csvs(self):
        return self.match("_health_metadata_", ext=(".csv",))


@dataclass
class Session:
    name: str
    path: str
    metadata: dict | None
    modules: list[ModuleDir]


def find_sessions(root: str) -> list[Session]:
    out = []
    for sp in sorted(glob.glob(os.path.join(root, "*"))):
        if not os.path.isdir(sp):
            continue
        meta = None
        mp = os.path.join(sp, "session_metadata.json")
        if os.path.isfile(mp):
            try:
                with open(mp) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                meta = {"_unreadable": True}
        mods = []
        for dp in sorted(glob.glob(os.path.join(sp, "*"))):
            if not os.path.isdir(dp):
                continue
            for mdp in sorted(glob.glob(os.path.join(dp, "*"))):
                if os.path.isdir(mdp):
                    # PENDING_ files are still being exported: not yet data.
                    files = [os.path.join(mdp, f) for f in os.listdir(mdp)
                             if os.path.isfile(os.path.join(mdp, f))
                             and not f.startswith("PENDING_")]
                    mods.append(ModuleDir(os.path.basename(sp), os.path.basename(dp),
                                          os.path.basename(mdp), mdp, files))
        if meta is None and not mods:
            continue
        out.append(Session(os.path.basename(sp), sp, meta, mods))
    return out


def read_csv(path: str) -> list[dict]:
    """Rows of a SAVIOUR CSV, skipping leading '#' comment lines."""
    with open(path, newline="") as f:
        lines = [ln for ln in f if not ln.startswith("#")]
    return list(csv.DictReader(lines, skipinitialspace=True))


def pct(values, q):
    import numpy as np
    return float(np.percentile(values, q)) if len(values) else float("nan")
