"""Validation R5 (part): look for keys and credentials in the working tree
and the whole git history.

  python3 -m tools.validation.secrets_scan [--repo .] [--out DIR] [--no-history]

Patterns: private key blocks, cloud/API token shapes (AWS, GitHub, Slack,
Google, generic bearer/JWT), and assignments of password/secret/token-like
names to literal values. Test fixtures and docs placeholders are reported
separately (allowlist below) so a reviewer can confirm them rather than miss
them. Values are never printed in full: first 4 characters + length.

Writes <out>/secrets_scan.json and secrets_scan.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess

PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY"),
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "slack_token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    "tailscale_key": re.compile(r"\btskey-[a-z]+-[A-Za-z0-9-]{10,}\b"),
    "assignment": re.compile(
        r"""(?i)\b([A-Za-z_]*(?:password|passwd|secret|api_key|apikey|token|psk|passphrase)[A-Za-z_]*)"""
        r"""\s*[:=]\s*["']([^"'\s$<>{}]{6,})["']"""),
}
# Values that are obviously placeholders, test data or documentation.
PLACEHOLDER = re.compile(r"(?i)^(?:x+|\*+|changeme|example|password|secret|test.*|dummy.*|"
                         r"fake.*|placeholder|your[-_].*|<.*>|none|null|redacted|hunter2|"
                         r"admin|pw|s3cret.*|correct.horse.*|wrong.*|bad.*|good.*|right.*)$")
FIXTURE_PATH = re.compile(r"(?:^|/)(?:tests?|fixtures|mock|mock-server|docs)/|_test\.|test_")


def classify(path: str, kind: str, value: str) -> str:
    if kind == "assignment" and PLACEHOLDER.match(value):
        return "placeholder"
    if FIXTURE_PATH.search(path):
        return "fixture"
    return "finding"


def redact(v: str) -> str:
    return f"{v[:4]}… ({len(v)} chars)"


def scan_text(path: str, text: str, where: str, out: list) -> None:
    for kind, rx in PATTERNS.items():
        for m in rx.finditer(text):
            value = m.group(2) if kind == "assignment" else m.group(0)
            line = text.count("\n", 0, m.start()) + 1
            out.append({"where": where, "path": path, "line": line, "kind": kind,
                        "name": m.group(1) if kind == "assignment" else None,
                        "value": redact(value), "class": classify(path, kind, value)})


def scan_tree(repo: str) -> list:
    files = subprocess.run(["git", "-C", repo, "ls-files"], capture_output=True,
                           text=True, check=True).stdout.split("\n")
    out: list = []
    for f in filter(None, files):
        p = os.path.join(repo, f)
        try:
            if os.path.getsize(p) > 2_000_000:
                continue
            with open(p, encoding="utf-8", errors="ignore") as fh:
                scan_text(f, fh.read(), "tree", out)
        except OSError:
            continue
    return out


def scan_history(repo: str) -> list:
    """Added lines in every commit on every ref (git log -p), so a secret
    committed and later removed is still found."""
    proc = subprocess.Popen(["git", "-C", repo, "log", "--all", "-p", "--no-color",
                             "--format=COMMIT %h", "--diff-filter=AM", "-U0"],
                            stdout=subprocess.PIPE, text=True, errors="ignore")
    out: list = []
    commit, path, buf = "?", "?", []

    def flush():
        if buf:
            found: list = []
            scan_text(path, "\n".join(buf), f"history {commit}", found)
            out.extend(found)
            buf.clear()

    for ln in proc.stdout:
        if ln.startswith("COMMIT "):
            flush()
            commit = ln.split()[1]
        elif ln.startswith("+++ "):
            flush()
            path = ln[6:].strip() if ln.startswith("+++ b/") else ln[4:].strip()
        elif ln.startswith("+") and not ln.startswith("+++"):
            buf.append(ln[1:])
    flush()
    proc.wait()
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--out", default=".")
    ap.add_argument("--no-history", action="store_true")
    a = ap.parse_args()
    hits = scan_tree(a.repo) + ([] if a.no_history else scan_history(a.repo))
    # One row per (path, kind, value) for history: the same line appears in many commits.
    seen, uniq = set(), []
    for h in hits:
        k = (h["path"], h["kind"], h["value"], h["where"] == "tree")
        if k not in seen:
            seen.add(k)
            uniq.append(h)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "secrets_scan.json"), "w") as f:
        json.dump(uniq, f, indent=1)
    by = {c: [h for h in uniq if h["class"] == c] for c in ("finding", "fixture", "placeholder")}
    L = ["# Secrets scan (R5)", "",
         f"{len(by['finding'])} finding(s) to review, {len(by['fixture'])} in tests/docs/mocks, "
         f"{len(by['placeholder'])} placeholders.", "", "## Findings", ""]
    for h in by["finding"]:
        L.append(f"- [{h['where']}] `{h['path']}`:{h['line']} {h['kind']}"
                 f"{' ' + h['name'] if h['name'] else ''} = {h['value']}")
    L += ["", "## In tests / docs / mocks (confirm they're not real)", ""]
    for h in by["fixture"][:200]:
        L.append(f"- [{h['where']}] `{h['path']}` {h['kind']}"
                 f"{' ' + h['name'] if h['name'] else ''} = {h['value']}")
    md = "\n".join(L) + "\n"
    with open(os.path.join(a.out, "secrets_scan.md"), "w") as f:
        f.write(md)
    print(md[:6000])


if __name__ == "__main__":
    main()
