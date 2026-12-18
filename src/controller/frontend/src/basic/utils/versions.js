// SAVIOUR version strings, compared like src/shared/versions.py (its twin):
// "v0.12" is a release, "v0.12-35-gc5e74361" a development build 35 commits
// after it; anything else is unreadable (null).
const RE = /^v(\d+(?:\.\d+)*)(?:-(\d+)-g([0-9a-f]+))?(?:-dirty)?$/;

export function parseVersion(text) {
  const m = RE.exec(String(text ?? "").trim());
  if (!m) return null;
  const numbers = m[1].split(".").map(Number);
  while (numbers.length > 1 && numbers[numbers.length - 1] === 0) numbers.pop();
  const ahead = Number(m[2] || 0);
  return { numbers, ahead, commit: m[3] || "", isDev: ahead > 0, tag: `v${numbers.join(".")}` };
}

/** -1 / 0 / 1 as a is older / the same / newer than b; null if unreadable. */
export function compareVersions(a, b) {
  const va = parseVersion(a);
  const vb = parseVersion(b);
  if (!va || !vb) return null;
  const n = Math.max(va.numbers.length, vb.numbers.length);
  for (let i = 0; i < n; i++) {
    const d = (va.numbers[i] ?? 0) - (vb.numbers[i] ?? 0);
    if (d) return Math.sign(d);
  }
  return Math.sign(va.ahead - vb.ahead);
}

/** Offer `latest` as an update: only a release newer than what runs. */
export const updateAvailable = (running, latest) => compareVersions(latest, running) === 1;
