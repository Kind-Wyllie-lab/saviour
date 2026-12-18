"""Validation R5 (security): secrets in the repo and its history, and the
controller's listening services and wlan0 firewall against
docs/NETWORK_FIREWALL.md.

  python3 -m tools.validation.security_check [--repo .] [--no-history]
      [--live] [--out DIR]

Secrets: regexes for private keys, cloud/API tokens and hard-coded
passwords, run over every tracked file and over every added line in the
full history (`git log --all -p`). Matches are reported redacted (first 4
characters) with file and commit, never in full. Known-safe matches (test
fixtures, documented defaults) are listed separately via ALLOW.

--live (run on the controller, needs sudo): listening sockets (`ss -ltnup`)
vs the documented services, and the SAVIOUR-WLAN-IN chain ends in a drop.
The public image check (no keys baked into the image) needs the image and
is not done here.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess

PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "aws_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "tailscale_key": re.compile(r"\btskey-[a-z]+-[A-Za-z0-9]{10,}"),
    "password_assignment": re.compile(
        r"""(?i)\b(?:password|passwd|pwd|secret|api_key|token)\b["']?\s*[:=]\s*["']([^"'\s$<{]{6,})["']"""),
}
# Matches that are deliberate: documented defaults and test fixtures.
ALLOW = [
    re.compile(r"(?i)DEFAULT_ADMIN_PASSWORD"),
    re.compile(r"/tests?/|test_|_test\.|fixtures|mock", re.I),
    re.compile(r"(?i)example|placeholder|changeme|your[-_]"),
]
DOCUMENTED = {5000, 80, 5555, 5556, 445, 139, 137, 138, 53, 67, 22, 5353, 41641, 546, 68}


def _redact(s: str) -> str:
    return s[:4] + "…" if len(s) > 4 else "…"


def _scan_line(line: str):
    for name, rx in PATTERNS.items():
        m = rx.search(line)
        if m:
            yield name, (m.group(1) if m.groups() else m.group(0))


def scan_tree(repo: str) -> list[dict]:
    files = subprocess.run(["git", "-C", repo, "ls-files"], capture_output=True,
                           text=True, check=True).stdout.split("\n")
    out = []
    for f in filter(None, files):
        p = os.path.join(repo, f)
        try:
            with open(p, errors="ignore") as fh:
                for i, line in enumerate(fh, 1):
                    for name, val in _scan_line(line):
                        out.append({"where": f"{f}:{i}", "kind": name, "value": _redact(val),
                                    "allowed": any(a.search(f) or a.search(line) for a in ALLOW)})
        except (OSError, UnicodeDecodeError):
            continue
    return out


def scan_history(repo: str) -> list[dict]:
    proc = subprocess.Popen(["git", "-C", repo, "log", "--all", "-p", "--no-color",
                             "--format=COMMIT %h", "--diff-filter=AM"],
                            stdout=subprocess.PIPE, text=True, errors="ignore")
    out, commit, path, seen = [], None, None, set()
    for line in proc.stdout:
        if line.startswith("COMMIT "):
            commit = line.split()[1]
        elif line.startswith("+++ "):
            path = line[6:].strip()
        elif line.startswith("+") and not line.startswith("+++"):
            for name, val in _scan_line(line):
                key = (name, val, path)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"where": f"{commit} {path}", "kind": name, "value": _redact(val),
                            "allowed": any(a.search(path or "") or a.search(line) for a in ALLOW)})
    proc.wait()
    return out


def live_checks() -> dict:
    ss = subprocess.run(["sudo", "ss", "-ltnupH"], capture_output=True, text=True).stdout
    listen = []
    for ln in ss.splitlines():
        p = ln.split()
        if len(p) < 5:
            continue
        addr = p[4]
        host, _, port = addr.rpartition(":")
        if host.startswith(("127.", "[::1]")) or not port.isdigit():
            continue
        prog = re.search(r'\(\("([^"]+)"', ln)
        wide = host in ("0.0.0.0", "*", "[::]")
        listen.append({"proto": p[0], "addr": addr, "port": int(port),
                       "program": prog.group(1) if prog else "?", "all_interfaces": wide,
                       "documented": int(port) in DOCUMENTED})
    nft = subprocess.run(["sudo", "nft", "list", "ruleset"], capture_output=True, text=True).stdout
    chains = re.findall(r"chain SAVIOUR-WLAN-IN \{(.*?)\}", nft, re.S)
    return {"listening": listen,
            "wlan_chains": len(chains),
            "wlan_default_drop": bool(chains) and all(c.strip().splitlines()[-1].strip().endswith("drop")
                                                      for c in chains),
            "wlan_hooked": 'iifname "wlan0"' in nft and "jump SAVIOUR-WLAN-IN" in nft}


def report(res) -> str:
    L = ["# Security (R5)", ""]
    for key, title in (("tree", "Tracked files"), ("history", "Git history (all added lines)")):
        if key not in res:
            continue
        items = res[key]
        bad = [x for x in items if not x["allowed"]]
        L += [f"## {title}", "", f"{len(items)} match(es), {len(bad)} not on the allow list.", ""]
        for x in bad[:200]:
            L.append(f"- {x['kind']} `{x['value']}` at {x['where']}")
        L.append("")
    if "live" in res:
        lv = res["live"]
        L += ["## Controller services and firewall", "",
              f"wlan0 chain hooked: {lv['wlan_hooked']}; ends in drop: {lv['wlan_default_drop']} "
              f"({lv['wlan_chains']} chain(s), IPv4 + IPv6).", "",
              "| program | address | all interfaces | in the doc |", "|---|---|---|---|"]
        for x in sorted(lv["listening"], key=lambda x: x["port"]):
            L.append(f"| {x['program']} | {x['proto']} {x['addr']} | {'yes' if x['all_interfaces'] else ''} | "
                     f"{'yes' if x['documented'] else '**no**'} |")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--no-history", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    res = {"tree": scan_tree(a.repo)}
    if not a.no_history:
        res["history"] = scan_history(a.repo)
    if a.live:
        res["live"] = live_checks()
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "security_check.json"), "w") as f:
        json.dump(res, f, indent=1)
    md = report(res)
    with open(os.path.join(a.out, "security_check.md"), "w") as f:
        f.write(md)
    print(md)


if __name__ == "__main__":
    main()
