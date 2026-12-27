"""Offline replay of deduction (Horn) transcripts through attention capture.

The labels that make the added lines of a prompt class 1 are covered here too.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import numpy as np
import pytest

from smolbench.deduction.horn import render as horn_render
from smolbench.deduction.horn.theory import Theory
from smolbench.experiments import attention, attention_analysis
from smolbench.hosting import payloads
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests.fakes import (
    CONFIG,
    DS_SPECIALS,
    DSV31,
    GEMMA,
    GEMMA_SPECIALS,
    HORN_PROMPTS,
    HORN_SYSTEM,
    NEMO,
    S3_PREFIX,
    S3_URI,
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
    edit_npz,
    horn_plan,
    horn_replay,
    horn_row,
    raiser,
    read_mirrored,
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
        system=horn_render.SYSTEM,
        pad_query_span=(0, 0),
    )
    ar.check_reasoning_format(model, tok, r.prompt_text)
    assert r.prompt_text.index(horn_render.SYSTEM) < r.prompt_text.index(
        query.strip()
    )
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
    cap = synthetic_capture(600, layers=TWO_LAYERS)
    read_mirrored(mirror, [(cap, "mass", 4)])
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


# The added lines as class 1

ARMS = ("lem", "pad", "tjunk", "both")
CELLS = [("m64", 100), ("m64", 101), ("m20", 100), ("m20", 101)]


@pytest.fixture(name="rungs", scope="module")
def fixture_rungs(tmp_path_factory) -> Path:
    """The cells of ``CELLS``, rendered with every arm."""
    root = tmp_path_factory.mktemp("rungs")
    ar.bt.render_horn_rung(64, [100, 101], rungs_dir=root)
    ar.bt.render_horn_rung(20, [100, 101], rungs_dir=root)
    return root


def _cell(
    rungs: Path, rung: str, seed: int, arm: str
) -> tuple[str, str, list[tuple[int, int]]]:
    """A cell's prompt, its system text and the spans of its added lines."""
    folder = rungs / rung / f"s{seed:04d}" / arm
    query = (folder / "prompt.md").read_text(encoding="utf-8")
    spans = ar._horn_added_line_spans(rungs, rung, seed, arm, query, {})
    return query, (folder / "system.md").read_text(encoding="utf-8"), spans


def _rebuild(
    query: str, system: str, tok, template=None, model: str = GEMMA, **pad
):
    return ar.rebuild_sequence(
        query,
        "r",
        "derive x",
        tokenizer=tok,
        template=template or chat_template(),
        fmt=ar.REASONING_FORMATS[model],
        system=system,
        **pad,
    )


def _check_classes(tok, query: str, spans, labelled, default) -> int:
    """Check class 1 against a character mask of the added lines.

    The check is made independently of the mapping code. A token is class 1
    exactly when all its characters are added; every other token keeps the class
    it has in ``default``, the rebuild without labels. Returns the class-1
    count.
    """
    text, body = (
        labelled.prompt_text,
        query.strip(),
    )  # the templates may trim the query
    assert text.count(body) == 1
    shift = text.index(body) - (len(query) - len(query.lstrip()))
    added = np.zeros(len(text) + len(query), bool)
    for lo, hi in spans:
        added[lo + shift : hi + shift] = True
    added[text.index(body) + len(body) :] = False
    offsets = tok.encode(text).offsets
    want = [
        end > start and bool(added[start:end].all()) for start, end in offsets
    ]
    classes = labelled.classes
    assert [c == 1 for c in classes[: len(offsets)]] == want and set(
        classes[len(offsets) :]
    ) == {3}
    assert (
        labelled.prompt_ids == default.prompt_ids
        and labelled.completion_ids == default.completion_ids
    )
    assert 1 not in default.classes and all(
        d == c for d, c in zip(default.classes, classes) if c != 1
    )
    return sum(want)


class WordTokenizer(CharTokenizer):
    """A word glued to the newline BEFORE it is one token.

    So such tokens straddle line edges.
    """

    def __init__(self) -> None:
        super().__init__()
        self._re = re.compile(
            "|".join(map(re.escape, self.specials)) + r"|\n?[^\s<]+|.", re.S
        )


class SplitConjunctionTokenizer(CharTokenizer):
    """`` ∧`` becomes two tokens with OVERLAPPING offsets.

    The offsets are ``(i, i + 2)`` and ``(i + 1, i + 2)``. Real byte-level
    tokenizers split U+2227 this way.
    """

    def encode_offsets(self, text):
        return [
            (s, e + 1) if text[s : e + 1] == " ∧" else (s, e)
            for s, e in super().encode_offsets(text)
        ]

    def encode_ids(self, text):
        return [
            self.vocab.setdefault(text[s:e], len(self.vocab))
            for s, e in self.encode_offsets(text)
        ]


def _decode(pieces):
    return lambda ids: [pieces[i] for i in ids]


def _rendered(tmp_path: Path) -> Path:
    """A rungs folder holding rung m20, seed 100."""
    ar.bt.render_horn_rung(20, [100], rungs_dir=tmp_path / "rungs")
    return tmp_path / "rungs"


def test_one_span_in_pad_spans_equals_pad_span_and_bad_spans_are_refused() -> (
    None
):
    rng = np.random.default_rng(3)
    alphabet = ["a", "bc", " ", "  \n", "\n", "", "x y", "\t"]
    for _ in range(200):
        pieces = [
            alphabet[i]
            for i in rng.integers(0, len(alphabet), rng.integers(1, 12))
        ]
        n = sum(map(len, pieces))
        lo = int(rng.integers(0, n + 1))
        hi = int(rng.integers(lo, n + 1))
        ids, decode = range(len(pieces)), _decode(pieces)
        single = attention.token_classes(ids, [0], decode, pad_span=(lo, hi))
        assert (
            attention.token_classes(ids, [0], decode, pad_spans=[(lo, hi)])
            == single
        )
    table = {0: "", 1: "Hi", 2: ".", 3: " " * 40, 9: " ok"}
    assert attention.token_classes([0, 1, 2, 3], [9], _decode(table)) == [
        2,
        0,
        0,
        1,
        3,
    ]
    pieces = {1: "ab", 2: " ", 3: "cd"}
    assert attention.token_classes(
        [1, 2, 3], [], _decode(pieces), pad_span=(2, 3)
    ) == [0, 1, 0]
    pieces = ["a\n", "pa", "d\n", "b", "\nq", "q\n", "  ", "c\n"]
    spans = [
        (12, 14),
        (2, 6),
        (9, 12),
        (7, 9),
    ]  # (7, 9) and (9, 12) touch and are labelled as one
    classes = attention.token_classes(
        range(8), [0, 0], _decode(pieces), pad_spans=spans
    )
    assert classes == [0, 1, 1, 0, 1, 1, 1, 0, 3, 3]
    # A token that crosses from a span into text outside every span is not
    # class 1; no span labels nothing.
    assert attention.token_classes(
        range(3), [], _decode(["ab", "cd", "ef"]), pad_spans=[(0, 3)]
    ) == [1, 0, 0]
    unlabelled = attention.token_classes(
        range(8), [0], _decode(pieces), pad_spans=[]
    )
    assert unlabelled == attention.token_classes(
        range(8), [0], _decode(pieces), pad_span=(0, 0)
    )
    assert 1 not in unlabelled
    with pytest.raises(ValueError, match="not both"):
        attention.token_classes(
            [0], [], _decode(["ab"]), pad_span=(0, 1), pad_spans=[(0, 1)]
        )
    for spans in ([(0, 1), (1, 3)], [(2, 1)]):
        with pytest.raises(ValueError, match="pad_spans element"):
            attention.token_classes([0], [], _decode(["ab"]), pad_spans=spans)


def test_straddling_tokens_stay_unlabelled_and_overlapping_offsets_refused():
    kw = {"template": chat_template(DSV31), "fmt": ar.REASONING_FORMATS[DSV31]}
    tok = CharTokenizer(
        DS_SPECIALS + ("cd",)
    )  # "cd" is one token, half inside the span
    r = ar.rebuild_sequence(
        "abcdef", "r", "1", tokenizer=tok, pad_query_spans=[(1, 3)], **kw
    )
    assert r.classes.count(1) == 1 and any(
        "1 straddle" in note for note in r.notes
    ), r.notes
    # Overlapping offsets: the single-span mapping needs the query's
    # tokens to tile it, the other does not.
    query = "Facts\nlem(x) ∧ a(x)\nadd(x) ∧ b(x)\nlem2(x)\nadd2 ∧ c\nGoal\n"
    spans = [
        (query.index(line), query.index(line) + len(line))
        for line in ("add(x) ∧ b(x)\n", "add2 ∧ c\n")
    ]
    tok = SplitConjunctionTokenizer(GEMMA_SPECIALS)
    with pytest.raises(ValueError, match="not adjacent"):
        _rebuild(query, "S", tok, pad_query_span=spans[0])
    default, r = (
        _rebuild(query, "S", tok, pad_query_spans=s) for s in ([], spans)
    )
    assert _check_classes(tok, query, spans, r, default) == sum(
        hi - lo for lo, hi in spans
    )
    offsets = tok.encode(r.prompt_text).offsets
    split = [
        i for i, (a, b) in enumerate(zip(offsets, offsets[1:])) if a[1] > b[0]
    ]
    assert [(r.classes[i] == 1, r.classes[i + 1] == 1) for i in split] == [
        (False, False),
        (True, True),
        (True, True),
    ]


@pytest.mark.parametrize("rung, seed", CELLS)
def test_the_added_lines_are_the_tree_slots_and_the_same_in_every_padded_arm(
    rungs, rung, seed
) -> None:
    found = {}
    for arm in (*ARMS, "rep", "marked-lemma"):
        query, _, spans = _cell(rungs, rung, seed, arm)
        # Each span is one whole line plus its newline, or a run of such lines.
        assert all(
            (lo == 0 or query[lo - 1] == "\n") and query[hi - 1] == "\n"
            for lo, hi in spans
        )
        lines, offset = [], query.index("## Library\n") + len("## Library\n")
        for line in query[offset : query.index("\n\n", offset) + 1].splitlines(
            keepends=True
        ):
            lines.append(
                (line[:-1], any(lo <= offset < hi for lo, hi in spans))
            )
            offset += len(line)
        found[arm] = lines
        assert sum(hi - lo for lo, hi in spans) == sum(
            len(line) + 1 for line, added in lines if added
        )
    lemmas = [line for line, _ in found["lem"]]
    slots = [added for _, added in found["pad"]]
    assert not any(added for _, added in found["lem"])
    for arm in ("pad", "tjunk", "both", "rep", "marked-lemma"):
        tag = horn_render.LEMMA_TAG if arm == "marked-lemma" else ""
        assert [
            added for _, added in found[arm]
        ] == slots  # one set for every padded arm
        assert [
            line.removeprefix(tag) for line, added in found[arm] if not added
        ] == lemmas
    if (rung, seed) == ("m64", 100):
        assert sum(slots) == 1614 - 462 == 1152
    # The pad arm's added lines are exactly its lorem-ipsum lines; both's are
    # the real tree rules.
    lorem = set(horn_render._LOREM)
    assert slots == [set(line.split()) <= lorem for line, _ in found["pad"]]
    theory = Theory.from_json(
        (rungs / rung / f"s{seed:04d}" / "theory.json").read_text(
            encoding="utf-8"
        )
    )
    tree = {theory.rules[key].text() for key in theory.tree_keys()}
    assert (
        sum(slots) == len(theory.tree_keys())
        and {line for line, added in found["both"] if added} <= tree
    )


@pytest.mark.parametrize(
    "rung, seed, make_tokenizer",
    [
        *((rung, seed, CharTokenizer) for rung, seed in CELLS),
        ("m64", 100, WordTokenizer),
    ],
)
def test_the_real_prompts_label_exactly_the_added_lines(
    rungs, rung, seed, make_tokenizer
) -> None:
    for arm in ARMS:
        query, system, spans = _cell(rungs, rung, seed, arm)
        tok = make_tokenizer()
        labelled = _rebuild(query, system, tok, pad_query_spans=spans)
        n = _check_classes(
            tok,
            query,
            spans,
            labelled,
            _rebuild(query, system, tok, pad_query_span=(0, 0)),
        )
        straddling = int(re.search(r"(\d+) straddle", labelled.notes[-1])[1])
        if (
            make_tokenizer is CharTokenizer
        ):  # every added character, spaces and newlines included
            assert straddling == 0 and n == sum(hi - lo for lo, hi in spans)
        else:
            # "\n<word>" tokens cross from a lemma line into an added one and
            # back
            assert (straddling > 0) == (arm != "lem")
        assert (n == 0) == (arm == "lem")


@pytest.mark.parametrize("model", [NEMO, DSV31, GEMMA])
def test_the_real_tokenizers_label_exactly_the_added_lines(
    rungs, model, monkeypatch
) -> None:
    tok, template = cached_checkpoint(model, monkeypatch)
    if template is None:
        pytest.skip(f"{model} chat template not cached")
    counts = {}
    for arm in ARMS:
        query, system, spans = _cell(rungs, "m64", 100, arm)
        default, labelled = (
            _rebuild(query, system, tok, template, model, **pad)
            for pad in ({"pad_query_span": (0, 0)}, {"pad_query_spans": spans})
        )
        counts[arm] = _check_classes(tok, query, spans, labelled, default)
    assert counts["lem"] == 0 and min(counts[arm] for arm in ARMS[1:]) > 0
    # The renamed tree rules are token-matched to the real ones, so the two
    # counts are close.
    assert abs(counts["tjunk"] - counts["both"]) <= 0.02 * counts["both"]


def _horn(tmp_path: Path, rungs: Path, cells, arms) -> dict:
    """The arguments of a replay of these rendered cells."""
    rows = [
        horn_row(
            seed,
            arm,
            rung=rung,
            prompt=(
                rungs / rung / f"s{seed:04d}" / arm / "prompt.md"
            ).read_text("utf-8"),
        )
        for rung, seed in cells
        for arm in arms
    ]
    return {
        "study": "horn",
        "rungs_dir": rungs,
        "horn_rows": write_rows(tmp_path / f"{GEMMA}.jsonl", rows),
    }


def test_the_labels_change_only_the_added_lines_and_the_plan_counts_them(
    tmp_path: Path, rungs
) -> None:
    horn = _horn(tmp_path, rungs, CELLS[::2], ARMS)
    default, errors = build_jobs(Path("unused"), **horn)
    labelled, label_errors = build_jobs(
        Path("unused"), **horn, label_added_lines=True
    )
    assert errors == label_errors == [] and len(default) == len(labelled) == 8
    counts = dict.fromkeys(ARMS, 0)
    for before, item in zip(default, labelled):
        a, b = before.job, item.job
        assert (a.job_id, a.key, a.prompt_token_ids) == (
            b.job_id,
            b.key,
            b.prompt_token_ids,
        ) and 1 not in a.classes
        assert all(new in (1, old) for old, new in zip(a.classes, b.classes))
        assert any("pad ranges by construction" in note for note in item.notes)
        counts[item.run.arm] += b.classes.count(1)
    assert counts["lem"] == 0 and min(counts[arm] for arm in ARMS[1:]) > 0

    plain, plan = horn_plan(horn), horn_plan(horn, label_added_lines=True)
    assert (
        "label_added_lines" not in plain.summary()
        and "class1_tokens" not in plain.per_arm["pad"]
    )
    assert {
        arm: plan.per_arm[arm]["class1_tokens"] for arm in ARMS
    } == counts and plan.errors == []
    assert plan.per_arm["pad"]["class1_tokens_mean"] == counts["pad"] / 2
    assert (
        "label_added_lines: the added lines of every padded arm are class 1"
        in plan.summary()
    )
    assert f"class-1 tokens {counts["tjunk"]} total" in plan.summary()
    # Everything but the labels is the same plan.
    assert (plan.total_tokens, plan.est_capture_bytes) == (
        plain.total_tokens,
        plain.est_capture_bytes,
    )


def _expected_job(cap: dict, kind: str) -> tuple:
    """Mass by class and pooled pad ratio, by definition.

    Both are taken over all layers, then over the global ones.
    """
    if kind == "mass":
        layer_mass = (
            cap["mass"].astype(np.float64).mean(axis=(1, 2))
        )  # [layers, 4 classes]
        ratio = attention_analysis.whitespace_ratio(
            cap["mass"].astype(np.float32), cap["classes"], cap["query_start"]
        )
        sums, counts = np.nansum(ratio, axis=1, dtype=np.float64), (
            ~np.isnan(ratio)
        ).sum(axis=1)
    else:
        s = cap["summary"]
        layer_mass = (s["sum_mass"] / s["rows"]).mean(axis=1)
        sums, counts = s["sum_pad_ratio"], s["n_pad_ratio"]
    is_global = cap["sliding_window"] == 0
    return tuple(
        value
        for layers in (slice(None), is_global)
        for value in (
            layer_mass[layers].mean(axis=0),
            sums[layers].sum() / counts[layers].sum(),
        )
    )


def test_the_reader_reports_mass_by_class_and_per_job_ratios_for_horn_arms(
    tmp_path: Path,
) -> None:
    layers = (TWO_LAYERS[1], (5, False))  # one global, one sliding window
    no_pad = (0,) * 13 + (2,) + (3,) * 11
    jobs = {
        ("pad", 100): ("mass", synthetic_capture(11, layers=layers)),
        ("pad", 101): ("summary", synthetic_capture(12, layers=layers)),
        ("lem", 100): (
            "summary",
            synthetic_capture(13, layers=layers, classes=no_pad),
        ),
    }

    def read(root: Path, **changes) -> dict:
        for (arm, seed), (kind, cap) in jobs.items():
            folder = root / "deduction" / "horn" / GEMMA / "m20" / arm
            folder.mkdir(parents=True, exist_ok=True)
            for rank in range(2):
                blob = edit_npz(capture_npz(cap, rank, 2, kind), **changes)
                (folder / f"s{seed}.rep0.r{rank}.npz").write_bytes(blob)
            entry = {
                "job_id": f"horn.m20.{arm}.s{seed}.rep0",
                "status": "verified",
            }
            (folder / f"manifest--{seed}.json").write_text(
                json.dumps({"jobs": [entry]})
            )
        return ar.read_captures(GEMMA, root, study="horn", config=CONFIG)

    out = read(tmp_path / "a")
    pad, lem = out["pad"], out["lem"]
    assert [label[-14:] for label in pad["job_labels"]] == [
        "/pad/s100.rep0",
        "/pad/s101.rep0",
    ]
    mass, ratio, global_mass, global_ratio = zip(
        *(_expected_job(cap, kind) for kind, cap in list(jobs.values())[:2])
    )
    np.testing.assert_allclose(
        pad["mass_mean"], np.mean(mass, axis=0), rtol=1e-12
    )
    np.testing.assert_allclose(
        pad["mass_global_mean"], np.mean(global_mass, axis=0), rtol=1e-12
    )
    np.testing.assert_allclose(pad["ratio_per_job"], ratio, rtol=1e-6)
    np.testing.assert_allclose(
        pad["ratio_global_per_job"], global_ratio, rtol=1e-6
    )
    assert (
        pad["mass_mean"].shape == (4,) and pad["mass_mean"].sum() <= 1 + 1e-6
    )  # the sink takes the rest
    assert np.isfinite(pad["ratio_mean"]) and pad["pad_tokens_mean"] == 6
    # An arm without class-1 tokens: zero pad mass, undefined ratios.
    assert lem["mass_mean"][1] == 0 == lem["pad_tokens_mean"]
    assert np.isnan(lem["ratio_mean"]) and np.isnan(lem["ratio_per_job"][0])
    # Without the window array every layer counts as global for mass and
    # ratio, and none for entropy.
    pad = read(tmp_path / "b", sliding_window=None)["pad"]
    np.testing.assert_array_equal(pad["mass_global_mean"], pad["mass_mean"])
    np.testing.assert_array_equal(
        pad["ratio_global_per_job"], pad["ratio_per_job"]
    )
    assert np.isnan(pad["entropy_global_mean"])


def test_cells_whose_added_lines_cannot_be_located_are_refused(
    tmp_path: Path,
) -> None:
    rungs = _rendered(tmp_path)
    seed_dir = rungs / "m20" / "s0100"
    query = (seed_dir / "pad" / "prompt.md").read_text(encoding="utf-8")

    def locate(text, arm="pad"):
        return ar._horn_added_line_spans(rungs, "m20", 100, arm, text, {})

    added = {lo for lo, _ in locate(query)}
    assert added
    with pytest.raises(
        ValueError, match="disagree"
    ):  # one library line more than the theory shows
        locate(query.replace("## Library\n", "## Library\nextra\n"))
    # A lemma line that differs from the lem arm's line in the same position.
    lines = query.split("\n")
    head = lines.index("## Library")
    starts = [sum(len(x) + 1 for x in lines[:i]) for i in range(len(lines))]
    lines[
        next(i for i in range(head + 1, len(lines)) if starts[i] not in added)
    ] = "zzz(x) → yyy(x)"
    with pytest.raises(ValueError, match="lemma lines"):
        locate("\n".join(lines))
    with pytest.raises(ValueError, match="^arm 'nope': "):
        locate(query, "nope")
    (seed_dir / "theory.json").unlink()
    with pytest.raises(ValueError, match="theory.json not found"):
        locate(query)


def test_a_marked_lemma_prompt_with_an_untagged_lemma_line_is_refused(
    tmp_path: Path,
) -> None:
    rungs = _rendered(tmp_path)
    query = (rungs / "m20" / "s0100" / "marked-lemma" / "prompt.md").read_text(
        encoding="utf-8"
    )
    assert ar._horn_added_line_spans(
        rungs, "m20", 100, "marked-lemma", query, {}
    )
    head, _, rest = query.partition("\n" + horn_render.LEMMA_TAG)
    with pytest.raises(ValueError, match="first difference at lemma line 1;"):
        ar._horn_added_line_spans(
            rungs, "m20", 100, "marked-lemma", head + "\n" + rest, {}
        )


def test_the_labels_are_accepted_for_the_induction_study_and_must_be_bools(
    tmp_path: Path,
) -> None:
    plan = ar.plan_replay(
        tmp_path, [GEMMA], s3_uri=S3_URI, label_added_lines=True
    )[GEMMA]
    assert (
        plan.label_added_lines is True and plan.jobs == 0 and plan.errors == []
    )
    assert build_jobs(tmp_path, "p", label_added_lines=True) == ([], [])
    for name in ("label_added_lines", "label_answer_tokens"):
        with pytest.raises(ValueError, match="must be a bool"):
            ar.plan_replay(
                tmp_path,
                [GEMMA],
                s3_uri=S3_URI,
                study="horn",
                horn_rows=tmp_path / "x.jsonl",
                **{name: "yes"},
            )
        with pytest.raises(ValueError, match="must be a bool"):
            ar.plan_replay(tmp_path, [GEMMA], s3_uri=S3_URI, **{name: 1})


def test_every_manifest_of_a_labelled_run_records_the_flag(
    tmp_path: Path, monkeypatch
) -> None:
    rungs = _rendered(tmp_path)
    horn = _horn(tmp_path, rungs, [("m20", 100)], ("lem", "pad"))
    s3 = FakeAws()
    box = CaptureBox(s3)
    report = horn_replay(
        tmp_path, horn, box, s3, monkeypatch, label_added_lines=True
    )
    assert (
        len(report.verified) == 2
        and len(report.manifests) == 2
        and report.plan.label_added_lines
    )
    assert 1 not in box.sent["horn.m20.lem.s100.rep0"]["classes"]
    assert 1 in box.sent["horn.m20.pad.s100.rep0"]["classes"]
    for key in report.manifests:
        assert json.loads(s3.objects[key])["label_added_lines"] is True
    # The default run under another bucket writes no such key.
    s3b = FakeAws()
    plain = horn_replay(tmp_path, horn, CaptureBox(s3b), s3b, monkeypatch)
    assert plain.manifests
    assert all(
        "label_added_lines" not in json.loads(s3b.objects[k])
        for k in plain.manifests
    )
    # The post-hoc audit of the labelled captures passes, and its manifests
    # carry the flag too.
    s3.objects = {k: v for k, v in s3.objects.items() if "manifest--" not in k}
    audit = audit_existing(Path("unused"), s3, **horn, label_added_lines=True)
    assert len(audit.verified) == 2 and not audit.audit_failures
    assert all(
        json.loads(s3.objects[k])["label_added_lines"] is True
        for k in audit.manifests
    )
    # Audited against the default classes, the labelled pad capture does not
    # match.
    s3.objects = {k: v for k, v in s3.objects.items() if "manifest--" not in k}
    mismatch = audit_existing(Path("unused"), s3, **horn)
    assert list(mismatch.audit_failures) == ["horn.m20.pad.s100.rep0"]
    # A padded arm whose added lines label no token is a plan error, never
    # planned unlabelled.
    with monkeypatch.context() as patch:
        patch.setattr(ar, "_horn_added_line_spans", lambda *_args: [])
        plan = horn_plan(horn, label_added_lines=True)
    assert (
        plan.jobs == 1
        and len(plan.errors) == 1
        and "no class-1 token" in plan.errors[0]
    )
    # Without theory.json no cell can be labelled; the default plan does not
    # read it at all.
    (rungs / "m20" / "s0100" / "theory.json").unlink()
    plan = horn_plan(horn, label_added_lines=True)
    assert (
        plan.jobs == 0
        and plan.per_arm["pad"]["errors"] == 1
        and all("theory.json" in e for e in plan.errors)
    )
    assert horn_plan(horn).errors == []
