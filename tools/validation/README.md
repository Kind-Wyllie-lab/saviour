# Validation scripts (paper)

One script per test family; each reads a share root (the controller's
`/home/pi/controller_share`, or a copy of the habitat data) and writes a
`.json` + `.md` report (and plots when matplotlib is available) to `--out`.
Tracking: `plans/validation-tests.md`; reports: `docs/validation/`.

```bash
# plots need matplotlib; the main env doesn't carry it:
python3 -m venv --system-site-packages env-val && env-val/bin/pip install matplotlib
env-val/bin/python -m tools.validation.data_integrity <root> [--full-decode] --out DIR   # D1-D3
env-val/bin/python -m tools.validation.ptp_offsets <root> --out DIR                      # T2, H5, H10
```

| script | tests |
|---|---|
| `data_integrity.py` | D1 files decode, D2 timestamps, D3 session metadata |
| `ptp_offsets.py` | T2 / H5 clock sync, H10 thermal |
| `sessions.py` | shared session/file discovery |
