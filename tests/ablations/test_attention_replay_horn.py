"""Offline replay of deduction (Horn) transcripts through attention capture."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import dataclasses
import json
from pathlib import Path

import numpy as np
import pytest

from smolbench.deduction.horn.render import SYSTEM
from smolbench.experiments import attention
from smolbench.hosting import payloads
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests.fakes import (
    CONFIG,
    DSV31,
    GEMMA,
    HORN_PROMPTS,
    HORN_SYSTEM,
    NEMO,
    S3_PREFIX,
    S3_URI,
    STAMP_A,
    TWO_LAYERS,
    CaptureBox,
    CharTokenizer,
    FakeAws,
    attention_replay,
    audit_existing,
    build_jobs,
    cached_checkpoint,
    capture_npz,
    chat_template,
    horn_plan,
    horn_replay,
    horn_row,
    raiser,
    set_meta,
    store_capture,
    synthetic_capture,
    write_rows,
    write_rung,
)

ar = attention_replay()
UNUSED = Path("unused")
A, B, C = (
    "horn.m20.lem.s100.rep0",
    "horn.m20.lem.s101.rep0",
    "horn.m20.pad.s100.rep0",
)
FOLDER = f"{S3_PREFIX}/deduction/horn/{GEMMA}/m20/"
refuse_s3_client = raiser(AssertionError("an S3 client was built"))


def _basic(tmp_path: Path, rows=None, torn: str = "") -> dict:
    rows = (
        rows
        if rows is not None
        else [horn_row(s, a) for s in (100, 101) for a in ("lem", "pad")]
    )
    return {
        "study": "horn",
        "rungs_dir": write_rung(tmp_path / "rungs"),
        "horn_rows": write_rows(
            tmp_path / "horn" / f"{GEMMA}.jsonl", rows, torn=torn
        ),
    }


@pytest.fixture(name="horn")
def fixture_horn(tmp_path) -> dict:
    return _basic(tmp_path)


@pytest.fixture(name="run")
def fixture_run(tmp_path, horn, monkeypatch):
    return lambda box, **kw: horn_replay(
        tmp_path, horn, box, box.s3, monkeypatch, **kw
    )


def _pull_and_read(s3: FakeAws, mirror: Path) -> tuple[int, dict]:
    written = ar.pull_captures(
        S3_URI, mirror, [GEMMA], study="horn", s3_client_factory=lambda: s3
    )
    return written, ar.read_captures(GEMMA, mirror, study="horn", config=CONFIG)


def test_the_induction_rebuild_is_unchanged_without_a_system_message() -> None:
    r = ar.rebuild_sequence(
        "ab",
        "r",
        "1",
        tokenizer=CharTokenizer(),
        template=chat_template(),
        fmt=ar.REASONING_FORMATS[GEMMA],
    )
    assert "<|turn>system\n<|think|>\n<turn|>" in r.prompt_text
    no_system = ar.ChatTemplate("{{ messages[-1]['content'] }}")
    with pytest.raises(ar.TemplateMismatch, match="system"):
        ar.rebuild_sequence(
            "ab",
            "r",
            "1",
            tokenizer=CharTokenizer(),
            template=no_system,
            fmt=ar.REASONING_FORMATS[GEMMA],
            system="S",
            pad_query_span=(0, 0),
        )


def test_the_plan_filters_overrides_the_context_and_reports_unreadable_rows(
    tmp_path,
) -> None:
    horn = _basic(
        tmp_path,
        [
            horn_row(s, a, r)
            for s in (100, 101)
            for a in ("lem", "pad")
            for r in (0, 1)
        ],
    )
    planned, _ = build_jobs(UNUSED, **horn, arms=["pad"], seeds=[101], reps=[1])
    assert [(p.run.arm, p.seed, p.rep) for p in planned] == [("pad", 101, 1)]
    plan = horn_plan(horn, arms=["lem"], reps=[0])
    assert plan.jobs == 2 and list(plan.per_arm) == ["lem"]
    assert horn_plan(horn, seeds=[]).jobs == 0
    planned, _ = build_jobs(UNUSED, **horn, reps=[0])
    lem = max(p.job.n_tokens for p in planned if p.run.arm == "lem")
    assert lem < min(p.job.n_tokens for p in planned if p.run.arm == "pad")
    plan = horn_plan(horn, reps=[0], capture_max_model_len=lem)
    assert plan.capture_max_model_len == lem and plan.over_context == 2
    assert (
        plan.per_arm["lem"]["over_context"] == 0
        and plan.per_arm["pad"]["over_context"] == 2
    )
    for bad_length in (131072 + 1, 0):
        with pytest.raises(ValueError, match="capture_max_model_len"):
            horn_plan(horn, capture_max_model_len=bad_length)
    rows = [horn_row(100, "lem"), horn_row(100, "lem", 1, verdict="exception")]
    write_rows(
        horn["horn_rows"], rows, torn='{"model": "google.gemma-4-31b", "spec'
    )
    planned, errors = build_jobs(UNUSED, **horn)
    assert (
        len(planned) == 1 and len(errors) == 1 and "torn" in errors[0]
    ), errors
    assert horn_plan(horn).per_arm["lem"]["exception_rows"] == 1
    plan = horn_plan(horn | {"horn_rows": tmp_path / "horn" / "absent.jsonl"})
    assert plan.jobs == 0 and plan.errors and "absent.jsonl" in plan.errors[0]


@pytest.mark.parametrize(
    "damage, why",
    [
        ('{"spec_key": "gemma-4-31b", "ru', "Unterminated string"),
        ('{"rung": "m20"}', "the row has no 'arm'"),
    ],
)
def test_a_damaged_line_before_the_last_stops_the_plan(
    horn, damage, why
) -> None:
    first, *rest = horn["horn_rows"].read_text().splitlines(keepends=True)
    horn["horn_rows"].write_text(first + damage + "\n" + "".join(rest))
    with pytest.raises(ValueError, match=f"{GEMMA}.jsonl: line 2: {why}"):
        horn_plan(horn)


def test_horn_rows_is_one_file_of_one_model(tmp_path: Path, horn) -> None:
    with pytest.raises(
        ValueError,
        match="horn_rows names the rows file of one model, but 2 models",
    ):
        ar.plan_replay(models=[GEMMA, NEMO], s3_uri=S3_URI, **horn)
    with pytest.raises(
        ValueError, match="horn_rows must name one rows file, not the folder"
    ):
        horn_plan(horn | {"horn_rows": tmp_path / "horn"})
    with pytest.raises(TypeError):
        horn_plan(horn | {"horn_rows": {GEMMA: horn["horn_rows"]}})


def test_every_planned_job_carries_its_cells_system_turn_and_its_own_key(
    horn,
) -> None:
    tok = CharTokenizer()
    planned, errors = build_jobs(UNUSED, **horn, tok=tok)
    assert not errors and len(planned) == 4
    for item in planned:
        job, pieces = item.job, tok.decode_tokens(item.job.prompt_token_ids)
        prompt, query = (
            "".join(pieces),
            HORN_PROMPTS[item.run.arm] + f"Seed {item.seed}.",
        )
        assert prompt.index(HORN_SYSTEM) < prompt.index(
            query
        ), "the system turn comes first"
        # System text is class 2, like the template; the query has no pad
        # class in this study.
        starts = np.cumsum([0] + [len(piece) for piece in pieces])
        for text, classes in ((HORN_SYSTEM, {2}), (query, {0, 2})):
            lo = prompt.index(text)
            assert {
                c
                for s, c in zip(starts, job.classes)
                if lo <= s < lo + len(text)
            } == classes
        assert (
            job.classes.index(3) == job.query_start == len(pieces)
            and 1 not in job.classes
        )
        completion = "".join(tok.decode_tokens(job.completion_token_ids))
        assert completion == (
            "<|channel>thought\nI see a(x).<channel|>"
            "derive b(x) from a(x)<turn|>"
        )
        assert (
            job.job_id == f"horn.m20.{item.run.arm}.s{item.seed}.rep0"
            and job.mode == "summary"
        )
        assert job.key == f"{FOLDER}{item.run.arm}/s{item.seed}.rep0.npz"
    stem = f"{FOLDER}lem/s100.rep0.r3"
    assert attention.rank_keys(planned[0].job.key, 3) == (
        f"{stem}.npz",
        f"{stem}.json",
    )
    assert not ar._STUDY_FILES["induction"].capture_file.match(
        "s100.rep0.r3.npz"
    )
    text = " ".join(ar.APPROXIMATIONS).lower()
    assert "system.md" in text and "deduction" in text


@pytest.mark.parametrize("model", [DSV31, NEMO, GEMMA])
def test_the_real_templates_render_the_system_turn(model, monkeypatch) -> None:
    tok, template = cached_checkpoint(model, monkeypatch)
    if template is None:
        pytest.skip(f"{model} chat template not cached")
    # Some byte-level tokenizers split U+2227 into tokens whose offsets
    # overlap: no obstacle here.
    query = HORN_PROMPTS["pad"] + "Rule: c(x) from a(x) \u2227 b(x).\n"
    fmt = ar.REASONING_FORMATS[model]
    r = ar.rebuild_sequence(
        query,
        "Step by step.",
        "derive b(x) from a(x)",
        tokenizer=tok,
        template=template,
        fmt=fmt,
        system=SYSTEM,
        pad_query_span=(0, 0),
    )
    ar.check_reasoning_format(model, tok, r.prompt_text)
    assert r.prompt_text.index(SYSTEM) < r.prompt_text.index(query.strip())
    assert 1 not in r.classes and r.classes.index(3) == len(r.prompt_ids)
    assert r.completion_ids[-1] == tok.token_to_id(fmt.end_of_turn)


def test_one_job_per_cell_with_the_earliest_generation(tmp_path) -> None:
    horn = _basic(
        tmp_path,
        [
            # Cell (lem, 100, 0): a later row first in the file, then the
            # earliest, then an exception row earlier than both (it holds no
            # generation and never counts).
            horn_row(
                100, "lem", ts="2026-11-16T09:00:00Z", completion_tokens=999
            ),
            horn_row(
                100, "lem", ts="2026-11-16T08:00:00Z", completion_tokens=111
            ),
            horn_row(100, "lem", verdict="exception"),
            horn_row(
                100, "pad", verdict="exception"
            ),  # nothing else for this cell: counted, not planned
            horn_row(101, "lem"),
            horn_row(101, "lem", 1),
            horn_row(101, "pad", 2),
        ],
    )
    planned, errors = build_jobs(UNUSED, **horn)
    cells = {(p.run.arm, p.seed, p.rep): p for p in planned}
    assert errors == [] and sorted(cells) == [
        ("lem", 100, 0),
        ("lem", 101, 0),
        ("lem", 101, 1),
        ("pad", 101, 2),
    ]
    assert cells[("lem", 100, 0)].bedrock_token_counts == {
        "prompt_tokens": 50,
        "completion_tokens": 111,
    }
    per_arm = horn_plan(horn).per_arm
    assert [
        (per_arm[a]["marks"], per_arm[a]["exception_rows"])
        for a in ("lem", "pad")
    ] == [(3, 1), (1, 1)]


def test_the_plan_estimates_both_modes_and_selects_job_ids(horn) -> None:
    jobs = [p.job for p in build_jobs(UNUSED, **horn)[0]]
    summary, mass = horn_plan(horn), horn_plan(horn, mode="mass")
    assert (summary.mode, mass.mode, summary.selected) == (
        "summary",
        "mass",
        None,
    )
    tp = summary.tp_estimate
    assert summary.est_capture_bytes == sum(
        2 * 4 * 26 * 8 + tp * j.n_tokens for j in jobs
    )
    assert mass.est_capture_bytes == sum(
        2 * (j.n_tokens - j.query_start) * 4 * 7 * 2 + tp * j.n_tokens
        for j in jobs
    )
    assert (
        sum(stats["est_capture_bytes"] for stats in summary.per_arm.values())
        == summary.est_capture_bytes
    )
    lem = summary.per_arm["lem"]
    assert lem["prompt_tokens"] == sum(
        j.query_start for j in jobs if ".lem." in j.job_id
    )
    assert (lem["bedrock_prompt_tokens"], lem["bedrock_completion_tokens"]) == (
        100,
        22,
    )
    plan = horn_plan(horn, job_ids=[C, B])
    assert [item["job_id"] for item in plan.selected] == [
        B,
        C,
    ] and plan.jobs == 2
    assert all(
        set(item) == {"job_id", "n_tokens", "over_context"}
        for item in plan.selected
    )
    assert sum(stats["marks"] for stats in plan.per_arm.values()) == 2
    assert [j.job_id for j in jobs if j.job_id in plan.summary()] == [B, C]


def test_serve_settings_resolve_the_effective_values() -> None:
    spec = EC2_DEPLOY_SPECS[GEMMA]
    share = float(
        spec["vllm_args"][
            spec["vllm_args"].index("--gpu-memory-utilization") + 1
        ]
    )
    defaults = {
        "execute_model_timeout_s": 3600,
        "gate_tol": 0.03,
        "fill": False,
        "gpu_memory_utilization": share,
    }
    assert ar.serve_settings(
        spec=spec, capture_max_model_len=4096
    ) == defaults | {"max_model_len": 4096}
    chosen = {
        "execute_model_timeout_s": 7200,
        "gate_tol": 0.05,
        "fill": True,
        "gpu_memory_utilization": 0.95,
    }
    assert ar.serve_settings(
        spec=spec, capture_max_model_len=8192, **chosen
    ) == chosen | {"max_model_len": 8192}
    # The driver records the default the plugin applies, so the two must agree.
    assert (
        'os.environ.get("SMOLBENCH_ATTN_GATE_TOL", "3e-2")'
        in payloads.attention_capture_plugin_py()
    )
    assert ar.PLUGIN_DEFAULT_GATE_TOL == 3e-2 and ar.MAX_GATE_TOL == 0.05


@pytest.mark.parametrize(
    "bad, word",
    [
        (dict(prompt_sha256="0" * 16), "prompt_sha256"),
        (dict(provider_system_prompt=True), "provider_system_prompt"),
        (dict(seed=150), "prompt.md"),  # no rendered rung folder for this seed
        (dict(spec_key=NEMO), "spec_key"),
        (dict(reasoning="a â\u0086\u0092 b"), "mis-decoded"),
    ],
)
def test_a_cell_that_cannot_be_rebuilt_faithfully_is_a_plan_error(
    tmp_path, bad, word
) -> None:
    horn = _basic(tmp_path, [horn_row(100, "lem") | bad, horn_row(101, "lem")])
    planned, errors = build_jobs(UNUSED, **horn)
    assert [(p.seed, p.rep) for p in planned] == [(101, 0)]
    assert len(errors) == 1 and word in errors[0], errors
    plan = horn_plan(horn)
    assert plan.per_arm["lem"]["errors"] == 1 and plan.jobs == 1


@pytest.mark.parametrize("name", ["content", "reasoning"])
def test_a_row_without_its_text_field_stops_the_plan_and_a_stored_null_does_not(
    tmp_path, name
) -> None:
    row = horn_row(100, "lem", **{name: None})
    horn = _basic(tmp_path, [row])
    plan = horn_plan(horn)
    assert plan.jobs == 1 and plan.errors == []
    del row[name]
    write_rows(horn["horn_rows"], [row])
    with pytest.raises(KeyError, match=name):
        horn_plan(horn)


def test_the_replay_captures_summaries_under_the_deduction_layout_and_resumes(
    tmp_path, run
) -> None:
    s3 = FakeAws()
    box = CaptureBox(s3)
    report = run(box)
    assert (
        sorted(report.verified)
        == sorted(box.sent)
        == sorted([A, B, C, C.replace("s100", "s101")])
    )
    assert report.audit_failures == {} == report.failed and {
        j["mode"] for j in box.sent.values()
    } == {"summary"}
    assert all(key.startswith(FOLDER) for key in s3.objects)
    lem, pad = sorted(report.manifests)
    assert lem.startswith(FOLDER + "lem/manifest--") and pad.startswith(
        FOLDER + "pad/manifest--"
    )
    manifest = json.loads(s3.objects[lem])
    assert manifest["mode"] == "summary" and (
        manifest["run"]["rung"],
        manifest["run"]["arm"],
    ) == ("m20", "lem")
    assert [
        (e["job_id"], e["status"], e["seed"], e["rep"])
        for e in manifest["jobs"]
    ] == [(A, "verified", 100, 0), (B, "verified", 101, 0)]
    # The tag names the study, so a concurrent induction run of the model gets
    # its own box.
    tag = f"smolbench-rebuttal-attention-horn-{GEMMA}"
    assert box.provisions == [
        (tag, str(tmp_path / "state" / f".ec2_state--{tag}.json"))
    ]
    assert box.calls[-1] == "shutdown" and box.serve_kwargs == [
        {"max_model_len": None}
    ]
    # Resume: everything is stored, so nothing is sent and no box is
    # provisioned.
    second = CaptureBox(s3)
    again = run(second)
    assert (
        not second.calls
        and len(again.skipped_existing) == 4
        and again.partial == []
    )


def test_the_approval_gate_comes_first_for_the_deduction_replay_too(
    run,
) -> None:
    box = CaptureBox(FakeAws())
    for kw in ({}, {"mode": "mass"}):
        with pytest.raises(ar.ApprovalRequired):
            run(box, approved=False, s3_client_factory=refuse_s3_client, **kw)
    assert not box.calls


def test_the_capture_context_override_reaches_the_serve(horn, run) -> None:
    longest = max(p.job.n_tokens for p in build_jobs(UNUSED, **horn)[0])
    box = CaptureBox(FakeAws())
    report = run(box, capture_max_model_len=longest - 1)
    assert box.serve_kwargs == [{"max_model_len": longest - 1}]
    assert len(report.over_context) >= 1 and len(report.verified) == 4 - len(
        report.over_context
    )


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_works_for_the_deduction_layout(horn) -> None:
    s3 = FakeAws()
    for item in build_jobs(UNUSED, **horn)[0]:
        store_capture(
            s3, item.job, version=3
        )  # stored before the plugin wrote version 4
    report = audit_existing(UNUSED, s3, **horn)
    assert (
        len(report.verified) == 4
        and not report.audit_failures
        and report.not_captured == 0
    )
    assert len(report.manifests) == 2 and all(
        key.startswith(FOLDER) for key in report.manifests
    )
    assert json.loads(s3.objects[report.manifests[0]])["post_hoc_audit"] is True
    again = audit_existing(UNUSED, s3, **horn)
    assert again.verified == [] and len(again.skipped_existing) == 4


def test_mass_mode_is_refused_for_the_deduction_replay_with_its_size(
    horn, run
) -> None:
    box = CaptureBox(FakeAws())
    with pytest.raises(ValueError) as info:
        run(box, mode="mass", s3_client_factory=refuse_s3_client)
    # Planned after the refused replay, which aligned the provider's tp with the
    # box's.
    mass_bytes = horn_plan(horn, mode="mass").est_capture_bytes
    assert f"{mass_bytes} bytes" in str(info.value) and not box.calls
    box = CaptureBox(FakeAws())
    report = run(box, mode="mass", allow_horn_mass=True)
    assert {line["mode"] for line in box.sent.values()} == {"mass"} and len(
        report.verified
    ) == 4


def test_pull_and_read_the_deduction_captures_and_the_two_study_table(
    tmp_path, run
) -> None:
    s3 = FakeAws()
    assert len(run(CaptureBox(s3)).verified) == 4
    s3.objects[f"{S3_PREFIX}/deduction/horn/_probe/x.npz"] = b"x"
    s3.objects[f"{S3_PREFIX}/deduction/horn/{GEMMA}/m20/lem/stray.txt"] = b"x"
    mirror = tmp_path / "mirror"
    written, out = _pull_and_read(s3, mirror)
    assert written == 4 * 2 * 2 + 2  # npz + json per rank, two manifests
    files = sorted(
        p.relative_to(mirror).as_posix()
        for p in mirror.rglob("*")
        if p.is_file()
    )
    assert all(
        f.startswith(f"deduction/horn/{GEMMA}/m20/") and "stray" not in f
        for f in files
    )
    assert sorted(out) == ["lem", "pad"]
    lem = out["lem"]
    assert (
        lem["jobs"] == 2
        and lem["summary_jobs"] == 2
        and lem["pad_tokens_mean"] == 0
    )
    assert np.isnan(lem["ratio_mean"])  # no class-1 token anywhere
    assert (
        np.isfinite(lem["prompt_entropy_mean"])
        and lem["prompt_entropy_jobs"] == 2
    )
    # Mean per response, then over responses, from each job's stored sums.
    per_job = []
    for seed in (100, 101):
        sums = [
            np.load(
                mirror / f"deduction/horn/{GEMMA}/m20/lem/s{seed}.rep0.r{r}.npz"
            )
            for r in range(2)
        ]
        per_job.append(
            sum(float(z["sum_prompt_entropy"].sum()) for z in sums)
            / sum(int(z["n_prompt_entropy"].sum()) for z in sums)
        )
    assert lem["prompt_entropy_mean"] == pytest.approx(
        np.mean(per_job), rel=1e-12
    )
    # An entry verifies the cell of its own folder only: one of another arm or
    # without the prefix is an error.
    manifest = next(
        (mirror / f"deduction/horn/{GEMMA}/m20/pad").glob("manifest--*.json")
    )
    entry = {"job_id": C.replace("s100", "s101"), "status": "verified"}
    for foreign in ("s100.rep0", B):
        manifest.write_text(
            json.dumps({"jobs": [entry, entry | {"job_id": foreign}]})
        )
        with pytest.raises(
            ValueError,
            match=f"{manifest.name}: .*job id '{foreign}' "
            "does not start with 'horn.m20.pad.'",
        ):
            ar.read_captures(GEMMA, mirror, study="horn", config=CONFIG)
    manifest.write_text(json.dumps({"jobs": [entry]}))
    pad = ar.read_captures(GEMMA, mirror, study="horn", config=CONFIG)["pad"]
    assert [label.rsplit("/", 1)[1] for label in pad["job_labels"]] == [
        "s101.rep0"
    ]
    # The induction tree beside it: one mass capture of one arm.
    run_dir = mirror / "induction" / GEMMA / "seed=0" / f"intens--{STAMP_A}"
    run_dir.mkdir(parents=True)
    cap = synthetic_capture(600, layers=TWO_LAYERS)
    for rank in range(2):
        (run_dir / f"q0.r{rank}.npz").write_bytes(
            capture_npz(cap, rank, 2, "mass")
        )
    jobs = [{"job_id": "j", "mark_index": 0, "status": "verified"}]
    (run_dir / "manifest--x.json").write_text(json.dumps({"jobs": jobs}))
    table = ar.read_entropy_table(GEMMA, mirror, config=CONFIG)
    assert sorted(table) == [
        ("horn", "lem"),
        ("horn", "pad"),
        ("induction", "intens"),
    ]
    assert table[("horn", "lem")]["prompt_entropy_mean"] == pytest.approx(
        lem["prompt_entropy_mean"]
    )
    assert table[("induction", "intens")]["jobs"] == 1
    (mirror / f"deduction/horn/{GEMMA}/m64/lem").mkdir(parents=True)
    with pytest.raises(ValueError, match="rung"):
        ar.read_captures(GEMMA, mirror, study="horn", config=CONFIG)


def test_unknown_job_ids_are_an_error_naming_them(horn, run) -> None:
    with pytest.raises(
        ValueError, match=r"horn\.m20\.lem\.s999\.rep0"
    ) as caught:
        horn_plan(
            horn, job_ids=["horn.m20.lem.s100.rep0", "horn.m20.lem.s999.rep0"]
        )
    assert "horn.m20.lem.s100.rep0" not in str(caught.value)
    with pytest.raises(ValueError, match=r"horn\.m20\.lem\.s100\.rep0"):
        horn_plan(horn, job_ids=["horn.m20.lem.s100.rep0"], seeds=[101])
    with pytest.raises(ValueError, match="job_ids"):
        horn_plan(horn, job_ids=[])
    box = CaptureBox(FakeAws())
    with pytest.raises(ValueError, match="nope"):
        run(box, job_ids=["nope"])
    assert not box.calls
    with pytest.raises(ValueError, match="nope"):
        audit_existing(UNUSED, FakeAws(), **horn, job_ids=["nope"])


@pytest.mark.parametrize(
    "kw",
    [
        {"gate_tol": 0.051},
        {"gate_tol": 0},
        {"execute_model_timeout_s": 299},
        {"gpu_memory_utilization": 1.0},
        {"fill": 1, "job_ids": [B]},
    ],
)
def test_bad_serve_settings_are_refused_before_any_aws_call(run, kw) -> None:
    box = CaptureBox(FakeAws())
    with pytest.raises(ValueError):
        run(box, s3_client_factory=refuse_s3_client, **kw)
    assert not box.calls


def test_fill_completes_partial_jobs_under_its_settings_plain_run_leaves_them(
    horn, run
) -> None:
    s3, jobs = FakeAws(), {
        p.job.job_id: p.job for p in build_jobs(UNUSED, **horn)[0]
    }
    run(CaptureBox(s3))
    # B lost rank 1 entirely; C lost rank 0's meta (its npz landed).
    for key in (
        *attention.rank_keys(jobs[B].key, 1),
        attention.rank_keys(jobs[C].key, 0)[1],
    ):
        del s3.objects[key]
    box = CaptureBox(s3)
    report = run(box)
    assert (
        not box.calls
        and sorted(report.partial) == [B, C]
        and report.refilled == []
    )
    assert B in report.skipped_existing
    before = dict(s3.objects)
    # Ranks of this fill gate at 0.04, which only the looser tolerance it asks
    # for admits.
    box = CaptureBox(s3, gate_max_rel=0.04)
    settings = {
        "fill": True,
        "gate_tol": 0.05,
        "execute_model_timeout_s": 3600,
        "gpu_memory_utilization": 0.95,
    }
    report = run(box, job_ids=[A, B, C], capture_max_model_len=4096, **settings)
    assert (
        sorted(box.sent)
        == sorted(report.refilled)
        == sorted(report.verified)
        == [B, C]
    ), report.audit_failures
    assert set(report.skipped_existing) == {A} and report.partial == []
    # Every rank got URLs, existing ones included, and nothing that existed was
    # replaced.
    assert all(len(line["put_urls"]) == 2 for line in box.sent.values())
    assert {key: s3.objects[key] for key in before} == before
    assert box.serve_kwargs == [settings | {"max_model_len": 4096}]
    manifests = [json.loads(s3.objects[key]) for key in report.manifests]
    assert (
        [m["serve"] for m in manifests]
        == [settings | {"max_model_len": 4096}] * 2
        == [report.serve_settings] * 2
    )
    statuses = {e["job_id"]: e["status"] for m in manifests for e in m["jobs"]}
    assert (statuses[A], statuses[B], statuses[C]) == (
        "skipped_existing",
        "verified",
        "verified",
    )
    # Without the flags the serve is told nothing and the manifest records the
    # defaults.
    s3 = FakeAws({key: b"x" for key in attention.rank_keys(jobs[B].key, 1)})
    box = CaptureBox(s3)
    report = run(box)
    assert (
        B not in box.sent
        and report.partial == [B]
        and box.serve_kwargs == [{"max_model_len": None}]
    )
    serve = json.loads(s3.objects[report.manifests[0]])["serve"]
    assert (
        serve["fill"],
        serve["execute_model_timeout_s"],
        serve["gate_tol"],
    ) == (False, 3600, 0.03)


@pytest.mark.parametrize(
    "meta_over, word",
    [
        ({"mode": "mass", "capture_version": 2}, "mode"),
        ({"capture_version": 2}, "capture_version"),
        ({"tp": 4}, "tp"),
    ],
)
def test_fill_refuses_an_incompatible_stem_before_provisioning(
    horn, run, meta_over, word
) -> None:
    s3 = FakeAws()
    run(CaptureBox(s3))
    job = next(
        p.job for p in build_jobs(UNUSED, **horn)[0] if p.job.job_id == B
    )
    for key in attention.rank_keys(job.key, 1):
        del s3.objects[key]
    set_meta(s3, job, 0, **meta_over)
    box = CaptureBox(s3)
    with pytest.raises(ValueError, match=word) as caught:
        run(box, job_ids=[B], fill=True)
    assert B in str(caught.value)
    assert not box.calls and not box.batches


def test_an_earlier_failed_job_completed_by_fill_is_read_as_verified(
    tmp_path, run
) -> None:
    s3 = FakeAws()
    report = run(CaptureBox(s3, lost={B: [1]}))
    assert B in report.failed and len(report.verified) == 3
    lem_manifest = [k for k in report.manifests if "/lem/" in k]
    assert json.loads(s3.objects[lem_manifest[0]])["jobs"][1][
        "status"
    ].startswith("failed")
    out = _pull_and_read(s3, tmp_path / "mirror1")[1]
    assert out["lem"]["jobs"] == 1  # recorded only as failed, so left out
    done = "horn.m20.lem.s100.rep0"
    report = run(CaptureBox(s3), job_ids=[B, done], fill=True)
    assert report.verified == [B], report.audit_failures
    assert list(report.skipped_existing) == [done]
    out = _pull_and_read(s3, tmp_path / "mirror2")[1]
    assert out["lem"]["jobs"] == 2 and out["pad"]["jobs"] == 2


def test_engine_death_shuts_down_saves_the_log_tail_and_reports_unsent_jobs(
    tmp_path, run
) -> None:
    # batch_size 2, longest first: the second job of the first batch kills the
    # engine.
    probe = CaptureBox(FakeAws())
    run(probe, batch_size=2)
    first, second = (
        [line["job_id"] for line in batch["jobs"]] for batch in probe.batches
    )
    s3 = FakeAws()
    status = {
        "healthy": False,
        "container": "exited",
        "log_tail": "EngineDeadError: step timed out\n",
        "serve_log_tail": "",
    }
    box = CaptureBox(
        s3,
        agent_errors={first[1]: "HTTP Error 500: Internal Server Error"},
        full_status=status,
    )
    logs = tmp_path / "reports"
    report = run(box, batch_size=2, engine_log_dir=logs)
    assert len(box.batches) == 1 and sorted(report.not_sent) == sorted(second)
    assert report.engine_died and first[1] in report.engine_died
    assert first[1] in report.failed and report.verified == [first[0]]
    assert box.calls[-1] == "shutdown"
    path = Path(report.engine_log)
    assert path.parent == logs and ar.run_tag(GEMMA, study="horn") in path.name
    assert path.read_text(encoding="utf-8").startswith(
        "EngineDeadError: step timed out"
    )
    entries = {
        e["job_id"]: e["status"]
        for k in report.manifests
        for e in json.loads(s3.objects[k])["jobs"]
    }
    assert entries[first[0]] == "verified"
    assert all(
        entries[job_id] == "not_sent" for job_id in second if job_id in entries
    )
    json.dumps(dataclasses.asdict(report))  # the CLI writes the report this way
