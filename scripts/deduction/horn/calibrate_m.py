"""Find the chain length m at which the lem arm fails 2-3 theories in 10.

The length is found per model. Searches a ladder of lem-only calibration rungs
(`<calib_root>/calib_m<m>`): starts at `start` (a prior from the closest
calibrated relative) and runs `seeds` (default 10 theories, 200-209). Moves to
the next longer chain while pass rate exceeds `hi`, or shorter while below `lo`.
Stops when the rate is inside [lo, hi] (7 or 8 passes out of 10 by default),
when the target is bracketed by two adjacent levels, or at the end of the
ladder. Picks the level nearest the target crossing of a logistic fit over the
levels run (`calibration_pick`). Keeps every level run in
`<out_dir>/<spec_key>_m<m>.jsonl`, never runs a level twice, and re-sends
exception rows by rerunning up to three times. The backend `bedrock` starts
`smolbench.deduction.horn.bedrock_sweep`; `openai` (a served vLLM endpoint, with
the API key in `HORN_API_KEY`) starts `smolbench.deduction.horn.sweep`, both
with `python -m`. `CalibrationRun` lists the keys, including the
sweep's; the sweep's schema checks those before any level runs. Each level's
sweep reads `<out_dir>/<spec_key>_m<m>.yaml`, written here. Writes
`<out_dir>/<spec_key>_calibration.json`.

Example:
    python scripts/deduction/horn/calibrate_m.py <config.yaml> <run-name>

    defaults: {calib_root: <root>, out_dir: <dir>}
    runs:
      glm-4.7-flash: {model: zai.glm-4.7-flash, spec_key: glm-4.7-flash,
                      start: 12}
      qwen3.5-122b-a10b: {backend: openai, endpoint: "http://127.0.0.1:8100/v1",
                          model: qwen3.5-122b-a10b,
                          spec_key: qwen3.5-122b-a10b, start: 64}
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal, Optional, Union

from pydantic import ValidationError, model_validator
from ruamel.yaml import YAML

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# The imports below need this folder on sys.path, and calibration_pick first.
# pylint: disable=wrong-import-position
# Same directory; it puts the repository root on sys.path.
from calibration_pick import pick, read_rows, tally
from smolbench.common.paths import repo_root
from smolbench.deduction.horn import bedrock_sweep, sweep
from smolbench.experiments.run_config import RunModel, run_from_argv

# pylint: enable=wrong-import-position

#: The keys of either sweep. Those that a calibration run has too are passed on
#: as they are; a null one is left to the sweep's default. `sweep_run` sets the
#: other three.
SWEEP_KEYS = {
    *bedrock_sweep.BedrockRun.model_fields,
    *sweep.EndpointRun.model_fields,
} - {"arms", "rung_dir", "out"}


class CalibrationRun(RunModel):
    """The keys of a calibration."""

    backend: Literal["bedrock", "openai"] = "bedrock"
    #: openai backend: served base URL.
    endpoint: Optional[str] = None
    calib_root: str
    out_dir: str
    model: str
    spec_key: str
    ladder: list[int] = [
        1,
        2,
        3,
        4,
        6,
        8,
        10,
        12,
        16,
        20,
        24,
        32,
        48,
        64,
        96,
        192,
    ]
    #: The prior: the closest relative's pick.
    start: int = 12
    #: 7-8 passes in 10, that is 2-3 failures.
    target: float = 0.75
    lo: float = 0.65
    hi: float = 0.85
    #: Theories per level (10 by default); null means every seed in the rung.
    seeds: Union[str, list[int], None] = "200-209"
    #: bedrock backend: request fields.
    extra_fields: Optional[dict[str, Any]] = None
    #: Run the prior and its two neighbours in parallel in the first round.
    fan_out: bool = False

    # Sweep keys whose calibration default differs from the sweep's own.
    replicates: int = 1
    max_tokens: int = 131072
    concurrency: int = 10
    timeout: int = 3600
    # Sweep keys left to the sweep's default; the sweep's schema checks them.
    temperature: Optional[float] = None
    context_length: Optional[int] = None
    max_retries: Optional[int] = None
    order: Optional[str] = None
    skip_from: Optional[list[str]] = None
    scoring: Optional[str] = None
    #: bedrock backend.
    region: Optional[str] = None
    #: openai backend.
    thinking: Optional[str] = None
    stream: Optional[bool] = None

    @model_validator(mode="after")
    def _check(self) -> CalibrationRun:
        """Refuse a start off the ladder and anything the sweep would refuse.

        This happens before a level runs.
        """
        if self.start not in self.ladder:
            raise ValueError(
                f"start {self.start} is not on the ladder {self.ladder}"
            )
        try:
            sweep_run(self, self.start)
        except ValidationError as err:
            problems = "; ".join(
                f"{".".join(map(str, e["loc"]))}: {e["msg"]}"
                for e in err.errors()
            )
            raise ValueError(
                f"the {self.backend} sweep rejected its keys: {problems}"
            ) from None
        return self


def sweep_run(a: CalibrationRun, m: int) -> tuple[str, sweep.SweepRun]:
    """Return the sweep module of `a.backend` and its run at level `m`.

    The run is of the lem arm.
    """
    if a.backend == "bedrock":
        module, schema = bedrock_sweep.__name__, bedrock_sweep.BedrockRun
    else:
        module, schema = sweep.__name__, sweep.EndpointRun
    return module, schema(
        arms=["lem"],
        rung_dir=str(Path(a.calib_root) / f"calib_m{m}"),
        out=str(Path(a.out_dir) / f"{a.spec_key}_m{m}.jsonl"),
        **a.model_dump(include=SWEEP_KEYS, exclude_none=True),
    )


def run_level(a: CalibrationRun, m: int) -> tuple[int, int, int, int]:
    """Run (or resume) the lem arm at level `m`, print, and return its `tally`.

    Writes the sweep's run file next to the rows and retries up to 3 times if
    exception rows remain.

    Raises:
        OSError: If a prompt or a skip file that the sweep needs is missing
            or cannot be read.
    """
    module, run = sweep_run(a, m)
    out = Path(run.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    config = out.with_suffix(".yaml")
    with config.open("w", encoding="utf-8") as fh:
        YAML().dump({"runs": {f"m{m}": run.model_dump(exclude_unset=True)}}, fh)
    # The sweep imports this checkout from any working directory.
    path = [str(repo_root()), os.getenv("PYTHONPATH")]
    env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, path))}
    counts = (0, 0, 0, 0)
    for _ in range(3):  # rerun picks up exception rows
        # The sweep refuses a missing prompt or skip file, but its exit status
        # is not read: the level would be judged on the rows of an earlier run.
        # So both are checked here.
        sweep.cells_in(Path(run.rung_dir), run.arms, run.seeds, run.replicates)
        for skip_file in run.skip_from:
            Path(skip_file).stat()
        subprocess.run(
            [sys.executable, "-m", module, str(config), f"m{m}"],
            check=False,
            env=env,
        )
        if out.exists():
            counts = tally(
                [r for r in read_rows(out) if r.get("model") == a.model]
            )
        if counts[1] and not counts[3]:
            break
    passed, n, length, exceptions = counts
    if not n:
        raise SystemExit(f"{a.spec_key} m={m}: no scored rows")
    print(
        f"[calibrate] {a.spec_key} m={m}: lem {100*passed/n:.1f}% "
        f"(n={n}, length {length}, exc {exceptions})",
        flush=True,
    )
    return counts


def next_level(
    ladder: list[int], seen: dict[int, float], m: int, lo: float, hi: float
) -> int | None:
    """Return the next level to run after `m`, or None when the search is done.

    Stops when `seen[m]` is inside `[lo, hi]`, when the nearest previously run
    level in the search direction is inside the band or on its other side
    (target bracketed), or at the end of `ladder`. Skips levels already run on
    the same side of the band (for example by `fan_out`).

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
    """Walk the ladder, write the calibration JSON, print the chosen level."""
    a = run_from_argv(CalibrationRun, argv)
    ladder = a.ladder
    seen: dict[int, tuple[int, int, int, int]] = {}
    if a.fan_out:
        # First round: the prior and its two neighbours at once (a served model
        # with several replicas has the capacity; this usually ends the search
        # in one round).
        i = ladder.index(a.start)
        first = [ladder[j] for j in (i - 1, i, i + 1) if 0 <= j < len(ladder)]
        with ThreadPoolExecutor(len(first)) as pool:
            seen.update(
                zip(first, pool.map(lambda lv: run_level(a, lv), first))
            )
    m: int | None = a.start
    while m is not None:
        if m not in seen:
            seen[m] = run_level(a, m)
        m = next_level(
            ladder, {k: v[0] / v[1] for k, v in seen.items()}, m, a.lo, a.hi
        )
    res = pick(seen, a.target, min_cells=min(v[1] for v in seen.values()))
    result = {
        "spec_key": a.spec_key,
        "model": a.model,
        "chosen_m": res["chosen_m"],
        "target": a.target,
        "fitted_m": res["fitted_m"],
        "status": res["status"],
        "levels": res["levels"],
        "start": a.start,
        "seeds": a.seeds,
        "extra_fields": a.extra_fields,
    }
    Path(a.out_dir, f"{a.spec_key}_calibration.json").write_text(
        json.dumps(result, indent=1), encoding="utf-8"
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
