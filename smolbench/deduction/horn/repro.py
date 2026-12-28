"""Reproduce the Horn benchmark results of the ICLR 2027 submission.

`iclr.json` (next to this file) records the protocol: seeds, replicates,
sampling, the chain length `m` and serving settings of every model, a SHA-256
digest of every rendered theory, and the published pass rates. `render`
regenerates a model's rung from its seeds and checks it against the digests, so
a verified rung is byte-identical to the served prompts. `command` prints the
vLLM serve command (for self-hosted models), then the sweep's run file with the
protocol's settings and the sweep command. `report` summarizes result rows next
to the published numbers.

    python -m smolbench.deduction.horn.repro <config.yaml> <run-name>

A run's `command` is `models`, `render`, `verify`, `command`, `check-data` or
`report`; `ReproRun` lists the keys of each, and `configs/repro.yaml` holds an
example of each.
"""

from __future__ import annotations

import hashlib
import json
import random
import shlex
import sys
from pathlib import Path
from typing import Annotated, Literal, Optional, Union

from pydantic import Field, model_validator
from ruamel.yaml import YAML

from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.experiments.run_config import (
    RunModel,
    Seeds,
    parse_seeds,
    run_from_argv,
)

from .cli import build_theory, write_seed
from .render import ARMS, Tokenizer
from .stats import (
    DELTAS,
    arm_order,
    contrast,
    format_p,
    load_rows,
    parse_rows,
    pass_rate,
    row_lines,
)

PROTOCOL_PATH = Path(__file__).with_name("iclr.json")
#: Files of one theory that the digest covers, relative to ``<rung>/s<seed>/``.
ARM_FILES = ("prompt.md", "system.md", "meta.json")
#: The modules that ``python -m`` starts a sweep with.
SWEEP = "smolbench.deduction.horn.sweep"
BEDROCK_SWEEP = "smolbench.deduction.horn.bedrock_sweep"


def load_protocol() -> dict:
    """Return the recorded protocol from `iclr.json`."""
    return json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))


def seed_digest(seed_dir: Path, arms: tuple[str, ...] = ARMS) -> str:
    """Return the SHA-256 over `theory.json` and each arm's files.

    The files of an arm are its prompt, system prompt, and metadata.
    """
    h = hashlib.sha256()
    names = ["theory.json"] + [f"{arm}/{f}" for arm in arms for f in ARM_FILES]
    for name in names:
        h.update(name.encode() + b"\0")
        h.update((seed_dir / name).read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def verify_rung(
    rung: Path, m: int, seeds: list[int] | None = None
) -> list[str]:
    """Return problems found when comparing `rung` with recorded digests.

    The list is empty if identical.
    """
    recorded = load_protocol()["rung_digests"].get(str(m))
    if recorded is None:
        return [
            f"no recorded digests for m={m}; recorded levels: "
            f"{sorted(load_protocol()["rung_digests"], key=int)}"
        ]
    problems = []
    for s in seeds or [int(x) for x in recorded]:
        sd = rung / f"s{s:04d}"
        if str(s) not in recorded:
            problems.append(f"s{s:04d}: seed not in the protocol")
        elif not (sd / "theory.json").exists():
            problems.append(f"s{s:04d}: missing")
        else:
            try:
                if seed_digest(sd) != recorded[str(s)]:
                    problems.append(
                        f"s{s:04d}: digest differs from the served rung"
                    )
            except FileNotFoundError as err:
                problems.append(f"s{s:04d}: {err.filename} missing")
    return problems


def check_data(data: Path) -> list[str]:
    """Return problems found when checking `data` against its `MANIFEST.json`.

    `data` is a results folder. Checks each listed file's SHA-256 and each
    prompt directory's `seed_digest`.
    """
    manifest_path = data / "MANIFEST.json"
    if not manifest_path.exists():
        return [f"{manifest_path} not found"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    for rel, info in manifest["files"].items():
        path = data / rel
        if not path.exists():
            problems.append(f"{rel}: missing")
            continue
        with path.open("rb") as fh:
            if hashlib.file_digest(fh, "sha256").hexdigest() != info["sha256"]:
                problems.append(f"{rel}: checksum differs from the MANIFEST")
    for rung, info in manifest.get("prompts", {}).items():
        for seed, digest in info["digests"].items():
            rel = f"horn/prompts/{rung}/s{int(seed):04d}"
            try:
                if seed_digest(data / rel, tuple(info["arms"])) != digest:
                    problems.append(f"{rel}: digest differs from the MANIFEST")
            except FileNotFoundError as err:
                problems.append(f"{rel}: {Path(err.filename).name} missing")
    return problems


def render_rung(
    out: Path,
    m: int,
    seeds: list[int],
    arms: tuple[str, ...] = ARMS,
    keep_existing: bool = False,
) -> None:
    """Render and certify `arms` of every seed at chain length `m`.

    With `keep_existing`, an arm whose `ARM_FILES` are all present is not
    rendered again.
    """
    proto = load_protocol()
    tok = None
    for seed in seeds:
        sd = out / f"s{seed:04d}"
        todo = [
            a
            for a in arms
            if not (
                keep_existing and all((sd / a / f).exists() for f in ARM_FILES)
            )
        ]
        if todo:
            tok = tok or Tokenizer()
            write_seed(
                out,
                build_theory(seed, m, proto["height"], proto["alt_per_lemma"]),
                todo,
                tok,
            )


def model_entry(key: str) -> dict:
    """Return one model's record, or raise SystemExit listing the known keys."""
    models = load_protocol()["models"]
    if key not in models:
        raise SystemExit(f"unknown model {key!r}; known: {", ".join(models)}")
    return models[key]


def serve_command(key: str) -> list[str]:
    """Build the `vllm serve` command for a self-hosted model.

    Reads serving arguments from `smolbench.serving.vllm.EC2_DEPLOY_SPECS` and
    removes single-sequence settings (`--max-num-seqs 1`, `--enforce-eager`)
    because Horn runs batch requests.
    """
    spec = EC2_DEPLOY_SPECS[key]
    args = list(spec.get("vllm_args", []))
    for flag, n in (("--max-num-seqs", 2), ("--enforce-eager", 1)):
        if flag in args:
            i = args.index(flag)
            del args[i : i + n]
    proto = load_protocol()
    return [
        "vllm", "serve", spec["hf_model_id"],
        "--served-model-name", key,
        "--tensor-parallel-size", str(spec.get("tp", 1)),
        "--max-model-len", str(proto["sampling"]["context_length"]),
        "--max-num-seqs", "256",
        *args,
    ]  # fmt: skip


def sweep_run(
    key: str, rung: Path, out: Path, endpoint: str | None = None
) -> tuple[str, dict]:
    """Return the sweep module for `key` and the keys of its run on `rung`.

    The run has the protocol's settings.
    """
    proto = load_protocol()
    entry = model_entry(key)
    common = {
        "spec_key": key,
        "rung_dir": str(rung),
        "seeds": proto["seeds"],
        "replicates": proto["replicates"],
        **proto["sampling"],
        "scoring": proto["scoring"],
        "out": str(out),
    }
    if entry["backend"] == "bedrock":
        run = {
            "model": entry["bedrock_model_id"],
            "region": entry["bedrock_region"],
            **common,
        }
        if entry.get("bedrock_extra_fields"):
            run["extra_fields"] = entry["bedrock_extra_fields"]
        return BEDROCK_SWEEP, run
    return SWEEP, {
        "endpoint": endpoint or "http://127.0.0.1:8000/v1",
        "model": key,
        **common,
    }


def report(paths: list[Path], rng_seed: int = 0) -> str:
    """Return pass rates and deltas per model and rung.

    They stand next to the published values.
    """
    cells, dropped = load_rows(paths)
    models = load_protocol()["models"]
    rng = random.Random(rng_seed)
    scorings = _scorings(paths)
    lines = []
    for (model, rung), arms in sorted(cells.items()):
        published = models.get(model, {}).get("results", {})
        ref = published.get(scorings[0]) if len(scorings) == 1 else None
        seeds = sorted({s for arm in arms.values() for s in arm})
        n = sum(len(v) for arm in arms.values() for v in arm.values())
        lines.append(
            f"== {model} {rung}: {n} cells, {len(seeds)} seeds, "
            f"scoring {"/".join(scorings)}"
        )
        head = f"   {"":10s} {"pass %":>8s}"
        lines.append(head + (f" {"published":>10s}" if ref else ""))
        for arm in sorted(arms, key=arm_order):
            row = f"   {arm:10s} {pass_rate(arms[arm]):8.1f}"
            if ref and arm in ref:
                row += f" {ref[arm]:10.1f}"
            lines.append(row)
        for x, y in DELTAS:
            if x in arms and y in arms:
                mean, lo, hi, p, k = contrast(arms[x], arms[y], rng)
                name = f"{x}-{y}"
                row = (
                    f"   {name:10s} {mean:+8.1f}  [{lo:+.1f}, {hi:+.1f}]  "
                    f"{format_p(p, k)}  ({k} seeds)"
                )
                if ref and name in ref:
                    row += f"  published {ref[name]:+.1f}"
                lines.append(row)
    if dropped:
        lines.append(f"dropped rows: {dropped}")
    return "\n".join(lines)


def _scorings(paths: list[Path]) -> list[str]:
    """Return scoring modes found in `paths`.

    Rows without the field default to `iclr`.
    """
    found: set[str] = set()
    for path in paths:
        lines = row_lines(Path(path).read_text(encoding="utf-8"))
        found.update(r.get("scoring") or "iclr" for r in parse_rows(lines))
    return sorted(found) or ["iclr"]


class ModelsRun(RunModel):
    """List the models of the ICLR run."""

    command: Literal["models"]


class RenderRun(RunModel):
    """Render a rung and verify it.

    The rung is `model`'s rung (its m) or that of the chain length `m`.
    """

    command: Literal["render"]
    model: Optional[str] = None
    m: Optional[int] = None
    #: Null means the protocol's seeds (100-199).
    seeds: Optional[Seeds] = None
    out: str

    @model_validator(mode="after")
    def _one_level(self) -> RenderRun:
        if (self.model is None) == (self.m is None):
            raise ValueError("give exactly one of model and m")
        return self


class VerifyRun(RunModel):
    """Compare a rendered rung with the recorded digests."""

    command: Literal["verify"]
    rung: str
    m: int
    seeds: Optional[Seeds] = None


class CommandRun(RunModel):
    """Print the serve command, sweep run file and sweep command for a model."""

    command: Literal["command"]
    model: str
    rung: str
    #: Rows file the sweep writes.
    out: str
    #: vLLM base URL; null means http://127.0.0.1:8000/v1. Its API key goes
    # in HORN_API_KEY.
    endpoint: Optional[str] = None


class CheckDataRun(RunModel):
    """Check a results folder against its MANIFEST."""

    command: Literal["check-data"]
    data: str


class ReportRun(RunModel):
    """Summarize rows files next to the published values."""

    command: Literal["report"]
    rows: list[str] = Field(min_length=1)


#: The schema of one run; ``command`` selects the model.
ReproRun = Annotated[
    Union[ModelsRun, RenderRun, VerifyRun, CommandRun, CheckDataRun, ReportRun],
    Field(discriminator="command"),
]


def cmd_models(_: ModelsRun) -> int:
    """List the models, their chain lengths, and backends."""
    proto = load_protocol()
    print(
        f"{"model":28s} {"m":>3s}  {"backend":8s} "
        f"{"lem":>6s} {"pad":>6s} {"both":>6s}  notes"
    )
    for key, e in proto["models"].items():
        r = e["results"]["iclr"]
        print(
            f"{key:28s} {e["m"]:3d}  {e["backend"]:8s} "
            f"{r["lem"]:6.1f} {r["pad"]:6.1f} {r["both"]:6.1f}  "
            f"{e.get("notes", "")}"
        )
    return 0


def cmd_render(a: RenderRun) -> int:
    """Render a rung and check it against the recorded digests."""
    proto = load_protocol()
    m = a.m if a.m is not None else model_entry(a.model)["m"]
    seeds = a.seeds or parse_seeds(proto["seeds"])
    out = Path(a.out)
    render_rung(out, m, seeds)
    print(f"rendered m={m}, {len(seeds)} seeds x {len(ARMS)} arms to {out}")
    if str(m) not in proto["rung_digests"]:
        print(
            f"m={m} is not a level of the ICLR run; nothing to verify against"
        )
        return 0
    return _print_verify(out, m, seeds)


def cmd_verify(a: VerifyRun) -> int:
    """Compare a rendered rung with the recorded digests."""
    return _print_verify(Path(a.rung), a.m, a.seeds)


def _print_verify(rung: Path, m: int, seeds: list[int] | None) -> int:
    problems = verify_rung(rung, m, seeds)
    for p in problems[:20]:
        print(f"  {p}")
    if problems:
        print(f"FAIL: {len(problems)} seeds differ from the ICLR rung m={m}")
        return 1
    print(f"OK: identical to the ICLR rung m={m}")
    return 0


def cmd_command(a: CommandRun) -> int:
    """Print the serve command, the sweep's run file, and the sweep command.

    The serve command is for self-hosted models.
    """
    entry = model_entry(a.model)
    if entry["backend"] == "vllm":
        print(
            "# 1. Serve the model (image "
            + load_protocol()["vllm_image"]
            + "):"
        )
        print(shlex.join(serve_command(a.model)))
        print("# 2. Run the sweep:")
    else:
        print("# Run the sweep on AWS Bedrock (uses your AWS credentials):")
    module, run = sweep_run(a.model, Path(a.rung), Path(a.out), a.endpoint)
    print(f"cat > {a.model}.yaml <<'EOF'")
    YAML().dump({"runs": {a.model: run}}, sys.stdout)
    print(f"EOF\npython -m {module} {a.model}.yaml {a.model}")
    return 0


def cmd_check_data(a: CheckDataRun) -> int:
    """Check a results folder against its MANIFEST checksums."""
    problems = check_data(Path(a.data))
    for p in problems:
        print(f"  {p}")
    print(
        f"FAIL: {len(problems)} problems"
        if problems
        else f"OK: {a.data} matches its MANIFEST"
    )
    return 1 if problems else 0


def cmd_report(a: ReportRun) -> int:
    """Summarize result rows next to the published values."""
    print(report([Path(p) for p in a.rows]))
    return 0


COMMANDS = {
    "models": cmd_models,
    "render": cmd_render,
    "verify": cmd_verify,
    "command": cmd_command,
    "check-data": cmd_check_data,
    "report": cmd_report,
}


def main(argv: list[str] | None = None) -> int:
    """Run the command a run file describes."""
    a = run_from_argv(ReproRun, argv)
    return COMMANDS[a.command](a)


if __name__ == "__main__":
    sys.exit(main())
