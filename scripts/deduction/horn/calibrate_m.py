"""Find, per model, the chain length m at which the lem arm fails 2-3 theories in 10.

Searches a ladder of lem-only calibration rungs (`<calib_root>/calib_m<m>`): starts at `--start`
(a prior from the closest calibrated relative) and runs `--seeds` (default 10 theories, 200-209).
Moves to the next longer chain while pass rate exceeds `--hi`, or shorter while below `--lo`.
Stops when the rate is inside [lo, hi] (7 or 8 passes out of 10 by default), when the target is
bracketed by two adjacent levels, or at the end of the ladder. Picks the level nearest the
target crossing of a logistic fit over the levels run (`calibration_pick`). Keeps every level
run in `<out_dir>/<spec_key>_m<m>.jsonl`, never runs a level twice, and re-sends exception rows
by rerunning up to three times. Supports `bedrock` (`bedrock_sweep.py`) and `openai` (a served
vLLM endpoint via `sweep.py`). Unknown options are forwarded verbatim to the sweep script.
Writes `<out_dir>/<spec_key>_calibration.json`.

Example:
    python scripts/deduction/horn/calibrate_m.py --calib-root <root> --out-dir <dir> \\
        --model zai.glm-4.7-flash --spec-key glm-4.7-flash --start 12 [--extra-fields '{...}']
    python scripts/deduction/horn/calibrate_m.py --backend openai \\
        --endpoint http://127.0.0.1:8100/v1 --api-key <key> --calib-root <root> \\
        --out-dir <dir> --model qwen3.5-122b-a10b --spec-key qwen3.5-122b-a10b --start 64
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from calibration_pick import (  # noqa: E402  pylint: disable=wrong-import-position
    pick,
    read_rows,
    tally,
)

#: Sweep options whose calibration value differs from the sweep's own default.
SWEEP_DEFAULTS = [
    "--replicates", "1", "--max-tokens", "131072", "--concurrency", "10", "--timeout", "3600",
]  # fmt: skip


def run_level(a: argparse.Namespace, m: int) -> tuple[int, int, int, int]:
    """Run (or resume) the lem arm at level `m`, print, and return its `tally`.

    Forwards `a.sweep_args` to the sweep script and retries up to 3 times if exception rows remain.
    """
    out = Path(a.out_dir) / f"{a.spec_key}_m{m}.jsonl"
    if a.backend == "bedrock":
        script, extra = "bedrock_sweep.py", ["--extra-fields", a.extra_fields] if a.extra_fields else []
    else:
        script, extra = "sweep.py", ["--endpoint", a.endpoint, "--api-key", "EMPTY"]
    cmd = [
        sys.executable, str(HERE / script), *SWEEP_DEFAULTS, *extra, *a.sweep_args,
        "--model", a.model, "--spec-key", a.spec_key, "--arms", "lem",
        "--rung-dir", str(Path(a.calib_root) / f"calib_m{m}"), "--out", str(out),
    ]  # fmt: skip
    if a.seeds:
        cmd += ["--seeds", a.seeds]
    counts = (0, 0, 0, 0)
    for _ in range(3):  # rerun picks up exception rows
        if subprocess.run(cmd, check=False).returncode == 2:  # argparse's usage error
            raise SystemExit(f"{script} rejected its options: {a.sweep_args}")
        if out.exists():
            counts = tally([r for r in read_rows(out) if r.get("model") == a.model])
        if counts[1] and not counts[3]:
            break
    passed, n, length, exceptions = counts
    if not n:
        raise SystemExit(f"{a.spec_key} m={m}: no scored rows")
    print(f"[calibrate] {a.spec_key} m={m}: lem {100*passed/n:.1f}% (n={n}, length {length}, exc {exceptions})", flush=True)
    return counts


def next_level(ladder: list[int], seen: dict[int, float], m: int, lo: float, hi: float) -> int | None:
    """Return the next level to run after `m`, or None when the search is done.

    Stops when `seen[m]` is inside `[lo, hi]`, when the nearest previously run level in the search
    direction is inside the band or on its other side (target bracketed), or at the end of
    `ladder`. Skips levels already run on the same side of the band (for example by `--fan-out`).

    Args:
        seen: Mapping from level to pass rate.
    """
    rate = seen[m]
    if lo <= rate <= hi:
        return None
    step = 1 if rate > hi else -1
    i = ladder.index(m) + step
    while 0 <= i < len(ladder):
        lvl = ladder[i]
        if lvl not in seen:
            return lvl
        if (seen[lvl] > hi) != (step == 1) or lo <= seen[lvl] <= hi:
            return None  # inside the band or on its other side: bracketed
        i += step
    return None


def main(argv: list[str] | None = None) -> int:
    """Walk the ladder, write the calibration JSON, and print the chosen level."""
    ap = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n", maxsplit=1)[0],
        epilog="Other options are passed to the sweep script.",
        allow_abbrev=False,  # an abbreviation could capture a forwarded option
    )
    ap.add_argument("--backend", choices=["bedrock", "openai"], default="bedrock")
    ap.add_argument("--endpoint", default=None, help="openai backend: served base URL")
    ap.add_argument("--calib-root", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--spec-key", required=True)
    ap.add_argument("--ladder", default="1,2,3,4,6,8,10,12,16,20,24,32,48,64,96,192")
    ap.add_argument("--start", type=int, default=12, help="prior: the closest relative's pick")
    ap.add_argument("--target", type=float, default=0.75, help="7-8 passes in 10: 2-3 failures")
    ap.add_argument("--lo", type=float, default=0.65)
    ap.add_argument("--hi", type=float, default=0.85)
    ap.add_argument("--seeds", default="200-209", help="theories per level (10 by default)")
    ap.add_argument("--extra-fields", default=None, help="bedrock backend: request fields, JSON")
    ap.add_argument(
        "--fan-out",
        action="store_true",
        help="run the prior and its two neighbours in parallel in the first round",
    )
    a, a.sweep_args = ap.parse_known_args(argv)
    if a.backend == "openai" and not a.endpoint:
        raise SystemExit("--backend openai needs --endpoint")
    ladder = [int(x) for x in a.ladder.split(",")]
    if a.start not in ladder:
        raise SystemExit(f"--start {a.start} is not on the ladder {ladder}")
    seen: dict[int, tuple[int, int, int, int]] = {}
    if a.fan_out:
        # First round: the prior and its two neighbours at once (a served model with
        # several replicas has the capacity; this usually ends the search in one round).
        i = ladder.index(a.start)
        first = [ladder[j] for j in (i - 1, i, i + 1) if 0 <= j < len(ladder)]
        with ThreadPoolExecutor(len(first)) as pool:
            seen.update(zip(first, pool.map(lambda lv: run_level(a, lv), first)))
    m: int | None = a.start
    while m is not None:
        if m not in seen:
            seen[m] = run_level(a, m)
        m = next_level(ladder, {k: v[0] / v[1] for k, v in seen.items()}, m, a.lo, a.hi)
    res = pick(seen, a.target, min_cells=min(v[1] for v in seen.values()))
    result = {
        "spec_key": a.spec_key, "model": a.model, "chosen_m": res["chosen_m"],
        "target": a.target, "fitted_m": res["fitted_m"], "status": res["status"],
        "levels": res["levels"], "start": a.start, "seeds": a.seeds,
        "extra_fields": json.loads(a.extra_fields) if a.extra_fields else None,
    }
    Path(a.out_dir, f"{a.spec_key}_calibration.json").write_text(
        json.dumps(result, indent=1), encoding="utf-8"
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
