"""Offline tests of the Bedrock-transcript attention replay driver.

The driver is ``notebooks/ablations/attention_replay.py``.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import functools
import io
import json
import logging
import math
import os
import re
import signal
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import huggingface_hub
import numpy as np
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from huggingface_hub import constants as hub_constants
from huggingface_hub import errors as hub_errors

from smolbench.experiments import attention
from smolbench.hosting import lifecycle
from smolbench.io import objects
from smolbench.io.result_files import marks_from_yaml
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests.fakes import (
    CONFIG,
    DS_SPECIALS,
    DSV31,
    GEMMA,
    NEMO,
    PAD,
    S3_PREFIX,
    S3_URI,
    STAMP_A,
    STAMP_B,
    CaptureBox,
    CharTokenizer,
    FakeAws,
    attention_replay,
    audit,
    audit_existing,
    build_jobs,
    cached_checkpoint,
    chat_template,
    client_error,
    edit_npz,
    job_capture,
    raiser,
    replay,
    set_meta,
    store_capture,
    store_edited,
    stubs,
    write_results,
    write_run,
)

ar = attention_replay()
_MIRROR_CONFIG = {"num_hidden_layers": 3, "num_attention_heads": 4}
_DENIED = (RuntimeError("TerminateInstances denied"),)
no_s3 = raiser(AssertionError("an S3 client was built"))


def _prompt_pad(tok, rebuilt) -> str:
    """The text of the class-1 prompt tokens."""
    return "".join(
        tok.decode_tokens(
            [i for i, c in zip(rebuilt.prompt_ids, rebuilt.classes) if c == 1]
        )
    )


def test_rebuild_labels_template_query_pad_and_completion_tokens() -> None:
    query = "Rule: x" + PAD + "Q?"
    r = ar.rebuild_sequence(
        query,
        "think",
        "42",
        tokenizer=CharTokenizer(DS_SPECIALS),
        template=chat_template(DSV31),
        fmt=ar.REASONING_FORMATS[DSV31],
    )
    assert (
        r.prompt_text
        == "<｜begin▁of▁sentence｜><｜User｜>"
        + query
        + "<｜Assistant｜><think>"
    )
    # The template opened the thinking block, so the completion does not
    # repeat it.
    assert r.completion_text == "think</think>42<｜end▁of▁sentence｜>"
    assert len(r.completion_ids) == 5 + 1 + 2 + 1 and len(r.classes) == len(
        r.prompt_ids
    ) + len(r.completion_ids)
    # Template tokens and the space in "Rule: x" are 2, visible query
    # characters 0, the run 1.
    runs = [(c, len(list(group))) for c, group in groupby(r.classes)]
    assert runs == [
        (2, 2),
        (0, 5),
        (2, 1),
        (0, 1),
        (1, 80),
        (0, 2),
        (2, 2),
        (3, 9),
    ]


def test_rebuild_opens_thinking_block_shifts_pad_when_template_strips_query():
    tok = CharTokenizer()
    r = ar.rebuild_sequence(
        "  headXYZtail  ",
        "plan",
        "7",
        tokenizer=tok,
        template=chat_template(),
        fmt=ar.REASONING_FORMATS[GEMMA],
        pad_query_span=(6, 9),
    )
    assert r.completion_text == "<|channel>thought\nplan<channel|>7<turn|>"
    assert r.prompt_text.endswith("<|turn>model\n") and any(
        "strip" in n for n in r.notes
    ), r.notes
    assert _prompt_pad(tok, r) == "XYZ" and r.classes.index(3) == len(
        r.prompt_ids
    )


@pytest.mark.parametrize(
    "pad, bad",
    [
        ({"pad_query_span": (0, 9)}, "(0, 9)"),
        ({"pad_query_span": (6, 15)}, "(6, 15)"),
        ({"pad_query_spans": [(6, 9), (13, 15)]}, "(13, 15)"),
    ],
)
def test_a_pad_range_in_whitespace_the_template_stripped_is_refused(
    pad, bad
) -> None:
    with pytest.raises(
        ValueError, match=re.escape(f"pad range {bad} reaches into whitespace")
    ):
        ar.rebuild_sequence(
            "  headXYZtail  ",
            "plan",
            "7",
            tokenizer=CharTokenizer(),
            template=chat_template(),
            fmt=ar.REASONING_FORMATS[GEMMA],
            **pad,
        )


def test_rebuild_rejects_wrong_format_guess_bad_pad_span_and_repeated_query():
    with pytest.raises(
        ar.ReasoningFormatError
    ):  # no <|channel> / <channel|> / <turn|> specials
        ar.check_reasoning_format(
            GEMMA, CharTokenizer(("<|turn>",)), "<|turn>model\n"
        )
    kw = {
        "tokenizer": CharTokenizer(DS_SPECIALS),
        "fmt": ar.REASONING_FORMATS[DSV31],
    }
    for span in ((-1, 2), (3, 2), (0, 99)):
        with pytest.raises(ValueError, match="pad_query_span"):
            ar.rebuild_sequence(
                "abcdef",
                "r",
                "1",
                template=chat_template(DSV31),
                pad_query_span=span,
                **kw,
            )
    twice = ar.ChatTemplate(
        "{{ messages[0]['content'] }}|{{ messages[0]['content'] }}"
    )
    with pytest.raises(ValueError, match="2 times"):
        ar.rebuild_sequence(
            "abcdef", "r", "1", template=twice, pad_query_span=(1, 3), **kw
        )
    with pytest.raises(
        ar.TemplateMismatch, match="2 times"
    ):  # without a span too
        ar.rebuild_sequence("abcdef", "r", "1", template=twice, **kw)
    with pytest.raises(ar.TemplateMismatch, match="stored query"):
        ar.rebuild_sequence(
            "abcdef", "r", "1", template=ar.ChatTemplate("nothing"), **kw
        )


@pytest.mark.parametrize("model", [DSV31, NEMO, GEMMA])
def test_real_tokenizer_delimiters_and_class_boundaries(
    model: str, monkeypatch
) -> None:
    """With a stand-in template, and the real one when it is cached.

    The stand-in template uses the real special tokens.
    """
    tok, cached = cached_checkpoint(model, monkeypatch)
    stand_in = (
        chat_template(model)
        if model != NEMO
        else ar.ChatTemplate(
            "{% for m in messages %}<|im_start|>user\n"
            "{{ m['content'] }}<|im_end|>\n{% endfor %}"
            "{% if add_generation_prompt %}<|im_start|>assistant\n<think>\n"
            "{% endif %}"
        )
    )
    fmt, query = (
        ar.REASONING_FORMATS[model],
        "Sequence: 3 6 9" + PAD + "What comes next?",
    )
    for template in filter(None, (stand_in, cached)):
        r = ar.rebuild_sequence(
            query,
            "Step by step.",
            "12",
            tokenizer=tok,
            template=template,
            fmt=fmt,
        )
        ar.check_reasoning_format(model, tok, r.prompt_text)
        # The delimiters are single special tokens of the real vocabulary.
        for special in (fmt.think_close, fmt.end_of_turn):
            assert tok.encode(special).ids == [tok.token_to_id(special)]
        assert r.completion_ids[-1] == tok.token_to_id(fmt.end_of_turn)
        assert tok.token_to_id(fmt.think_close) in r.completion_ids
        q = len(r.prompt_ids)
        assert (
            r.classes.index(3) == q
            and set(r.classes[q:]) == {3}
            and _prompt_pad(tok, r) == PAD
        )
        start = r.prompt_text.index(query)
        assert {
            c
            for (_, e), c in zip(tok.encode(r.prompt_text).offsets, r.classes)
            if e <= start
        } == {2}


def test_an_uncached_template_file_offline_is_not_replaced_by_the_config_entry(
    tmp_path, monkeypatch
) -> None:
    revision = "0123456789abcdef0123456789abcdef01234567"
    snapshot = tmp_path / "models--org--tpl" / "snapshots" / revision
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer_config.json").write_text(
        json.dumps(
            {
                "chat_template": "CONFIG {{ messages[0]['content'] }}",
                "bos_token": "<s>",
                "eos_token": "</s>",
            }
        )
    )
    monkeypatch.setattr(hub_constants, "HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setattr(
        ar, "_spec_repo_revision", lambda model: ({}, "org/tpl", revision)
    )
    with pytest.raises(ar.TemplateUnavailable, match="chat_template.jinja"):
        ar.load_chat_template("any", local_files_only=True)
    # The hub's cached "not in the repo" marker is a real answer, so the
    # config entry decides.
    marker = (
        tmp_path
        / "models--org--tpl"
        / ".no_exist"
        / revision
        / "chat_template.jinja"
    )
    marker.parent.mkdir(parents=True)
    marker.touch()
    template = ar.load_chat_template("any", local_files_only=True)
    assert template.source.startswith("CONFIG") and template.bos_token == "<s>"

    def not_in_repo(repo, filename, **_kw):
        del repo  # Unused: hf_hub_download passes the repository first.
        if filename == "chat_template.jinja":
            raise hub_errors.EntryNotFoundError("404")
        return str(snapshot / filename)

    # Online, the hub's "no such file" answer lets the config entry decide.
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", not_in_repo)
    assert ar.load_chat_template("any").source.startswith("CONFIG")


@pytest.mark.parametrize("name", ["bos_token", "eos_token"])
@pytest.mark.parametrize("entry", [{}, {"content": None}])
def test_a_tokenizer_config_without_a_special_token_is_refused(
    tmp_path, monkeypatch, name, entry
) -> None:
    config = {"bos_token": "<s>", "eos_token": {"content": "</s>"}}
    (tmp_path / "chat_template.jinja").write_text("{{ bos_token }}")
    monkeypatch.setattr(
        huggingface_hub,
        "hf_hub_download",
        lambda _repo, filename, **_kw: str(tmp_path / filename),
    )
    (tmp_path / "tokenizer_config.json").write_text(json.dumps(config))
    template = ar.load_chat_template(GEMMA)
    assert (template.bos_token, template.eos_token) == ("<s>", "</s>")
    del config[name]
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps(config | ({name: entry} if entry else {}))
    )
    with pytest.raises(
        ar.TemplateUnavailable,
        match=f"{GEMMA}: tokenizer_config.json has no text for {name}",
    ):
        ar.load_chat_template(GEMMA)


@pytest.mark.parametrize("load", [ar.load_chat_template, ar.load_model_config])
@pytest.mark.parametrize(
    "spec, repo",
    [
        ({"hf_model_id": "org/base"}, "org/base"),
        # The pin belongs to the weights repository, never to tokenizer_hf_id's.
        (
            {
                "hf_model_id": "org/fp8",
                "tokenizer_hf_id": "org/tok",
                "vllm_args": ["--tokenizer-revision", "abc"],
            },
            "org/tok",
        ),
    ],
)
def test_a_spec_without_a_pinned_tokenizer_revision_is_refused(
    monkeypatch, load, spec, repo
) -> None:
    monkeypatch.setitem(ar.specs.EC2_DEPLOY_SPECS, "unpinned", spec)
    monkeypatch.setattr(
        huggingface_hub, "hf_hub_download", raiser(OSError("the hub was asked"))
    )
    with pytest.raises(
        ar.TemplateUnavailable,
        match=(f"unpinned: .* pins no tokenizer revision for {repo}"),
    ):
        load("unpinned")


def test_plan_replay_records_a_missing_template_instead_of_raising(
    tmp_path: Path, monkeypatch
) -> None:
    write_results(tmp_path)
    untemplated = raiser(ar.TemplateUnavailable("not cached"))
    kw = stubs() | {
        "template_for": untemplated,
        "config_for": lambda _model: {},
    }
    plans = ar.plan_replay(tmp_path, [GEMMA, NEMO], **kw)
    assert plans[GEMMA].jobs == 0 and plans[GEMMA].errors
    assert plans[NEMO].marks == 0  # no results at all for this model
    for models, bad, word in (
        ([GEMMA], {"seeds": ["1"]}, "seeds must be integers"),
        ([GEMMA, NEMO], {"job_ids": ["q"]}, "job_ids selects"),
    ):
        with pytest.raises(ValueError, match=word):
            ar.plan_replay(tmp_path, models, **bad, **kw)
    monkeypatch.setitem(ar.INSTANCE_TYPES, GEMMA, ())  # no tp can be derived
    assert (
        "no instance type"
        in ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA].est_basis
    )


def test_plan_replay_counts_marks_tokens_and_estimates_from_the_vendored_config(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    write_results(tmp_path, DSV31)
    kw = {
        name: value for name, value in stubs().items() if name != "config_for"
    }
    plan = ar.plan_replay(tmp_path, [DSV31], **kw)[DSV31]
    assert (
        plan.runs,
        plan.marks,
        plan.jobs,
        plan.unreasoned_marks,
        plan.errors,
    ) == (2, 3, 3, 1, [])
    # Each sequence: BOS, <｜User｜>, the query, <｜Assistant｜>, <think>; then "r"
    # (or nothing), </think>, "1" and the end of the turn: (tokens, completion
    # tokens) per mark.
    lengths = [(2 + 2 + 2 + 4, 4), (2 + 4 + 2 + 4, 4), (2 + 83 + 2 + 3, 3)]
    assert plan.per_arm["intens"] == {
        "marks": 2,
        "total_tokens": 22,
        "max_tokens": 12,
        "over_context": 0,
    }
    assert (
        plan.per_arm["noise_intens"]["max_tokens"] == 90 == plan.max_tokens
        and plan.total_tokens == 112
    )
    assert (
        plan.instance_types == ar.INSTANCE_TYPES[DSV31]
        and plan.tp_estimate == 8
    )
    # 61 attention layers (the unloaded MTP layer excluded), 128 heads, 7
    # float16 values a row and head.
    assert plan.est_capture_bytes == sum(
        61 * c * 128 * 7 * 2 + 8 * n for n, c in lengths
    )
    assert (
        plan.est_basis.startswith("ESTIMATE:")
        and "layers=61, heads=128, tp=8" in plan.est_basis
    )
    assert "not stored" in plan.bedrock_token_counts and plan.approximations
    assert (
        not plan.serve_verified
        and plan.serve_unverified_reason == ar.SERVE_UNVERIFIED[DSV31]
    )
    text = plan.summary()
    assert (
        "capture: supported" in text
        and f"serving: UNVERIFIED: {ar.SERVE_UNVERIFIED[DSV31]}" in text
    )
    write_results(tmp_path)
    gemma = ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA]
    assert (
        gemma.serve_verified
        and gemma.serve_unverified_reason is None
        and "UNVERIFIED" not in gemma.summary()
    )


def test_missing_or_damaged_vendored_config_file_is_not_replaced_by_download(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "arch_configs_raw.json"
    monkeypatch.setattr(ar, "_ARCH_CONFIGS_PATH", path)
    monkeypatch.setattr(ar, "_hub_json", lambda *_args: CONFIG)
    with pytest.raises(FileNotFoundError, match=path.name):
        ar.load_model_config(GEMMA)
    path.write_text('{"gemma-4-31b": ')
    with pytest.raises(json.JSONDecodeError):
        ar.load_model_config(GEMMA)
    path.write_text(
        "{}"
    )  # a file without the model's entry: its pinned config is downloaded
    assert ar.load_model_config(GEMMA)[0] == CONFIG


def test_deepseek_serves_shorter_context_longer_job_counted_per_arm_never_sent(
    tmp_path,
) -> None:
    assert (
        ar.CAPTURE_MAX_MODEL_LEN[DSV31]
        == 49152
        < EC2_DEPLOY_SPECS[DSV31]["max_model_len"]
        == 131072
    )
    write_run(
        tmp_path, "intens", ["ab", "x" * 50_000], model=DSV31
    )  # one token per character
    write_run(tmp_path, "noise_intens", ["ab", "cd"], model=DSV31)
    plan = ar.plan_replay(tmp_path, [DSV31], **stubs())[DSV31]
    assert (
        plan.jobs == 4
        and plan.over_context == 1
        and plan.capture_max_model_len == 49152
    )
    # Exclusions that differ by arm would bias a mean over responses, so each
    # arm has its count.
    assert {
        arm: s["over_context"] for arm, s in plan.per_arm.items() if s["marks"]
    } == {"intens": 1, "noise_intens": 0}
    for arm, n in (("intens", 1), ("noise_intens", 0)):
        assert re.search(
            rf"  arm {arm}: .*, {n} over the 49152-token capture context",
            plan.summary(),
        )
    s3 = FakeAws()
    box = CaptureBox(s3)
    report = replay(tmp_path, box, s3, model=DSV31, allow_unverified_serve=True)
    assert (
        box.calls[0] == f"provision:{",".join(ar.INSTANCE_TYPES[DSV31])}"
        and box.calls[-1] == "shutdown"
    )
    assert box.serve_kwargs == [{"max_model_len": 49152}]
    assert len(report.over_context) == 1 and len(report.verified) == 3 == len(
        box.sent
    )
    assert report.over_context[0] not in box.sent


@pytest.mark.parametrize(
    "model, kw, error",
    [
        *(
            (GEMMA, {"approved": bad}, ar.ApprovalRequired)
            for bad in (False, None, 1, "yes", "True")
        ),
        # The approval gate comes first; then only the True singleton lifts the
        # serve refusal.
        (DSV31, {"approved": False}, ar.ApprovalRequired),
        (DSV31, {}, ar.ServeUnverified),
        *(
            (DSV31, {"allow_unverified_serve": bad}, ar.ServeUnverified)
            for bad in (1, "yes", "True")
        ),
    ],
)
def test_the_gates_refuse_before_any_client_and_say_what_would_launch(
    tmp_path, capsys, model, kw, error
) -> None:
    write_results(tmp_path, model)
    box = CaptureBox(FakeAws())
    with pytest.raises(
        error,
        match="tokenizer" if error is ar.ServeUnverified else "approved=True",
    ):
        replay(tmp_path, box, None, model=model, s3_client_factory=no_s3, **kw)
    assert not box.calls
    out = capsys.readouterr().out
    assert ar.INSTANCE_TYPES[model][0] in out and "us-east-1" in out
    assert ("serving: UNVERIFIED" in out) == (model == DSV31)


def test_find_runs_reads_only_the_models_own_folder(tmp_path: Path) -> None:
    path = write_run(tmp_path, "intens", ["ab"])
    padded = path.parent.with_name(
        "seed=07"
    )  # the path on disk is kept, not rebuilt from the number
    path.parent.rename(padded)
    write_run(tmp_path, "intens", ["ab"], seed=3)
    superseded = write_run(tmp_path, "extens", ["ab"], seed=3)
    superseded.with_suffix(".superseded").touch()
    # Neither another arm that holds "--" nor an empty stamp is an "intens" or
    # "extens" run.
    for name in ("intens--a--0.yaml", "extens--.yaml"):
        (superseded.parent / name).touch()
    other = (
        tmp_path / "induction" / NEMO
    )  # a malformed tree of another model is not this one's problem
    (other / "seed=x").mkdir(parents=True)
    (other / "seed=x" / path.name).touch()
    (other / "seed=1").touch()
    runs = ar.find_runs(tmp_path, GEMMA)
    assert [(run.seed, run.arm, run.path.parent.name) for run in runs] == [
        (3, "intens", "seed=3"),
        (7, "intens", "seed=07"),
    ]
    assert (
        all(run.path.is_file() for run in runs)
        and ar.find_runs(tmp_path, DSV31) == []
    )
    with pytest.raises(
        ValueError, match="seed=x: seed directory name must be seed=<int>"
    ):
        ar.find_runs(tmp_path, NEMO)


@pytest.mark.parametrize(
    "text, bad",
    [
        ("a â\u0086\u0092 b", True),
        ("á»«", True),
        ("x Ã© y", True),
        ("a ∧ b → c", False),
        ("ừ", False),
        ("plain ascii", False),
        ("", False),
        (None, False),
        ("café", False),
    ],
)
def test_looks_misdecoded_flags_utf8_read_as_latin1_and_passes_clean_text(
    text, bad
) -> None:
    assert ar.looks_misdecoded(text) is bad


def test_a_misdecoded_mark_is_reported_and_not_planned(tmp_path: Path) -> None:
    """One bad field drops that mark into the error list.

    The run's other marks still plan.
    """
    rows = [
        ("ab", "r", "1"),
        ("ab", "r", "â\u0086\u0092"),  # q1: "→" read as latin-1
        ("a → b", "r", "1"),
        ("ab", "x Ã©", "1"),
        ("a á»« b", "r", "1"),
    ]
    path = write_run(tmp_path, "intens", rows, model=DSV31)
    assert (
        marks_from_yaml(path.read_text()).marks[1].response == "â\u0086\u0092"
    )  # stored as-is
    jobs, errors = build_jobs(tmp_path, model=DSV31)
    assert [j.mark_index for j in jobs] == [0, 2]
    assert len(errors) == 3, errors
    for idx, field_name in ((1, "response"), (3, "reasoning"), (4, "query")):
        (line,) = [e for e in errors if f"#q{idx}:" in e]
        assert str(path) in line and field_name in line, line


def _replay_fakes(tmp_path: Path, **box_kw) -> tuple[FakeAws, CaptureBox]:
    write_results(tmp_path)
    s3 = FakeAws()
    return s3, CaptureBox(s3, **box_kw)


def test_replay_resumes_and_never_writes_a_key_twice(tmp_path) -> None:
    s3, box = _replay_fakes(tmp_path)
    # A capture from an earlier invocation already sits under the first intens
    # mark.
    existing = (
        f"bedrock-trio/attention/induction/{GEMMA}/seed=0/"
        f"intens--{STAMP_A}/q0.r0.npz"
    )
    s3.objects[existing] = b"earlier"
    report = replay(tmp_path, box, s3)
    assert box.calls == [
        "provision:" + ",".join(ar.INSTANCE_TYPES[GEMMA]),
        f"serve:{GEMMA}:capture=True",
        "shutdown",
    ]
    assert len(box.sent) == 2 and not any(
        j.endswith(".q0") and ".intens." in j for j in box.sent
    )
    assert (
        len(report.verified) == 2
        and not report.failed
        and not report.audit_failures
    )
    assert s3.objects[existing] == b"earlier"
    assert len(s3.puts) == len(set(s3.puts)), "a key was written twice"
    assert report.manifests and all("manifest--" in k for k in report.manifests)
    manifest = json.loads(s3.objects[report.manifests[0]])
    assert (
        manifest["mode"] == "mass"
        and manifest["capture"] == attention.CAPTURE_MARKER
    )
    # The captured classes are the rebuilt ones: query rows start at the first
    # completion token.
    for key in s3.objects:
        if key.endswith(".r0.npz") and key != existing:
            arrays = np.load(io.BytesIO(s3.objects[key]))
            assert arrays["classes"].tolist().index(3) == int(
                arrays["query_start"]
            )
    # Second invocation: everything exists, so nothing is provisioned and
    # nothing is written.
    puts_before, second_box = list(s3.puts), CaptureBox(s3)
    again = replay(tmp_path, second_box, s3)
    assert not second_box.calls and s3.puts == puts_before
    assert len(again.skipped_existing) == 3


@pytest.mark.parametrize(
    "kw, word",
    [
        ({"mode": "rows"}, "mode must be"),
        ({"fill": True}, "job_ids"),
        ({"audit_arrays": "every"}, "audit_arrays"),
        *(({"audit_workers": bad}, "audit_workers") for bad in (0, -2, True)),
    ],
)
def test_replay_refuses_a_bad_call_before_the_box_is_provisioned(
    tmp_path, kw, word
) -> None:
    _, box = _replay_fakes(tmp_path)
    with pytest.raises(ValueError, match=word):
        replay(tmp_path, box, None, s3_client_factory=no_s3, **kw)
    assert not box.calls


def test_replay_refuses_a_missing_weight_mirror(tmp_path) -> None:
    s3, box = _replay_fakes(tmp_path)
    box.model_cache_uri = lambda: ""
    with pytest.raises(RuntimeError, match="EC2_S3_MODEL_CACHE"):
        replay(tmp_path, box, s3)
    assert not box.calls
    del box.model_cache_uri
    assert replay(tmp_path, box, s3).verified


def test_replay_without_a_fake_reaches_the_lifecycle_through_the_provider(
    tmp_path, monkeypatch
) -> None:
    """Every call on the instance is intercepted at the lifecycle.

    A missed one would reach AWS or the network.
    """
    s3, box = _replay_fakes(tmp_path)
    monkeypatch.setattr(ar, "STATE_DIR", tmp_path / "state")

    def fake_serve_model(
        model, spec, heads, list_models, *, capture, max_model_len, force
    ):
        # Unused: the fake box takes the model and the capture settings only.
        del spec, heads, list_models, force
        return box.serve_model(
            model, capture=capture, max_model_len=max_model_len
        )

    fakes = {
        # A box with two GPUs, so that the provider's own ``derive_tp`` gives
        # the fake's two ranks.
        "provision_spot_instance": lambda types: box.provision_spot_instance(
            types
        )
        | {"instance_type": "g7.12xlarge"},
        "serve_model": fake_serve_model,
        "shutdown_instance": lambda wait: box.shutdown_instance(wait=wait),
        "attn_start": box.attn_start,
        "attn_status": box.attn_status,
        "EC2_S3_MODEL_CACHE": "",
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(lifecycle, name, fake)
    with pytest.raises(RuntimeError, match="EC2_S3_MODEL_CACHE is not set"):
        replay(tmp_path, None, s3)
    assert not box.calls
    monkeypatch.setattr(lifecycle, "EC2_S3_MODEL_CACHE", "s3://mirror/hf")
    report = replay(tmp_path, None, s3)
    assert len(report.verified) == 3 and report.tp == box.tp
    assert box.calls == [
        "provision:" + ",".join(ar.INSTANCE_TYPES[GEMMA]),
        f"serve:{GEMMA}:capture=True",
        "shutdown",
    ]


@pytest.mark.parametrize(
    "kw, workers, arrays, mode, version",
    [
        ({}, 8, "all", "mass", 2),  # every job's arrays, unless told to sample
        (
            {"audit_workers": 1, "audit_arrays": "sample", "mode": "summary"},
            1,
            "sample",
            "summary",
            4,
        ),
    ],
)
def test_replay_audits_with_its_own_settings_and_sends_the_mode(
    tmp_path, monkeypatch, kw, workers, arrays, mode, version
) -> None:
    s3, box = _replay_fakes(tmp_path)
    seen, real = {}, ar.audit_captures
    monkeypatch.setattr(
        ar,
        "audit_captures",
        lambda *args, **kwargs: seen.update(kwargs) or real(*args, **kwargs),
    )
    report = replay(tmp_path, box, s3, **kw)
    assert len(report.verified) == 3 and report.plan.mode == mode
    assert (
        seen["workers"],
        seen["arrays"],
        seen["mode"],
        seen["capture_version"],
    ) == (workers, arrays, mode, version)
    assert {line["mode"] for line in box.sent.values()} == {mode}
    assert {
        json.loads(s3.objects[key])["mode"] for key in report.manifests
    } == {mode}


def test_each_run_gets_its_own_instance_tag_and_state_file(
    tmp_path, monkeypatch
) -> None:
    """Two live runs that shared a tag would terminate one box twice.

    Both would reattach to that box.
    """
    monkeypatch.setattr(ar, "STATE_DIR", tmp_path / "state")
    monkeypatch.delenv("EC2_EXPERIMENT_TAG", raising=False)
    write_results(tmp_path)
    provisions = []
    for kw in ({}, {"run_label": "s0-14"}):
        box = CaptureBox(FakeAws())
        replay(tmp_path, box, box.s3, **kw)
        provisions += box.provisions
    tags = [
        f"smolbench-rebuttal-attention-{GEMMA}",
        f"smolbench-rebuttal-attention-{GEMMA}-s0-14",
    ]
    assert provisions == [
        (tag, str(tmp_path / "state" / f".ec2_state--{tag}.json"))
        for tag in tags
    ]
    assert ar.run_tag("a b/c", "x:y") == f"{ar.EC2_TAG}-a-b-c-x-y"
    assert "EC2_EXPERIMENT_TAG" not in os.environ


def _drop_rank(s3: FakeAws, job: attention.Job, rank: int) -> tuple[str, str]:
    for key in attention.rank_keys(job.key, rank):
        del s3.objects[key]
    return attention.rank_keys(job.key, rank)


def test_a_stored_job_missing_a_rank_is_reported_partial_and_not_sent(
    tmp_path, monkeypatch, caplog
) -> None:
    """A job with rank tp-1 missing is skipped forever unless reported.

    Ranks 0..tp-2 are stored.
    """
    jobs, tp = (
        _gemma_jobs(tmp_path),
        ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA].tp_estimate,
    )
    assert tp >= 2
    s3 = FakeAws(
        {
            key: b"{}"
            for job in jobs
            for rank in range(tp)
            for key in attention.rank_keys(job.key, rank)
        }
    )
    gone = _drop_rank(s3, jobs[1], tp - 1)
    box = CaptureBox(s3)
    with caplog.at_level(logging.WARNING):
        report = replay(tmp_path, box, s3)
    assert (
        not box.calls
        and report.partial == [jobs[1].job_id]
        and len(report.skipped_existing) == 3
    )
    assert all(key in caplog.text for key in gone)
    # Without a known tp only rank 0 can be judged.
    monkeypatch.setitem(ar.INSTANCE_TYPES, GEMMA, ())
    del s3.objects[attention.rank_keys(jobs[0].key, 0)[1]]
    report = replay(tmp_path, box, s3, instance_types=("p5.48xlarge",))
    assert (
        not box.calls
        and report.partial == [jobs[0].job_id]
        and "unknown" in caplog.text.lower()
    )


def _two_seeds(root: Path) -> None:
    for seed, intens, noise in (
        (0, ["ab", "abcd"], ["ab" + PAD + "c"]),
        (1, ["abc"], ["xy" + PAD + "z", "q" + PAD]),
    ):
        write_run(root, "intens", intens, seed=seed)
        write_run(root, "noise_intens", noise, seed=seed)


def test_seeds_and_job_ids_select_exactly_those_jobs_everywhere(
    tmp_path: Path,
) -> None:
    both, only = tmp_path / "both", tmp_path / "only"
    _two_seeds(both)
    _two_seeds(only)
    for path in (only / "induction" / GEMMA / "seed=0").iterdir():
        path.unlink()

    def plan(root, **kw):
        return ar.plan_replay(root, [GEMMA], **stubs(), **kw)[GEMMA]

    # Every number equals the plan of a folder that holds seed 1 alone; the
    # order of a list is nothing.
    assert (
        plan(both, seeds=[1]) == plan(only) and plan(both, seeds=[1]).marks == 3
    )
    assert (
        plan(both) == plan(both, seeds=[0, 1]) == plan(both, seeds=[1, 0])
        and plan(both).marks == 6
    )
    ids = [p.job.job_id for p in build_jobs(both)[0]]
    chosen = plan(both, job_ids=[ids[-1], ids[0]])
    assert chosen.jobs == 2 and [
        item["job_id"] for item in chosen.selected
    ] == [ids[0], ids[-1]]
    assert [i for i in ids if i in chosen.summary()] == [ids[0], ids[-1]]
    for kw, word in (
        ({"job_ids": ["s9.intens.nope.q0"]}, "s9.intens.nope.q0"),
        ({"seeds": [True]}, "integers"),
        ({"seeds": [1.5]}, "integers"),
    ):
        with pytest.raises(ValueError, match=word):
            plan(both, **kw)

    s3 = FakeAws()
    for seed in (1, 0):  # after seed 1's run, seed 0 is still unsent
        box, before = CaptureBox(s3), set(s3.objects)
        report = replay(both, box, s3, seeds=[seed])
        assert (
            sorted(report.verified)
            == sorted(box.sent)
            == [i for i in sorted(ids) if i.startswith(f"s{seed}.")]
        )
        new = set(s3.objects) - before
        assert len(new) == 3 * 4 + 2 and all(
            f"seed={seed}/" in key for key in new
        )
    for seeds in ([], [7]):
        box = CaptureBox(FakeAws())
        report = replay(both, box, box.s3, seeds=seeds)
        assert (
            report.plan.runs,
            report.plan.jobs,
            report.plan.total_tokens,
            report.plan.errors,
        ) == (0, 0, 0, [])
        assert not box.calls and not box.s3.puts and not report.verified


def _run_dir(root: Path, arm: str, stamp: str = STAMP_A, seed: int = 0) -> Path:
    return root / "induction" / GEMMA / f"seed={seed}" / f"{arm}--{stamp}"


def _record_status(
    run_dir: Path, idx: int, status: str, name: str = ""
) -> None:
    """Write a manifest that records mark ``idx`` with ``status``."""
    entry = {"job_id": f"s0.x.q{idx}", "mark_index": idx, "status": status}
    (run_dir / f"manifest--{name or idx}.json").write_text(
        json.dumps({"jobs": [entry]})
    )


def _mirror_job(
    run_dir: Path,
    ranks,
    *,
    idx=0,
    status: str | None = "verified",
    local_heads=2,
    pad_scale=1.0,
    with_prompt_entropy=True,
) -> None:
    """Write job ``q<idx>``: one npz per rank, and a manifest.

    There is no manifest if ``status`` is None.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    if status is not None:
        _record_status(run_dir, idx, status)
    shape = (3, 2, local_heads)
    mass = np.zeros((*shape, 4), np.float32)
    mass[..., 1] = (
        np.asarray([[4 / 8], [4 / 9]]) * pad_scale
    )  # at scale 1, the uniform pad mass
    mass[..., 0] = 1 - mass[..., 1]
    classes = np.asarray(
        [2, 0, 1, 1, 1, 1, 0, 3, 3], np.uint8
    )  # 4 pads, query_start 7
    arrays = {
        "mass": mass.astype(np.float16),
        "entropy": np.zeros(shape, np.float16),
        "sink": np.zeros(shape, np.float16),
        "classes": classes,
        "query_start": np.asarray(7, np.int32),
        "layers": np.arange(3, dtype=np.int32),
        "positions": np.asarray([8], np.int32),
    }
    if with_prompt_entropy:
        arrays |= {
            "prompt_entropy": np.full(shape, 0.5, np.float16),
            "sliding_window": np.zeros(3, np.int32),
        }
    for rank in ranks:
        np.savez(run_dir / f"q{idx}.r{rank}.npz", **arrays)


def _constant_job(
    run_dir: Path,
    idx: int,
    rows: int,
    pe_layers,
    ent_layers,
    windows=(0, 0, 0),
    *,
    v1=False,
) -> None:
    """Write a verified two-rank job whose entropies are constant per layer.

    ``prompt_entropy`` is NaN where the layer's window has slid past the prompt,
    as stored.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    _record_status(run_dir, idx, "verified")
    shape = (3, rows, 2)
    pe, ent = (
        np.broadcast_to(np.reshape(v, (3, 1, 1)), shape).astype(np.float16)
        for v in (pe_layers, ent_layers)
    )
    for layer, window in enumerate(windows):
        if window:
            pe[layer, window - 1 :] = np.nan
    mass = np.zeros((*shape, 4), np.float16)
    mass[..., 0] = 1.0
    arrays = {
        "mass": mass,
        "entropy": ent,
        "sink": np.zeros(shape, np.float16),
        "query_start": np.int32(7),
        "classes": np.asarray([0] * 7 + [3] * rows, np.uint8),
        "layers": np.arange(3, dtype=np.int32),
        "positions": np.asarray([6 + rows], np.int32),
        "sliding_window": np.asarray(windows, np.int32),
    }
    for rank in range(2):
        np.savez(
            run_dir / f"q{idx}.r{rank}.npz",
            **arrays,
            **({} if v1 else {"prompt_entropy": pe}),
        )


def _read(root: Path, **kw) -> dict:
    return ar.read_captures(GEMMA, root, config=_MIRROR_CONFIG, **kw)


def test_read_captures_reads_only_jobs_a_manifest_records_as_verified(
    tmp_path, caplog
) -> None:
    run = _run_dir(tmp_path, "intens")
    _mirror_job(run, range(2), status=None)
    _mirror_job(run, range(2), idx=1, status=None, pad_scale=0.0)
    with caplog.at_level(logging.WARNING):
        assert _read(tmp_path) == {}
    assert "skipping 2 job(s)" in caplog.text and str(run) in caplog.text
    _record_status(
        run, 0, "failed: ranks ['1'] of 2 did not report", "2026-11-01"
    )
    _record_status(run, 1, "audit_failed: bad")
    assert _read(tmp_path) == {}
    _record_status(
        run, 0, "verified", "2026-11-18"
    )  # a later fill run completed it
    out = _read(tmp_path)["intens"]
    assert out["jobs"] == 1 and out["skipped_unverified"] == 1
    assert out["ratio_mean"] == pytest.approx(
        1.0, abs=2e-3
    )  # the rejected job, at ratio 0, is absent
    out = _read(tmp_path, require_verified=False)["intens"]
    assert out["jobs"] == 2 and out["skipped_unverified"] == 0


def test_read_captures_weights_every_job_equally_and_labels_its_mean(
    tmp_path,
) -> None:
    """The mean is that of the job means, not the pooled row mean.

    The captures are a long job and a short one.
    """
    run = _run_dir(tmp_path, "intens", seed=7)
    _constant_job(run, 0, 8, [1.0] * 3, [2.0] * 3)
    _constant_job(run, 1, 2, [3.0] * 3, [4.0] * 3)
    out = _read(tmp_path)["intens"]
    for stat, per_job in (
        ("prompt_entropy", [1.0, 3.0]),
        ("entropy", [2.0, 4.0]),
    ):
        mean = sum(per_job) / 2  # pooled over rows: 1.4 and 2.4
        assert (
            out[f"{stat}_per_job"]
            == out[f"{stat}_global_per_job"]
            == pytest.approx(per_job)
        )
        assert (
            out[f"{stat}_mean"]
            == out[f"{stat}_global_mean"]
            == pytest.approx(mean)
            and out[f"{stat}_jobs"] == 2
        )
        assert out[f"{stat}_sd"] == pytest.approx(
            math.sqrt(2.0)
        )  # ddof=1 over the job means
        np.testing.assert_allclose(out[f"{stat}_layer"], [mean] * 3)
        assert math.isnan(out[f"{stat}_window_mean"])  # no sliding-window layer
    assert out["job_labels"] == [f"{run}/q0", f"{run}/q1"] and [
        ar.job_seed(x) for x in out["job_labels"]
    ] == [7, 7]
    # A version-1 job counts for the whole-row entropy only.
    _constant_job(run, 2, 3, [9.0] * 3, [6.0] * 3, v1=True)
    out = _read(tmp_path)["intens"]
    assert (
        out["jobs"],
        out["prompt_entropy_v1_jobs"],
        out["prompt_entropy_jobs"],
        out["entropy_jobs"],
    ) == (3, 1, 2, 3)
    assert out["prompt_entropy_mean"] == pytest.approx(2.0) and out[
        "entropy_mean"
    ] == pytest.approx(4.0)


def test_read_captures_splits_global_and_sliding_window_layers(
    tmp_path,
) -> None:
    # Layer 1 has a window of 4: rows 3 and 4 of 5 see no prompt key (NaN).
    _constant_job(
        _run_dir(tmp_path, "intens"),
        0,
        5,
        [1.0, 4.0, 2.0],
        [2.0, 5.0, 3.0],
        (0, 4, 0),
    )
    out = _read(tmp_path)["intens"]
    # The job's own mean pools its defined values: 20 x 1.0 + 12 x 4.0 +
    # 20 x 2.0 over 52.
    assert out["prompt_entropy_mean"] == pytest.approx(108 / 52) and out[
        "entropy_mean"
    ] == pytest.approx(10 / 3)
    assert (
        out["prompt_entropy_global_mean"],
        out["prompt_entropy_window_mean"],
    ) == pytest.approx((1.5, 4.0))
    assert (
        out["entropy_global_mean"],
        out["entropy_window_mean"],
    ) == pytest.approx((2.5, 5.0))
    np.testing.assert_allclose(out["prompt_entropy_layer"], [1.0, 4.0, 2.0])
    assert out["prompt_entropy_jobs"] == 1 and math.isnan(
        out["prompt_entropy_sd"]
    )  # one job


def test_read_captures_returns_the_per_arm_pad_ratio(tmp_path) -> None:
    _mirror_job(
        _run_dir(tmp_path, "noise_intens"), range(2), with_prompt_entropy=False
    )
    out = ar.read_captures(GEMMA, tmp_path, config=_MIRROR_CONFIG)
    with pytest.raises(ValueError, match="sequence of arm names"):
        ar.read_captures(GEMMA, tmp_path, arms="intens", config=_MIRROR_CONFIG)
    assert set(out) == {"noise_intens"}
    summary = out["noise_intens"]
    assert summary["jobs"] == 1
    assert summary["ratio_layer_head"].shape == (3, 4)
    assert summary["ratio_mean"] == pytest.approx(1.0, abs=2e-3)
    # A version-1 capture: NaN prompt-entropy fields and a count, never an
    # exception.
    assert (
        summary["prompt_entropy_v1_jobs"] == 1
        and summary["prompt_entropy_jobs"] == 0
    )
    assert math.isnan(summary["prompt_entropy_mean"]) and math.isnan(
        summary["prompt_entropy_sd"]
    )
    assert np.isnan(summary["prompt_entropy_layer"]).all()
    assert summary["entropy_mean"] == 0.0 and summary["entropy_jobs"] == 1


def test_read_captures_refuses_a_job_missing_its_top_rank(tmp_path) -> None:
    """Counting heads tells ranks 0..6 of an 8-way job from a tp=7 job.

    Unless heads are counted, those ranks look like a complete tp=7 job.
    """
    _mirror_job(_run_dir(tmp_path, "intens"), range(7), local_heads=1)
    with pytest.raises(ValueError, match="q0"):
        ar.read_captures(
            GEMMA,
            tmp_path,
            config={"num_hidden_layers": 3, "num_attention_heads": 8},
        )


def test_read_captures_reads_only_the_earliest_run_per_seed_and_arm(
    tmp_path,
) -> None:
    _mirror_job(_run_dir(tmp_path, "noise_intens"), range(2))  # ratio 1
    _mirror_job(
        _run_dir(tmp_path, "noise_intens", STAMP_B), range(2), pad_scale=0.0
    )  # later: ratio 0
    _mirror_job(_run_dir(tmp_path, "noise_intens", STAMP_B, seed=1), range(2))
    out = ar.read_captures(GEMMA, tmp_path, config=_MIRROR_CONFIG)
    assert (
        out["noise_intens"]["jobs"] == 2
    )  # seed 0's earliest run + seed 1's only run
    assert out["noise_intens"]["ratio_mean"] == pytest.approx(1.0, abs=2e-3)


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def _bucket_of(
    tmp_path: Path, *models: str
) -> tuple[FakeAws, dict[str, bytes]]:
    """A bucket holding one verified two-rank capture per model.

    Returned with it: those files by relative path.
    """
    source = tmp_path / "source"
    for model in models:
        run_dir = (
            source / "induction" / model / "seed=0" / f"noise_intens--{STAMP_A}"
        )
        _mirror_job(run_dir, [0, 1])
        for rank in (0, 1):
            (run_dir / f"q0.r{rank}.json").write_text(
                json.dumps({"rank": rank})
            )
    files = _files(source)
    return (
        FakeAws({f"{S3_PREFIX}/{name}": body for name, body in files.items()}),
        files,
    )


def _pull(s3: FakeAws, mirror: Path, models=(GEMMA,), uri: str = S3_URI) -> int:
    return ar.pull_captures(uri, mirror, models, s3_client_factory=lambda: s3)


def test_pull_captures_mirrors_what_read_captures_reads_and_only_reads_bucket(
    tmp_path: Path,
) -> None:
    s3, source = _bucket_of(tmp_path, GEMMA, NEMO)
    run = f"induction/{GEMMA}/seed=0/noise_intens--{STAMP_A}"
    for stray in (
        "_probe/q0.r0.npz",
        f"induction/{GEMMA}/_probe/q0.r0.npz",
        f"{run}/notes.txt",
        f"induction/{GEMMA}/seed=0/q0.r0.npz",
    ):
        s3.objects[f"{S3_PREFIX}/{stray}"] = b"x"
    before, mirror, s3.page_size = dict(s3.objects), tmp_path / "mirror", 2
    mine = {name: body for name, body in source.items() if GEMMA in name}
    assert (
        _pull(s3, mirror) == 5 == len(mine)
    )  # 2 ranks x (npz, json) + one manifest
    assert (
        _files(mirror) == mine and len(s3.sent("list_objects_v2")) == 4
    )  # 7 keys below the model
    assert _read(mirror)["noise_intens"]["jobs"] == 1
    # A second pull fetches nothing; a truncated file is replaced; a same-size
    # one is kept.
    s3.calls.clear()
    assert _pull(s3, mirror) == 0 and not s3.sent("get_object")
    victim, bystander = mirror / run / "q0.r1.npz", mirror / run / "q0.r0.npz"
    victim.write_bytes(victim.read_bytes()[:10])
    bystander.write_bytes(b"\0" * bystander.stat().st_size)
    assert _pull(s3, mirror) == 1
    assert _files(mirror) == mine | {
        f"{run}/q0.r0.npz": bystander.read_bytes()
    } and not any(bystander.read_bytes())
    # models=None pulls every model found.
    assert (
        _pull(s3, tmp_path / "all", None) == 10
        and _files(tmp_path / "all") == source
    )
    assert {name for name, _ in s3.calls} == {
        "list_objects_v2",
        "get_object",
    } and s3.objects == before
    for uri in ("bucket/prefix", "s3://"):
        with pytest.raises(ValueError):
            _pull(s3, tmp_path, uri=uri)
    for model in ("", "..", "a/b"):
        with pytest.raises(ValueError, match="model name"):
            _pull(s3, tmp_path, [model])


def test_pull_captures_never_leaves_a_partial_file_under_a_final_name(
    tmp_path: Path, monkeypatch
) -> None:
    s3, _ = _bucket_of(tmp_path, GEMMA)
    get = s3.get_object

    def dies(**kw):
        if kw["Key"].endswith("q0.r1.npz"):
            return {
                "Body": SimpleNamespace(
                    read=raiser(ConnectionError("connection reset"))
                )
            }
        return get(**kw)

    monkeypatch.setattr(s3, "get_object", dies)
    with pytest.raises(ConnectionError):
        _pull(s3, tmp_path / "mirror")
    left = list(_files(tmp_path / "mirror"))
    assert left and not any(
        name.endswith((".part", "q0.r1.npz")) for name in left
    )


def _gemma_jobs(tmp_path: Path) -> list[attention.Job]:
    write_results(tmp_path)
    planned, errors = build_jobs(tmp_path)
    assert not errors
    return [p.job for p in planned]


def _stored(tmp_path: Path) -> tuple[FakeAws, list[attention.Job]]:
    """Three captures stored with no manifest.

    The store is as after a run whose audit never happened.
    """
    s3, jobs = FakeAws(), _gemma_jobs(tmp_path)
    for job in jobs:
        store_capture(s3, job)
    return s3, jobs


def test_a_job_over_the_capture_context_is_recorded_as_excluded_and_never_sent(
    tmp_path,
) -> None:
    shortest = _gemma_jobs(tmp_path)[0].n_tokens
    s3 = FakeAws()
    box = CaptureBox(s3)
    report = replay(tmp_path, box, s3, capture_max_model_len=shortest)
    assert len(report.verified) == 1 and report.over_context
    assert not set(report.over_context) & set(box.sent)
    statuses = [
        e["status"]
        for k in report.manifests
        for e in json.loads(s3.objects[k])["jobs"]
    ]
    assert sorted(statuses) == ["excluded_over_context", "verified"]


def _with_cell(cell: tuple[int, int, int], value: float):
    """An edit of one ``[layer, row, head]`` cell."""

    def edit(a):
        a[cell] = value
        return a

    return edit


@pytest.mark.parametrize(
    "meta_over, word",
    [
        ({1: {"rank": 0}}, "meta rank"),
        ({1: {"tp": 4}}, "meta tp"),
        ({0: {"model": "nemotron-3-super-120b-a12b"}}, "meta model"),
        ({0: {"job_id": "s0.intens.other.q9"}}, "meta job_id"),
        ({0: {"layers": [0, 1, 2], "rows_shape": [3, None, 2, 4]}}, "layer"),
        ({0: {"num_heads_local": 4}}, "num_heads_local"),
    ],
)
def test_the_audit_checks_every_meta_against_the_job_and_the_config(
    tmp_path, meta_over, word
) -> None:
    s3, jobs = _stored(tmp_path)
    # never downloaded by the array sample, so the meta checks must still cover
    # it
    victim = jobs[1]
    for rank, over in meta_over.items():
        if "rows_shape" in over:
            over = over | {
                "rows_shape": [
                    3,
                    victim.n_tokens - int(victim.query_start),
                    2,
                    4,
                ]
            }
        set_meta(s3, victim, rank, **over)
    result = audit(s3, jobs, arrays="sample")
    assert (
        result[victim.job_id] and word in result[victim.job_id].lower()
    ), result
    assert result[jobs[0].job_id] is None and result[jobs[2].job_id] is None


def test_arrays_all_checks_every_job_and_rejects_identical_rank_mass(
    tmp_path,
) -> None:
    s3, jobs = _stored(tmp_path)
    victim = jobs[1]  # second job of the intens run: outside the default sample

    def read_npz() -> set[str]:
        return {
            c["Key"] for c in s3.sent("get_object") if c["Key"].endswith(".npz")
        }

    store_edited(s3, victim, entropy=_with_cell((0, -1, 0), 40.0))
    assert (
        audit(s3, jobs, arrays="sample")[victim.job_id] is None
    )  # the sample never looked at its arrays
    assert attention.rank_keys(victim.key, 0)[0] not in read_npz()
    s3.calls.clear()
    full = audit(s3, jobs)
    assert full[victim.job_id] and "entropy" in full[victim.job_id].lower()
    assert read_npz() == {
        attention.rank_keys(j.key, r)[0] for j in jobs for r in range(2)
    }

    store_capture(s3, victim)
    s3.objects[attention.rank_keys(victim.key, 1)[0]] = s3.objects[
        attention.rank_keys(victim.key, 0)[0]
    ]
    result = audit(s3, jobs)
    assert (
        result[victim.job_id]
        and "rank 1 duplicates rank 0" in result[victim.job_id]
    ), result
    assert result[jobs[0].job_id] is None and result[jobs[2].job_id] is None
    store_edited(s3, victim, classes=lambda a: a[::-1])
    assert "classes differ" in audit(s3, jobs)[victim.job_id]


def test_the_audit_rejects_prompt_entropy_that_is_nan_or_out_of_range(
    tmp_path,
) -> None:
    job, s3 = _gemma_jobs(tmp_path)[0], FakeAws()
    # Row i = w - 2 still sees key query_start - 1: NaN there is wrong even if
    # the window is 2.
    cap = job_capture(job, layers=((2, False), (0, False)))
    assert (
        np.isnan(cap["prompt_entropy"][0, 1:]).all()
        and not np.isnan(cap["prompt_entropy"][0, 0]).any()
    )
    store_capture(s3, job, cap)
    assert audit(s3, [job])[job.job_id] is None
    store_edited(s3, job, cap, prompt_entropy=_with_cell((0, 0, 0), np.nan))
    reason = audit(s3, [job])[job.job_id]
    assert reason and "prompt_entropy" in reason and "row 0" in reason, reason
    for value, word in (
        (math.log(int(job.query_start)) + 0.2, "above"),
        (-0.05, "below"),
        (np.inf, "inf"),
    ):
        store_edited(s3, job, prompt_entropy=_with_cell((1, 0, 1), value))
        reason = audit(s3, [job])[job.job_id]
        assert (
            reason and "prompt_entropy" in reason and word in reason.lower()
        ), reason
    for array_edit, word in (
        (None, "no prompt_entropy"),
        (lambda a: a[:, :, :1], "shape"),
    ):
        store_edited(s3, job, cap, prompt_entropy=array_edit)
        assert word in audit(s3, [job])[job.job_id]
    store_capture(s3, job, cap)
    set_meta(s3, job, 0, rows_shape=[2, 1, 2, 4])
    assert "rows_shape" in audit(s3, [job])[job.job_id]
    with pytest.raises(ValueError, match="arrays must be"):
        audit(s3, [job], arrays="some")
    s3.get_object = raiser(EndpointConnectionError(endpoint_url="https://s3"))
    with pytest.raises(
        EndpointConnectionError
    ):  # an unreadable store is no verdict on the capture
        audit(s3, [job])


def _uniform(job: attention.Job) -> dict:
    """A capture whose first two heads attend uniformly.

    Every entropy sits exactly on its ceiling.
    """
    return job_capture(
        job, scale=(0.0, 0.0, 1.0, 1.0), layers=((0, False), (0, False))
    )


@pytest.mark.parametrize(
    "cap_kw, edits, word",
    [
        (
            {},
            {
                "mass": lambda a: a * 0 + [1.5, -0.5, 0, 0],
                "sink": lambda a: a * 0,
            },
            "mass minimum",
        ),  # sums to 1
        (
            {"layers": ((2, False), (0, False))},
            {"prompt_entropy": _with_cell((0, 1, 1), 0.25)},
            "row 1",
        ),  # no key seen
        (
            {"layers": ((2, False), (0, False))},
            {"mass": _with_cell((0, 1, 0, 0), 1e-4)},
            "prompt_entropy",
        ),  # NaN, mass > 0
        (
            {},
            {"prompt_entropy": _with_cell((1, -1, 0), np.nan)},
            "nan",
        ),  # a global layer always sees the prompt
    ],
)
def test_the_mass_audit_rejects_a_value_the_geometry_forbids(
    tmp_path, cap_kw, edits, word
) -> None:
    job, s3 = _gemma_jobs(tmp_path)[0], FakeAws()
    cap = job_capture(job, **cap_kw)
    store_capture(s3, job, cap)
    assert audit(s3, [job]) == {job.job_id: None}
    store_edited(s3, job, cap, **edits)
    reason = audit(s3, [job])[job.job_id]
    assert (
        reason
        and word in reason.lower()
        and ("mass" in word or "prompt_entropy" in reason)
    ), reason


def test_the_mass_audit_accepts_the_extremes_and_an_old_version(
    tmp_path,
) -> None:
    job, s3 = _gemma_jobs(tmp_path)[0], FakeAws()
    q, uniform, drowned = (
        int(job.query_start),
        _uniform(job),
        job_capture(job, boost=20.0),
    )
    assert uniform["prompt_entropy"].max() == pytest.approx(
        math.log(q), abs=2e-3
    )
    # Some rows' prompt mass underflows float16 to 0 while its entropy stays
    # well defined.
    assert (drowned["mass"][..., :3].sum(-1) == 0).any() and np.isfinite(
        drowned["prompt_entropy"]
    ).all()
    for cap in (
        uniform,
        drowned,
        job_capture(job, scale=25.0),
    ):  # the last: one key holds nearly every row
        store_capture(s3, job, cap)
        assert audit(s3, [job]) == {job.job_id: None}
    # Row i attends query_start + i + 1 keys, so its entropy is at most the log
    # of that.
    store_edited(
        s3, job, uniform, entropy=_with_cell((1, 0, 1), math.log(q + 2) + 0.2)
    )
    assert "entropy" in audit(s3, [job])[job.job_id]
    # Version 1 has no prompt entropy: valid unless version 2 is required.
    store_edited(s3, job, version=1, prompt_entropy=None)
    assert audit(s3, [job]) == {job.job_id: None}
    assert "capture_version" in audit(s3, [job], capture_version=2)[job.job_id]


def test_the_mass_audit_refuses_prompt_entropy_under_a_version_1_meta(
    tmp_path,
) -> None:
    job, s3 = _gemma_jobs(tmp_path)[0], FakeAws()
    store_capture(s3, job, version=1)
    assert audit(s3, [job])[job.job_id].startswith(
        "rank 0: npz holds prompt_entropy but the meta names"
    )


def _mixed_store(tmp_path: Path) -> tuple[FakeAws, list[attention.Job]]:
    """Six stored jobs over two seeds, two of them bad.

    One has a bad meta, one has a bad array outside the sample.
    """
    _two_seeds(tmp_path)
    s3, jobs = FakeAws(), [p.job for p in build_jobs(tmp_path)[0]]
    for job in jobs:
        store_capture(s3, job)
    # Written here: ``rank`` is also the name of a parameter of ``set_meta``.
    meta_key = attention.rank_keys(jobs[1].key, 1)[1]
    meta = json.loads(s3.objects[meta_key]) | {"rank": 0}
    s3.objects[meta_key] = json.dumps(meta).encode()
    store_edited(
        s3,
        jobs[5],
        mass=lambda a: a * 0 + [1.5, -0.5, 0, 0],
        sink=lambda a: a * 0,
    )
    return s3, jobs


@pytest.mark.parametrize("arrays", ["all", "sample"])
def test_a_threaded_audit_gives_the_sequential_result_on_a_client_per_thread(
    tmp_path, arrays
) -> None:
    s3, jobs = _mixed_store(tmp_path)
    runs = []

    def new_client(clients):
        clients.append(FakeAws(s3.objects))
        return clients[-1]

    for workers in (1, 4):
        clients: list[FakeAws] = []
        verdicts = audit(
            s3,
            jobs,
            arrays=arrays,
            factory=functools.partial(new_client, clients),
            workers=workers,
        )
        assert 1 <= len(clients) <= workers and all(c.calls for c in clients)
        runs.append(
            (
                list(verdicts.items()),
                sorted(c["Key"] for x in clients for c in x.sent("get_object")),
            )
        )
    assert runs[0] == runs[1], "the same verdicts, order and downloads"
    bad = {jobs[1].job_id} | ({jobs[5].job_id} if arrays == "all" else set())
    assert {job_id for job_id, reason in runs[0][0] if reason} == bad and [
        j for j, _ in runs[0][0]
    ] == [job.job_id for job in jobs]
    for workers in (0, -1, True, 2.0):
        with pytest.raises(ValueError, match="workers"):
            audit(s3, jobs, workers=workers)
    with pytest.raises(
        RuntimeError, match="credentials expired"
    ):  # no verdict on any job
        audit(
            s3,
            jobs,
            factory=raiser(RuntimeError("credentials expired")),
            workers=3,
        )


@pytest.mark.parametrize(
    "code, access",
    [
        ("ExpiredToken", True),
        ("AccessDenied", True),
        ("SlowDown", True),
        ("NoSuchKey", False),
    ],
)
def test_an_unreadable_store_stops_the_audit_instead_of_failing_the_capture(
    tmp_path, monkeypatch, code, access
) -> None:
    """An expired session must not be written as audit_failed.

    The manifest it would be written into is append-only.
    """
    s3, jobs = _stored(tmp_path)
    get = s3.get_object

    def get_object(**kw):
        if kw["Key"].startswith(jobs[1].key.removesuffix("npz")):
            raise client_error(code, "GetObject")
        return get(**kw)

    monkeypatch.setattr(s3, "get_object", get_object)
    if access:
        with pytest.raises(ClientError, match=code):
            audit(s3, jobs)
    else:
        result = audit(s3, jobs)
        assert (
            "audit raised ClientError" in result[jobs[1].job_id]
            and result[jobs[0].job_id] is None
        )


# (window, has_sink) per layer; windows 6 and 10 are below the first Gemma
# job's query_start.
_SYNTH_LAYERS = ((0, False), (6, False), (0, True), (10, True))
_IS_GLOBAL = np.asarray([window == 0 for window, _ in _SYNTH_LAYERS])[
    :, None, None
]
_CORRUPTIONS = {  # each keeps the shape, the NaN pattern and the global ceiling
    "halved": lambda pe: pe * 0.5,
    "shuffled_across_heads": lambda pe: pe[:, :, ::-1],
    "constant_on_global_layers": lambda pe: np.where(_IS_GLOBAL, 1.0, pe),
    "constant_everywhere": lambda pe: np.where(
        np.isnan(pe), np.nan, 1.0
    ),  # hits a window ceiling first
}


@pytest.mark.parametrize("boost", [0.0, 3.0])
@pytest.mark.parametrize("name", sorted(_CORRUPTIONS))
def test_the_audit_rejects_a_well_formed_but_wrong_prompt_entropy(
    tmp_path, name, boost
) -> None:
    job = _gemma_jobs(tmp_path)[0]
    edit = _CORRUPTIONS[name]
    for seed in range(4):
        # Heads alternate between flat and peaked rows, so that they differ
        # clearly.
        cap = job_capture(
            job, seed, layers=_SYNTH_LAYERS, boost=boost, scale=(0.3, 4.0)
        )
        s3 = FakeAws()
        store_edited(
            s3,
            job,
            cap,
            prompt_entropy=lambda pe: edit(pe.astype(np.float64)).astype(
                np.float16
            ),
        )
        reason = audit(s3, [job], layers=len(_SYNTH_LAYERS))[job.job_id]
        assert reason and "prompt_entropy" in reason and "(layer " in reason, (
            name,
            seed,
            reason,
        )
        if name != "constant_everywhere":
            assert "chain-rule" in reason and (
                " above " in reason or " below " in reason
            ), reason


def _audit_edited_prompt_entropy(
    job: attention.Job, cap: dict, edit
) -> str | None:
    """The verdict on ``cap`` after ``edit(rank, float64 prompt_entropy)``."""
    s3 = FakeAws()
    store_capture(
        s3,
        job,
        cap,
        corrupt=lambda rank, blob: edit_npz(
            blob,
            prompt_entropy=lambda pe: edit(rank, pe.astype(np.float64)).astype(
                np.float16
            ),
        ),
    )
    return audit(s3, [job], layers=len(_SYNTH_LAYERS))[job.job_id]


def test_a_prompt_entropy_failure_names_the_rule_the_side_and_the_cell(
    tmp_path,
) -> None:
    job = _gemma_jobs(tmp_path)[0]
    log_q = math.log(int(job.query_start))
    cap = job_capture(job, 0, layers=_SYNTH_LAYERS, scale=(0.3, 4.0))
    assert _audit_edited_prompt_entropy(job, cap, lambda _r, pe: pe) is None
    # Head 1 is the peaked one: doubled on a global layer it stays in range and
    # is too large.
    for edit, side in (
        (lambda _r, pe: pe * 0.5, "below"),
        (
            lambda _r, pe: np.where(
                np.arange(8).reshape(4, 1, 2) == 1,
                np.minimum(pe * 2, log_q),
                pe,
            ),
            "above",
        ),
    ):
        reason = _audit_edited_prompt_entropy(job, cap, edit)
        assert reason and f"is {side} the bound" in reason, (side, reason)
        assert re.search(r"\(layer \d+, row \d+, head \d+\)", reason), reason
        assert (
            "m * prompt_entropy = " in reason
            and "derived from entropy" in reason
        ), reason
    # Layer 1 has window 6: row 0 sees at most 5 prompt keys, so its ceiling is
    # ln(5), not ln(q).
    assert math.log(5) + 0.5 < log_q
    row0 = np.zeros((4, job.n_tokens - int(job.query_start), 2), bool)
    row0[1, 0] = True
    reason = _audit_edited_prompt_entropy(
        job, cap, lambda _r, pe: np.where(row0, math.log(5) + 0.5, pe)
    )
    assert (
        reason and "above the ceiling" in reason and "window 6" in reason
    ), reason
    assert "(layer 1, row 0, head 0)" in reason, reason
    # The whole-row entropy copied into a global layer: caught where responses
    # hold much of the mass.
    for seed in range(4):
        cap = job_capture(
            job, seed, layers=_SYNTH_LAYERS, scale=(0.3, 4.0), boost=3.0
        )
        assert _audit_edited_prompt_entropy(job, cap, lambda _r, pe: pe) is None
        reason = _audit_edited_prompt_entropy(
            job,
            cap,
            lambda rank, pe, cap=cap: np.concatenate(
                [cap["entropy"][:1, :, 2 * rank : 2 * rank + 2], pe[1:]]
            ),
        )
        assert reason and "chain-rule" in reason and "layer 0" in reason, (
            seed,
            reason,
        )


def _ci_stats(values, seeds):
    return {
        "prompt_entropy_per_job": list(values),
        "prompt_entropy_global_per_job": list(values),
        "job_labels": [
            f"/m/deduction/horn/x/m64/lem/s{s}.rep{i}"
            for i, s in enumerate(seeds)
        ],
    }


def test_entropy_ci_resamples_seeds_not_responses() -> None:
    """A draw of whole seeds has mean 0, 0.5 or 1.

    The data are two seeds of 100 responses, all 0 and all 1.
    """
    stats = _ci_stats([0.0] * 100 + [1.0] * 100, [1] * 100 + [2] * 100)
    # Resampling the 200 responses would give about [0.43, 0.57].
    assert ar.entropy_ci(stats, n_boot=2000) == (0.5, 0.0, 1.0, 200, 2)


def test_entropy_ci_is_reproducible_weights_responses_refuses_bad_arguments():
    stats = _ci_stats([1.0, 1.0, 1.0, 4.0, float("nan")], [1, 1, 1, 2, 3])
    first, again = ar.entropy_ci(stats, n_boot=500), ar.entropy_ci(
        stats, n_boot=500
    )
    assert first == again
    mean, lower, upper, n, n_seeds = first
    # The mean over the four defined responses, not over the two seed means
    # (2.5).
    assert mean == pytest.approx(1.75) and (n, n_seeds) == (4, 2)
    assert 1.0 <= lower <= mean <= upper <= 4.0
    assert all(
        math.isnan(v) for v in ar.entropy_ci(_ci_stats([float("nan")], [1]))[:3]
    )
    assert (
        ar.job_seed(f"/m/induction/{GEMMA}/seed=12/extens--{STAMP_A}/q3") == 12
    )
    assert ar.job_seed(f"/m/deduction/horn/{GEMMA}/m64/tjunk/s187.rep2") == 187
    with pytest.raises(ValueError, match="no seed"):
        ar.job_seed("/m/somewhere/q3")
    identical = _ci_stats([2.5] * 6, [1, 1, 2, 2, 3, 3])
    assert ar.entropy_ci(identical, layers="global", n_boot=200)[:3] == (
        2.5,
        2.5,
        2.5,
    )
    for bad in (
        {"stat": "mass"},
        {"layers": "window"},
        {"n_boot": 0},
        {"level": 1.0},
    ):
        with pytest.raises(ValueError):
            ar.entropy_ci(identical, **bad)


def test_write_manifest_maps_s3_precondition_failed_to_file_exists(
    monkeypatch,
) -> None:
    """The key appeared between the listing and the put: S3 answers 412."""
    s3 = FakeAws({"p/run/manifest--fixed.json": b"{}"})
    monkeypatch.setattr(ar, "format_run_ts", lambda _now: "fixed")
    monkeypatch.setattr(
        s3, "list_objects_v2", lambda **_: {"Contents": []}
    )  # blind to the racing writer
    with pytest.raises(FileExistsError):
        ar.write_manifest(s3, "b", "p/run/", {"jobs": []})
    listed = FakeAws(dict(s3.objects))
    with pytest.raises(
        FileExistsError
    ):  # the listing shows the key: refused before any put
        ar.write_manifest(listed, "b", "p/run/", {"jobs": []})
    assert not listed.puts
    fresh = FakeAws()
    assert (
        ar.write_manifest(fresh, "b", "p/other/", {"jobs": []})
        == "p/other/manifest--fixed.json"
    )
    assert fresh.sent("put_object")[0]["IfNoneMatch"] == "*"
    denied = FakeAws()
    monkeypatch.setattr(
        denied, "put_object", raiser(client_error("AccessDenied", "PutObject"))
    )
    with pytest.raises(
        ClientError
    ):  # any other S3 error still surfaces unchanged
        ar.write_manifest(denied, "b", "p/run/", {"jobs": []})


def test_write_manifest_refuses_a_value_json_cannot_encode() -> None:
    s3 = FakeAws()
    with pytest.raises(TypeError, match="float32 is not JSON serializable"):
        ar.write_manifest(
            s3, "b", "p/run/", {"jobs": [{"gate_max_rel": np.float32(0.01)}]}
        )
    assert not s3.puts


@pytest.mark.parametrize(
    "box_kw, error, calls",
    [
        ({"attn_exc": KeyboardInterrupt()}, KeyboardInterrupt, 3),
        ({"attn_exc": RuntimeError("box unreachable")}, RuntimeError, 3),
        # A spot request can land a box and then fail, so termination runs for
        # provisioning too.
        (
            {"provision_exc": RuntimeError("spot request failed after launch")},
            RuntimeError,
            2,
        ),
    ],
)
def test_box_is_shut_down_once_however_capture_ends_and_nothing_is_audited(
    tmp_path, monkeypatch, box_kw, error, calls
) -> None:
    s3, box = _replay_fakes(tmp_path, **box_kw)
    monkeypatch.setattr(
        ar, "audit_captures", raiser(AssertionError("audited a failed capture"))
    )
    with pytest.raises(error) as caught:
        replay(tmp_path, box, s3)
    assert caught.value in box_kw.values()
    assert (
        box.calls[-1] == "shutdown"
        and box.calls.count("shutdown") == 1
        and len(box.calls) == calls
    )
    assert not any("manifest--" in key for key in s3.objects)


def test_an_interrupt_inside_shutdown_still_terminates_the_box(
    tmp_path,
) -> None:
    """The termination is tried again after Ctrl-C in the graceful shutdown.

    Ctrl-C during the graceful shutdown escapes before the termination. The
    retry skips the termination waiter and ignores SIGINT, so a second Ctrl-C
    cannot cut it short; the interrupt is raised afterwards.
    """
    s3, box = _replay_fakes(
        tmp_path, shutdown_script=[KeyboardInterrupt(), None]
    )
    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        replay(tmp_path, box, s3)
    assert box.shutdowns == [
        {"wait": True, "sigint": before},
        {"wait": False, "sigint": signal.SIG_IGN},
    ]
    assert signal.getsignal(signal.SIGINT) == before
    assert not any(
        "manifest--" in key for key in s3.objects
    )  # an interrupt skips the audit


def test_box_is_shut_down_before_audit_reads_s3_and_before_manifests(
    tmp_path, monkeypatch
) -> None:
    """The box must not idle and bill during the audit.

    The audit downloads every array.
    """
    s3, box = _replay_fakes(tmp_path)
    s3.calls = events = box.calls = (
        []
    )  # one log: the box appends strings, S3 (operation, arguments)
    real = ar.audit_captures
    monkeypatch.setattr(
        ar,
        "audit_captures",
        lambda *a, **kw: events.append("audit") or real(*a, **kw),
    )
    report = replay(tmp_path, box, s3)
    assert events.count("shutdown") == events.count("audit") == 1
    shut, audited = events.index("shutdown"), events.index("audit")
    assert shut < audited and not [
        e for e in events[shut:audited] if isinstance(e, tuple)
    ]
    # Every array (3 jobs x 2 ranks) is read, and the manifests are written,
    # after the audit began.
    reads = [
        e[1]["Key"]
        for e in events[audited:]
        if e[0] == "get_object" and e[1]["Key"].endswith(".npz")
    ]
    assert len(reads) == 6 and len(report.verified) == 3
    puts = [
        i
        for i, e in enumerate(events)
        if e[0] == "put_object" and "manifest--" in e[1]["Key"]
    ]
    assert len(puts) == 2 and min(puts) > audited


def test_a_shutdown_failure_is_raised_after_the_audit_with_the_whole_report(
    tmp_path,
) -> None:
    s3, box = _replay_fakes(tmp_path, shutdown_script=_DENIED)
    with pytest.raises(
        ar.ShutdownFailed, match="TerminateInstances denied"
    ) as caught:
        replay(tmp_path, box, s3)
    report = caught.value.report
    assert (
        len(report.verified) == 3
        and not report.failed
        and not report.audit_failures
    )
    assert len(report.manifests) == 2 and all(
        key in s3.objects for key in report.manifests
    )
    assert (
        report.manifest_error is None and report.instance_type == "p5.48xlarge"
    )
    assert (
        isinstance(caught.value.__cause__, RuntimeError)
        and box.calls.count("shutdown") == 1
    )


def test_a_manifest_failure_keeps_the_report_and_the_manifests_written(
    tmp_path, monkeypatch
) -> None:
    s3, box = _replay_fakes(tmp_path)
    real, written = ar.write_manifest, []

    def flaky_write(*args):
        if written:
            raise OSError("manifest PUT denied")
        written.append(real(*args))
        return written[0]

    monkeypatch.setattr(ar, "write_manifest", flaky_write)
    report = replay(tmp_path, box, s3)
    assert (
        len(report.verified) == 3
        and report.manifests == written
        and box.calls[-1] == "shutdown"
    )
    assert (
        report.manifest_error and "manifest PUT denied" in report.manifest_error
    )


def test_failed_retry_after_interrupt_is_logged_and_interrupt_propagates(
    tmp_path, caplog
) -> None:
    script = [KeyboardInterrupt(), RuntimeError("terminate failed")]
    s3, box = _replay_fakes(tmp_path, shutdown_script=script)
    with caplog.at_level(logging.ERROR), pytest.raises(KeyboardInterrupt):
        replay(tmp_path, box, s3)
    assert box.calls.count("shutdown") == 2
    assert "terminate failed" in caplog.text


def test_an_audit_failure_does_not_hide_a_failed_shutdown(
    tmp_path, monkeypatch, caplog
) -> None:
    s3, box = _replay_fakes(tmp_path, shutdown_script=_DENIED)

    def broken_audit(*args, **kwargs):
        del args, kwargs  # Unused: the signature takes any audit_captures call.
        box.calls.append("audit")
        raise OSError("audit read failed")

    monkeypatch.setattr(ar, "audit_captures", broken_audit)
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(ar.ShutdownFailed) as caught,
    ):
        replay(tmp_path, box, s3)
    assert (
        "TerminateInstances denied" in str(caught.value)
        and caught.value.report.model == GEMMA
    )
    # Both failures are logged: the shutdown at once, the audit when it raised.
    assert (
        "TerminateInstances denied" in caplog.text
        and "audit read failed" in caplog.text
    )
    assert box.calls.index("shutdown") < box.calls.index("audit")
    clean = CaptureBox(FakeAws())
    with pytest.raises(
        OSError, match="audit read failed"
    ):  # raised as it is when the box is down
        replay(tmp_path, clean, clean.s3)
    assert clean.calls[-1] == "shutdown"


def test_a_manifest_failure_does_not_hide_a_failed_shutdown(
    tmp_path, monkeypatch
) -> None:
    s3, box = _replay_fakes(tmp_path, shutdown_script=_DENIED)
    monkeypatch.setattr(ar, "write_manifest", raiser(OSError("PUT denied")))
    with pytest.raises(ar.ShutdownFailed) as caught:
        replay(tmp_path, box, s3)
    report = caught.value.report
    assert "PUT denied" in report.manifest_error and len(report.verified) == 3


def test_a_capture_error_stays_the_raised_error_when_the_shutdown_also_fails(
    tmp_path, caplog
) -> None:
    s3, box = _replay_fakes(
        tmp_path,
        attn_exc=RuntimeError("box unreachable"),
        shutdown_script=_DENIED,
    )
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="box unreachable"),
    ):
        replay(tmp_path, box, s3)
    assert "TerminateInstances denied" in caplog.text


def test_the_default_s3_client_signs_the_no_overwrite_condition(
    monkeypatch,
) -> None:
    """SigV2, boto3's default for presigning S3, drops IfNoneMatch.

    boto3 presigns S3 with SigV2 unless told otherwise.
    """
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, "/dev/null")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x" * 40)
    url = objects.presign_put(
        ar._default_s3_factory(),
        ar.BUCKET,
        "bedrock-trio/attention/induction/m/seed=0/intens--t/q0.r0.npz",
        "application/octet-stream",
        60,
    )
    signed = (
        parse_qs(urlsplit(url).query)
        .get("X-Amz-SignedHeaders", [""])[0]
        .split(";")
    )
    assert "if-none-match" in signed, url


# the intens rules; related_intens adds more before the question
RULES = "Every 2 positions write ab.\n"
QUESTION = "\nQuestion: next?"
GOOD = RULES + "Every 4 positions write mk.\n  \t" + QUESTION


def test_related_intens_pad_is_the_added_lines_and_trailing_whitespace(
    tmp_path: Path,
) -> None:
    added = "Every 4 positions write mk.\n" * 3
    questions = (QUESTION, "\nQuestion: and then?")
    write_run(tmp_path, "intens", [RULES + q for q in questions], model=DSV31)
    write_run(
        tmp_path,
        "related_intens",
        [RULES + added + "  \t" + q for q in questions],
        model=DSV31,
    )
    write_run(tmp_path, "noise_intens", ["ab" + PAD + "c"], model=DSV31)

    def jobs(tok=None):
        planned, errors = build_jobs(tmp_path, model=DSV31, tok=tok)
        assert errors == []
        return {(p.run.arm, p.mark_index): p for p in planned}

    planned, lo, hi = jobs(), len(RULES), len(RULES + added + "  \t")
    for idx, question in enumerate(questions):
        item, query = (
            planned[("related_intens", idx)],
            RULES + added + "  \t" + question,
        )
        # One token per character after two template tokens. Class 1 is the pad
        # and nothing else; outside it, whitespace is 2 and every visible
        # character 0.
        assert list(item.job.classes[2 : 2 + len(query)]) == [
            1 if lo <= i < hi else 2 if ch.isspace() else 0
            for i, ch in enumerate(query)
        ]
        assert (
            f"pad span by construction: {hi - lo} tokens class 1, "
            "0 straddle an edge of the span"
        ) in item.notes
    assert planned[("noise_intens", 0)].job.classes.count(1) == len(PAD)
    assert 1 not in planned[("intens", 0)].job.classes
    # "\t" and the question's newline as one token: it crosses the pad's end, so
    # it is class 2 and counted.
    item = jobs(CharTokenizer(DS_SPECIALS + ("\t\n",)))[("related_intens", 0)]
    assert item.job.classes[2 + lo : 3 + hi - 1] == (1,) * (hi - lo - 1) + (2,)
    assert (
        f"pad span by construction: {hi - lo - 1} tokens class 1, "
        "1 straddle an edge of the span"
    ) in item.notes


def test_a_related_intens_mark_pairs_with_its_own_seed_and_question(
    tmp_path: Path,
) -> None:
    other = "Every 9 positions write zz.\n"
    # Seed 0: question 1 of intens has other rules than the related mark. Seed
    # 1: other rules in both.
    write_run(
        tmp_path, "intens", [RULES + QUESTION, other + QUESTION], model=DSV31
    )
    write_run(tmp_path, "related_intens", [GOOD, GOOD], model=DSV31)
    intens = write_run(
        tmp_path, "intens", [other + QUESTION], model=DSV31, seed=1
    )
    write_run(
        tmp_path,
        "related_intens",
        [GOOD.replace(RULES, other)],
        model=DSV31,
        seed=1,
    )
    planned, errors = build_jobs(tmp_path, model=DSV31)
    assert [
        (p.run.seed, p.mark_index)
        for p in planned
        if p.run.arm == "related_intens"
    ] == [(0, 0), (1, 0)]
    assert (
        len(errors) == 1
        and "#q1: " in errors[0]
        and errors[0].endswith("does not start with the intens query's rules")
    )
    intens.unlink()  # seed 0's intens run must not stand in for seed 1's
    planned, errors = build_jobs(tmp_path, model=DSV31, seeds=[1])
    assert (
        planned == []
        and len(errors) == 1
        and "no intens run for seed 1" in errors[0]
    )


@pytest.mark.parametrize(
    "intens, related, bad, reason",
    [
        (None, [GOOD], 0, "no intens run for seed 0"),
        (
            [RULES + QUESTION],
            [GOOD, GOOD],
            1,
            "question 1 is missing from the intens run",
        ),
        (
            [RULES + QUESTION],
            ["Every 5 positions write qq.\n" + QUESTION],
            0,
            "does not start with the intens query's rules",
        ),
        ([RULES + QUESTION], [RULES + QUESTION], 0, "empty pad"),
        (
            [RULES + QUESTION],
            [RULES + "no question here"],
            0,
            "no '\\nQuestion:' after the rules",
        ),
    ],
)
def test_related_intens_mark_with_no_usable_intens_query_is_an_error_not_a_job(
    tmp_path: Path, intens, related, bad: int, reason: str
) -> None:
    if intens is not None:
        write_run(tmp_path, "intens", intens, model=DSV31)
    path = write_run(tmp_path, "related_intens", related, model=DSV31)
    write_run(tmp_path, "noise_intens", ["ab" + PAD + "c"], model=DSV31)
    planned, errors = build_jobs(tmp_path, "p", model=DSV31)
    # Every related mark before the bad one still plans.
    assert [
        p.mark_index for p in planned if p.run.arm == "related_intens"
    ] == list(range(bad))
    assert len(errors) == 1
    assert f"{path.name}#q{bad}: " in errors[0] and reason in errors[0]
    # The error is the plan's too, and the other arms still plan.
    plan = ar.plan_replay(tmp_path, [DSV31], **stubs())[DSV31]
    assert plan.errors == errors and plan.per_arm["noise_intens"]["marks"] == 1


def _mirror_and_read(s3: FakeAws, mirror: Path) -> dict:
    _pull(s3, mirror)
    return ar.read_captures(GEMMA, mirror, config=CONFIG)


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_audits_and_records_captures_that_were_never_audited(
    tmp_path, caplog
) -> None:
    s3, jobs = _stored(tmp_path)
    # An old capture, audited as version 1.
    store_edited(s3, jobs[0], version=1, prompt_entropy=None)
    set_meta(s3, jobs[1], 0, n_tokens=999)
    assert (
        _mirror_and_read(s3, tmp_path / "before") == {}
    )  # the state the function exists to repair
    with caplog.at_level(logging.WARNING):
        report = audit_existing(tmp_path, s3)
    assert report.verified == [jobs[0].job_id, jobs[2].job_id]
    assert (
        list(report.audit_failures) == [jobs[1].job_id]
        and "n_tokens" in report.audit_failures[jobs[1].job_id]
    )
    assert report.instance_type is None and report.manifest_error is None
    assert (
        not report.partial
        and not report.skipped_existing
        and report.not_captured == 0
    )
    # One manifest per run folder, marked post hoc, with the captures' own tp
    # and mode.
    assert sorted(report.manifests) == sorted(
        k for k in s3.objects if "manifest--" in k
    )
    manifests = [json.loads(s3.objects[key]) for key in report.manifests]
    assert [
        (
            m["post_hoc_audit"],
            m["tp"],
            m["mode"],
            m["model"],
            m["instance_type"],
        )
        for m in manifests
    ] == [(True, 2, "mass", GEMMA, None)] * 2
    entries = {e["job_id"]: e for m in manifests for e in m["jobs"]}
    assert [entries[j.job_id]["mark_index"] for j in jobs] == [0, 1, 0]
    statuses = [entries[j.job_id]["status"] for j in jobs]
    assert statuses[0] == statuses[2] == "verified" and statuses[1].startswith(
        "audit_failed: rank 0: meta n_tokens"
    )
    # The plan guessed tp=8; the capture's own meta says 2, and the log says the
    # meta won.
    assert "capture meta says tp=2" in caplog.text
    after = _mirror_and_read(s3, tmp_path / "after")
    assert (
        after["intens"]["jobs"] == 1
        and after["intens"]["skipped_unverified"] == 1
    )
    assert after["noise_intens"]["jobs"] == 1


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_skips_only_jobs_with_an_audit_outcome(tmp_path) -> None:
    s3, jobs = _stored(tmp_path)
    folders = [job.key.rsplit("/", 1)[0] + "/" for job in jobs]
    # A later replay listed job 1 as stored without auditing it, so it still
    # needs an audit.
    for folder, entries in (
        (folders[0], {jobs[0]: "verified", jobs[1]: "skipped_existing"}),
        (folders[2], {jobs[2]: "audit_failed: rank 0: an old verdict"}),
    ):
        s3.objects[folder + "manifest--earlier.json"] = json.dumps(
            {
                "jobs": [
                    {"job_id": job.job_id, "status": status}
                    for job, status in entries.items()
                ]
            }
        ).encode()
    report = audit_existing(tmp_path, s3)
    assert sorted(report.skipped_existing) == sorted(
        [jobs[0].job_id, jobs[2].job_id]
    )
    assert report.verified == [jobs[1].job_id]
    # Only the intens run had something to audit, so only it gets a new
    # manifest.
    assert len(report.manifests) == 1 and report.manifests[0].startswith(
        folders[0]
    )


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_finds_manifests_under_a_prefix_with_glob_characters(
    tmp_path,
) -> None:
    s3, prefix = FakeAws(), "run[1]/a*b"
    s3.bucket = "bucket"
    write_results(tmp_path)
    jobs = [item.job for item in build_jobs(tmp_path, prefix)[0]]
    for job in jobs:
        store_capture(s3, job)

    def run():
        return ar.audit_existing(
            GEMMA,
            tmp_path,
            f"s3://bucket/{prefix}",
            s3_client_factory=lambda: s3,
            **stubs(),
        )

    ids = sorted(job.job_id for job in jobs)
    assert ids and sorted(run().verified) == ids
    again = run()
    assert sorted(again.skipped_existing) == ids and not again.verified


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_keeps_finished_folders_and_touches_only_chosen_seeds(
    tmp_path, monkeypatch
) -> None:
    _two_seeds(tmp_path)
    s3, jobs = FakeAws(), [p.job for p in build_jobs(tmp_path)[0]]
    for job in jobs:
        store_capture(s3, job)
    real, folders = ar.audit_captures, []

    def second_folder_explodes(*args, **kwargs):
        folders.append(args)
        if len(folders) == 2:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ar, "audit_captures", second_folder_explodes)
        with pytest.raises(RuntimeError, match="boom"):
            audit_existing(tmp_path, s3, seeds=[1])
    (done,) = s3.puts
    finished = [e["job_id"] for e in json.loads(s3.objects[done])["jobs"]]
    seed1 = [job.job_id for job in jobs if job.job_id.startswith("s1.")]
    # The rerun resumes: the finished folder is skipped, the other one is
    # audited.
    resumed = audit_existing(tmp_path, s3, seeds=[1])
    assert (
        finished
        and sorted(finished + resumed.verified) == sorted(seed1)
        and resumed.plan.jobs == 3
    )
    assert sorted(resumed.skipped_existing) == sorted(finished) and all(
        "seed=1/" in key for key in s3.puts
    )
    rest = audit_existing(tmp_path, s3)
    assert len(rest.verified) == 3 and all(
        j.startswith("s0.") for j in rest.verified
    )
    assert sorted(rest.skipped_existing) == sorted(seed1)


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_keeps_report_without_manifest_and_never_audits_twice(
    tmp_path, monkeypatch
) -> None:
    s3, jobs = _stored(tmp_path)
    with (
        monkeypatch.context() as patch
    ):  # an audit writes nothing but manifests
        patch.setattr(
            s3, "put_object", raiser(RuntimeError("manifest PUT denied"))
        )
        report = audit_existing(tmp_path, s3)
    assert (
        report.manifest_error and "manifest PUT denied" in report.manifest_error
    )
    assert report.manifests == [] and report.verified == [
        jobs[0].job_id,
        jobs[1].job_id,
    ]
    assert not any("manifest--" in k for k in s3.objects)
    audit_existing(tmp_path, s3)
    puts = list(s3.puts)
    again = audit_existing(tmp_path, s3)
    assert (
        not again.verified and not again.audit_failures and not again.manifests
    )
    assert sorted(again.skipped_existing) == sorted(j.job_id for j in jobs)
    assert (
        all(keys for keys in again.skipped_existing.values())
        and s3.puts == puts
    )


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_refuses_bad_arguments_and_an_unreadable_manifest(
    tmp_path,
) -> None:
    s3, jobs = _stored(tmp_path)
    for kw, word in (
        ({"arrays": "every"}, "arrays"),
        ({"workers": 0}, "workers"),
    ):
        with pytest.raises(ValueError, match=word):
            audit_existing(tmp_path, s3, **kw)
    for unknown in (
        {"mode": "mass"},
        {"seed": [0]},
    ):  # a stored capture is audited in its own mode
        with pytest.raises(TypeError, match="keyword argument"):
            audit_existing(tmp_path, s3, **unknown)
    assert (
        audit_existing(tmp_path, s3, seeds=[]).plan.jobs == 0 and not s3.calls
    )
    s3.objects[jobs[2].key.rsplit("/", 1)[0] + "/manifest--broken.json"] = (
        b"not json"
    )
    with pytest.raises(ValueError, match="unreadable manifest"):
        audit_existing(tmp_path, s3)
    assert not s3.puts, "nothing was written before the refusal"


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_reports_a_job_with_missing_rank_objects_as_partial(
    tmp_path, caplog
) -> None:
    s3, jobs = _stored(tmp_path)
    gone = _drop_rank(s3, jobs[0], 1)
    for rank in (0, 1):  # a job nothing was stored for
        _drop_rank(s3, jobs[2], rank)
    with caplog.at_level(logging.WARNING):
        report = audit_existing(tmp_path, s3)
    assert report.partial == [jobs[0].job_id] and report.not_captured == 1
    assert report.verified == [jobs[1].job_id]
    assert all(key in caplog.text for key in gone)
    recorded = {
        e["job_id"]
        for k in report.manifests
        for e in json.loads(s3.objects[k])["jobs"]
    }
    assert recorded == {
        jobs[1].job_id
    }, "a partial or absent job must not appear in a manifest"
    # The partial job is audited by nobody, so it is still not readable.
    assert _mirror_and_read(s3, tmp_path / "mirror")["intens"]["jobs"] == 1
