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
import sys
from itertools import chain, groupby, product, repeat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock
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
from smolbench.serving import tokenization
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
    decode_tokens,
    chat_template,
    client_error,
    edit_npz,
    job_capture,
    raiser,
    replay,
    set_fake_key,
    set_meta,
    store_capture,
    store_edited,
    stubs,
    write_results,
    write_run,
)

ar = attention_replay()
_DENIED = (RuntimeError("TerminateInstances denied"),)
no_s3 = raiser(AssertionError("an S3 client was built"))


def _prompt_pad(tok, rebuilt) -> str:
    """The text of the class-1 prompt tokens."""
    return "".join(
        decode_tokens(
            tok,
            [i for i, c in zip(rebuilt.prompt_ids, rebuilt.classes) if c == 1],
        )
    )


def _rebuild(query, model=GEMMA, reasoning="r", answer="1", **kw):
    """``rebuild_sequence`` with the stubs of ``model`` that ``kw`` lacks."""
    kw.setdefault("tokenizer", stubs()["tokenizer_for"](model))
    kw.setdefault("template", chat_template(model))
    fmt = ar.REASONING_FORMATS[model]
    return ar.rebuild_sequence(query, reasoning, answer, fmt=fmt, **kw)


def test_rebuild_labels_template_query_pad_and_completion_tokens() -> None:
    query = "Rule: x" + PAD + "Q?"
    r = _rebuild(query, DSV31, "think", "42")
    head, tail = "<｜begin▁of▁sentence｜><｜User｜>", "<｜Assistant｜><think>"
    assert r.prompt_text == head + query + tail
    # The template opened the thinking block, so the completion does not
    # repeat it.
    assert r.completion_text == "think</think>42<｜end▁of▁sentence｜>"
    assert len(r.completion_ids) == 5 + 1 + 2 + 1
    assert len(r.classes) == len(r.prompt_ids) + len(r.completion_ids)
    # Template tokens and the space in "Rule: x" are 2, visible query
    # characters 0, the run 1.
    runs = [(c, len(list(group))) for c, group in groupby(r.classes)]
    labels, lengths = zip(*runs)
    assert labels == (2, 0, 2, 0, 1, 0, 2, 3)
    assert lengths == (2, 5, 1, 1, 80, 2, 2, 9)


SPACED = "  headXYZtail  "
STRIPPED = "pad range {} reaches into whitespace"
TWICE = "{{ messages[0]['content'] }}|{{ messages[0]['content'] }}"


def test_rebuild_opens_thinking_block_shifts_pad_when_template_strips_query():
    kw = {"tokenizer": CharTokenizer(), "pad_query_span": (6, 9)}
    r = _rebuild(SPACED, GEMMA, "plan", "7", **kw)
    assert r.completion_text == "<|channel>thought\nplan<channel|>7<turn|>"
    assert r.prompt_text.endswith("<|turn>model\n")
    assert any("strip" in n for n in r.notes), r.notes
    assert _prompt_pad(kw["tokenizer"], r) == "XYZ"
    assert r.classes.index(3) == len(r.prompt_ids)


@pytest.mark.parametrize(
    "query, template, pad, reason",
    [
        # Gemma's template strips the query.
        (SPACED, None, (0, 9), STRIPPED.format((0, 9))),
        (SPACED, None, (6, 15), STRIPPED.format((6, 15))),
        (SPACED, None, [(6, 9), (13, 15)], STRIPPED.format((13, 15))),
        ("abcdef", None, (-1, 2), "pad_query_span"),
        ("abcdef", None, (3, 2), "pad_query_span"),
        ("abcdef", None, (0, 99), "pad_query_span"),
        ("abcdef", TWICE, (1, 3), "2 times"),
        ("abcdef", TWICE, None, "2 times"),  # without a span too
        ("abcdef", "nothing", None, "stored query"),
    ],
)
def test_rebuild_refuses_a_query_or_pad_it_cannot_place(
    query, template, pad, reason
) -> None:
    kw = {"pad_query_spans" if isinstance(pad, list) else "pad_query_span": pad}
    if template:
        kw["template"] = ar.ChatTemplate(template)
    error = ar.TemplateMismatch if pad is None else ValueError
    args = (GEMMA, "plan", "7") if query == SPACED else (DSV31,)
    with pytest.raises(error, match=re.escape(reason)):
        _rebuild(query, *args, **kw)


def test_rebuild_names_a_bad_single_pad_before_the_second_argument() -> None:
    for pad, reason in (((0, 99), "0 <= start"), ((0, 1), "not both")):
        with pytest.raises(ValueError, match=reason):
            _rebuild(
                "abcdef", DSV31, pad_query_span=pad, pad_query_spans=[(0, 1)]
            )


def test_run_prefix_joins_the_parts_that_are_there() -> None:
    for prefix, key_dir, key in (
        ("/a/b/", "deduction/horn/m", "a/b/deduction/horn/m/"),
        ("", "deduction/horn/m", "deduction/horn/m/"),
        ("a", "/m", "a//m/"),  # the prefix is never dropped
    ):
        assert ar.run_prefix(prefix, ar.Run("lem", Path(), key_dir)) == key


def _without_its_first_id() -> Mock:
    """A tokenizer whose ids are one fewer than its offsets."""
    tok, short = CharTokenizer(), Mock(spec=("encode",))

    def encode(text: str) -> SimpleNamespace:
        full = tok.encode(text)
        return SimpleNamespace(ids=full.ids[1:], offsets=full.offsets)

    short.encode.side_effect = encode
    return short


def test_rebuild_refuses_to_label_an_answer_by_offsets_of_other_tokens() -> (
    None
):
    kw = {"tokenizer": _without_its_first_id(), "label_answer": True}
    with pytest.raises(AssertionError, match="offsets for 37 completion ids"):
        _rebuild("abc", DSV31, "plan", "7 is it", **kw)


def test_rebuild_gives_plain_int_ids_that_json_can_send() -> None:
    tok, numpy_ids = CharTokenizer(), Mock(spec=("encode",))

    def encode(text: str) -> SimpleNamespace:
        full = tok.encode(text)
        return SimpleNamespace(ids=np.array(full.ids), offsets=full.offsets)

    numpy_ids.encode.side_effect = encode
    r = _rebuild("abc", DSV31, "plan", "7", tokenizer=numpy_ids)
    assert r == _rebuild("abc", DSV31, "plan", "7", tokenizer=CharTokenizer())
    json.dumps([r.prompt_ids, r.completion_ids])


def test_the_stub_tokenizer_has_no_method_that_the_real_one_lacks() -> None:
    public = {name for name in dir(CharTokenizer) if name[0] != "_"}
    assert public <= set(dir(tokenization.HFTokenizer))


def test_rebuild_names_a_stripped_pad_before_a_token_count_mismatch() -> None:
    short = _without_its_first_id()
    for pad, reason in (((0, 3), "whitespace that"), ((3, 5), "one piece")):
        for kw in ({"pad_query_span": pad}, {"pad_query_spans": [pad]}):
            with pytest.raises(ValueError, match=reason):
                _rebuild(SPACED, tokenizer=short, **kw)


def test_a_tokenizer_without_the_formats_delimiters_is_refused() -> None:
    tok = CharTokenizer(("<|turn>",))  # no <|channel>, <channel|> or <turn|>
    with pytest.raises(ar.ReasoningFormatError):
        ar.check_reasoning_format(GEMMA, tok, "<|turn>model\n")


@pytest.mark.parametrize("model", [DSV31, NEMO, GEMMA])
def test_real_tokenizer_delimiters_and_class_boundaries(
    model: str, monkeypatch
) -> None:
    """With a stand-in template, and the real one when it is cached.

    The stand-in template uses the real special tokens.
    """
    tok, cached = cached_checkpoint(model, monkeypatch)
    stand_in = chat_template(model)
    if model == NEMO:
        stand_in = ar.ChatTemplate(
            "{% for m in messages %}<|im_start|>user\n"
            "{{ m['content'] }}<|im_end|>\n{% endfor %}"
            "{% if add_generation_prompt %}<|im_start|>assistant\n<think>\n"
            "{% endif %}"
        )
    fmt = ar.REASONING_FORMATS[model]
    query = "Sequence: 3 6 9" + PAD + "What comes next?"
    text = (query, model, "Step by step.", "12")
    for template in filter(None, (stand_in, cached)):
        r = _rebuild(*text, tokenizer=tok, template=template)
        ar.check_reasoning_format(model, tok, r.prompt_text)
        # The delimiters are single special tokens of the real vocabulary.
        for special in (fmt.think_close, fmt.end_of_turn):
            assert tok.encode(special).ids == [tok.token_to_id(special)]
        assert r.completion_ids[-1] == tok.token_to_id(fmt.end_of_turn)
        assert tok.token_to_id(fmt.think_close) in r.completion_ids
        q = len(r.prompt_ids)
        assert r.classes.index(3) == q and set(r.classes[q:]) == {3}
        assert _prompt_pad(tok, r) == PAD
        start = r.prompt_text.index(query)
        ends = [end for _, end in tok.encode(r.prompt_text).offsets]
        assert {c for end, c in zip(ends, r.classes) if end <= start} == {2}


def _write_config(folder: Path, **config) -> None:
    (folder / "tokenizer_config.json").write_text(json.dumps(config))


def test_an_uncached_template_file_offline_is_not_replaced_by_the_config_entry(
    tmp_path, monkeypatch
) -> None:
    revision = "0123456789abcdef0123456789abcdef01234567"
    repo = tmp_path / "models--org--tpl"
    snapshot = repo / "snapshots" / revision
    snapshot.mkdir(parents=True)
    entry = "CONFIG {{ messages[0]['content'] }}"
    _write_config(
        snapshot, chat_template=entry, bos_token="<s>", eos_token="</s>"
    )
    monkeypatch.setattr(hub_constants, "HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setattr(
        ar, "_spec_repo_revision", lambda model: ({}, "org/tpl", revision)
    )
    # A plan error holds this text, so the JSON report does too.
    uncached = (
        f"any: cannot fetch chat_template.jinja of org/tpl@{revision}: it is "
        "not in the local cache and no cached 'not in the repository' answer "
        "exists: LocalEntryNotFoundError: "
    )
    with pytest.raises(ar.TemplateUnavailable, match=f"^{uncached}"):
        ar.load_chat_template("any", local_files_only=True)
    # The hub's cached "not in the repo" marker is a real answer, so the
    # config entry decides.
    marker = repo / ".no_exist" / revision / "chat_template.jinja"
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
    _write_config(tmp_path, **config)
    template = ar.load_chat_template(GEMMA)
    assert (template.bos_token, template.eos_token) == ("<s>", "</s>")
    del config[name]
    _write_config(tmp_path, **config, **({name: entry} if entry else {}))
    reason = f"{GEMMA}: tokenizer_config.json has no text for {name}"
    with pytest.raises(ar.TemplateUnavailable, match=reason):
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
    plan = ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA]
    assert "no instance type" in plan.est_basis


def test_plan_replay_counts_marks_tokens_and_estimates_from_the_vendored_config(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    write_results(tmp_path, DSV31)
    kw = stubs()
    del kw["config_for"]
    plan = ar.plan_replay(tmp_path, [DSV31], **kw)[DSV31]
    assert (plan.runs, plan.marks, plan.jobs) == (2, 3, 3)
    assert plan.unreasoned_marks == 1 and plan.errors == []
    # Each sequence: BOS, <｜User｜>, the query, <｜Assistant｜>, <think>; then "r"
    # (or nothing), </think>, "1" and the end of the turn: (tokens, completion
    # tokens) per mark.
    lengths = [(2 + 2 + 2 + 4, 4), (2 + 4 + 2 + 4, 4), (2 + 83 + 2 + 3, 3)]
    intens = {"marks": 2, "total_tokens": 22, "max_tokens": 12}
    assert plan.per_arm["intens"] == intens | {"over_context": 0}
    assert plan.per_arm["noise_intens"]["max_tokens"] == plan.max_tokens == 90
    assert plan.total_tokens == 112
    assert plan.instance_types == ar.INSTANCE_TYPES[DSV31]
    assert plan.tp_estimate == 8
    # 61 attention layers (the unloaded MTP layer excluded), 128 heads, 7
    # float16 values a row and head.
    size = sum(61 * c * 128 * 7 * 2 + 8 * n for n, c in lengths)
    assert plan.est_capture_bytes == size
    assert plan.est_basis.startswith("ESTIMATE:")
    assert "layers=61, heads=128, tp=8" in plan.est_basis
    assert "not stored" in plan.bedrock_token_counts and plan.approximations
    reason, text = ar.SERVE_UNVERIFIED[DSV31], plan.summary()
    assert not plan.serve_verified and plan.serve_unverified_reason == reason
    assert "capture: supported" in text
    assert f"serving: UNVERIFIED: {reason}" in text
    write_results(tmp_path)
    gemma = ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA]
    assert gemma.serve_verified and gemma.serve_unverified_reason is None
    assert "UNVERIFIED" not in gemma.summary()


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
    # A file without the model's entry: its pinned config is downloaded.
    path.write_text("{}")
    assert ar.load_model_config(GEMMA)[0] == CONFIG


def _lifecycle(model: str = GEMMA) -> list[str]:
    """The box calls of a replay that sent jobs."""
    types = ",".join(ar.INSTANCE_TYPES[model])
    return [f"provision:{types}", f"serve:{model}:capture=True", "shutdown"]


def test_deepseek_serves_shorter_context_longer_job_counted_per_arm_never_sent(
    tmp_path,
) -> None:
    assert ar.CAPTURE_MAX_MODEL_LEN[DSV31] == 49152
    assert EC2_DEPLOY_SPECS[DSV31]["max_model_len"] == 131072
    # One token per character.
    write_run(tmp_path, "intens", ["ab", "x" * 50_000], model=DSV31)
    write_run(tmp_path, "noise_intens", ["ab", "cd"], model=DSV31)
    plan = ar.plan_replay(tmp_path, [DSV31], **stubs())[DSV31]
    assert (plan.jobs, plan.over_context) == (4, 1)
    assert plan.capture_max_model_len == 49152
    # Exclusions that differ by arm would bias a mean over responses, so each
    # arm has its count.
    arms = {arm: s for arm, s in plan.per_arm.items() if s["marks"]}
    assert set(arms) == {"intens", "noise_intens"}
    for arm, n in (("intens", 1), ("noise_intens", 0)):
        assert arms[arm]["over_context"] == n
        line = rf"  arm {arm}: .*, {n} over the 49152-token capture context"
        assert re.search(line, plan.summary())
    s3 = FakeAws()
    box = CaptureBox(s3)
    report = replay(tmp_path, box, s3, model=DSV31, allow_unverified_serve=True)
    assert box.calls == _lifecycle(DSV31)
    assert box.serve_kwargs == [{"max_model_len": 49152}]
    assert len(report.verified) == len(box.sent) == 3
    (excluded,) = report.over_context
    assert excluded not in box.sent


TRUTHY = (1, "yes", "True")


@pytest.mark.parametrize(
    "model, kw, error, word",
    [
        *(
            (GEMMA, {"approved": bad}, ar.ApprovalRequired, "approved=True")
            for bad in (False, None, *TRUTHY)
        ),
        # The approval gate comes first; then only the True singleton lifts the
        # serve refusal.
        (DSV31, {"approved": False}, ar.ApprovalRequired, "approved=True"),
        *(
            (DSV31, kw, ar.ServeUnverified, "tokenizer")
            for kw in ({}, *({"allow_unverified_serve": bad} for bad in TRUTHY))
        ),
        (GEMMA, {"mode": "rows"}, ValueError, "mode must be"),
        (GEMMA, {"fill": True}, ValueError, "job_ids"),
        # run_capture_batches relies on these two refusals.
        (GEMMA, {"batch_size": 0}, ValueError, "batch_size"),
        (GEMMA, {"url_ttl_s": 10}, ValueError, "must exceed"),
        (GEMMA, {"audit_arrays": "every"}, ValueError, "audit_arrays"),
        *(
            (GEMMA, {"audit_workers": bad}, ValueError, "audit_workers")
            for bad in (0, -2, True)
        ),
    ],
)
def test_replay_refuses_before_any_client_and_the_gates_say_what_would_launch(
    tmp_path, capsys, model, kw, error, word
) -> None:
    write_results(tmp_path, model)
    box = CaptureBox(FakeAws())
    with pytest.raises(error, match=word):
        replay(tmp_path, box, None, model=model, s3_client_factory=no_s3, **kw)
    assert not box.calls
    if error is not ValueError:
        out = capsys.readouterr().out
        assert ar.INSTANCE_TYPES[model][0] in out and "us-east-1" in out
        assert ("serving: UNVERIFIED" in out) == (model == DSV31)


def test_find_runs_reads_only_the_models_own_folder(tmp_path: Path) -> None:
    path = write_run(tmp_path, "intens", ["ab"])
    # The path on disk is kept, not rebuilt from the number.
    path.parent.rename(path.parent.with_name("seed=07"))
    write_run(tmp_path, "intens", ["ab"], seed=3)
    superseded = write_run(tmp_path, "extens", ["ab"], seed=3)
    superseded.with_suffix(".superseded").touch()
    # Neither another arm that holds "--" nor an empty stamp is an "intens" or
    # "extens" run.
    for name in ("intens--a--0.yaml", "extens--.yaml"):
        (superseded.parent / name).touch()
    # A malformed tree of another model is not this one's problem.
    other = tmp_path / "induction" / NEMO
    (other / "seed=x").mkdir(parents=True)
    (other / "seed=x" / path.name).touch()
    (other / "seed=1").touch()
    runs = ar.find_runs(tmp_path, GEMMA)
    folders = [(run.seed, run.arm, run.path.parent.name) for run in runs]
    assert folders == [(3, "intens", "seed=3"), (7, "intens", "seed=07")]
    assert all(run.path.is_file() for run in runs)
    assert ar.find_runs(tmp_path, DSV31) == []
    malformed = "seed=x: seed directory name must be seed=<int>"
    with pytest.raises(ValueError, match=malformed):
        ar.find_runs(tmp_path, NEMO)


def test_looks_misdecoded_flags_utf8_read_as_latin1_and_passes_clean_text():
    for text in ("a â\u0086\u0092 b", "á»«", "x Ã© y"):
        assert ar.looks_misdecoded(text) is True, text
    for text in ("a ∧ b → c", "ừ", "plain ascii", "", None, "café"):
        assert ar.looks_misdecoded(text) is False, text


def test_a_misdecoded_mark_is_reported_and_not_planned(tmp_path: Path) -> None:
    """One bad field drops that mark into the error list.

    The run's other marks still plan.
    """
    arrow = "â\u0086\u0092"  # "→" read as latin-1
    rows = [
        ("ab", "r", "1"),
        ("ab", "r", arrow),
        ("a → b", "r", "1"),
        ("ab", "x Ã©", "1"),
        ("a á»« b", "r", "1"),
    ]
    path = write_run(tmp_path, "intens", rows, model=DSV31)
    # Stored as it is.
    assert marks_from_yaml(path.read_text()).marks[1].response == arrow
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
        f"{S3_PREFIX}/induction/{GEMMA}/seed=0/intens--{STAMP_A}/q0.r0.npz"
    )
    s3.objects[existing] = b"earlier"
    report = replay(tmp_path, box, s3)
    assert box.calls == _lifecycle()
    assert len(box.sent) == len(report.verified) == 2
    assert not any(j.endswith(".q0") and ".intens." in j for j in box.sent)
    assert not report.failed and not report.audit_failures
    assert s3.objects[existing] == b"earlier"
    assert len(s3.puts) == len(set(s3.puts)), "a key was written twice"
    assert report.manifests and all("manifest--" in k for k in report.manifests)
    manifest = json.loads(s3.objects[report.manifests[0]])
    assert manifest["mode"] == "mass"
    assert manifest["capture"] == attention.CAPTURE_MARKER
    # The captured classes are the rebuilt ones: query rows start at the first
    # completion token.
    for key in s3.objects:
        if key.endswith(".r0.npz") and key != existing:
            arrays = np.load(io.BytesIO(s3.objects[key]))
            start = int(arrays["query_start"])
            assert arrays["classes"].tolist().index(3) == start
    # Second invocation: everything exists, so nothing is provisioned and
    # nothing is written.
    puts_before, second_box = list(s3.puts), CaptureBox(s3)
    again = replay(tmp_path, second_box, s3)
    assert not second_box.calls and s3.puts == puts_before
    assert len(again.skipped_existing) == 3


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

    def fake_provision(types):
        # Two GPUs, so that the provider's own ``derive_tp`` gives the fake's
        # two ranks.
        state = box.provision_spot_instance(types)
        return state | {"instance_type": "g7.12xlarge"}

    def fake_serve_model(
        model, spec, heads, list_models, *, capture, max_model_len, force
    ):
        # Unused: the fake box takes the model and the capture settings only.
        del spec, heads, list_models, force
        kw = {"capture": capture, "max_model_len": max_model_len}
        return box.serve_model(model, **kw)

    fakes = {
        "provision_spot_instance": fake_provision,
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
    assert box.calls == _lifecycle()


_SAMPLED = {"audit_workers": 1, "audit_arrays": "sample", "mode": "summary"}


@pytest.mark.parametrize(
    "kw, workers, arrays, mode, version",
    [
        ({}, 8, "all", "mass", 2),  # every job's arrays, unless told to sample
        (_SAMPLED, 1, "sample", "summary", 4),
    ],
)
def test_replay_audits_with_its_own_settings_and_sends_the_mode(
    tmp_path, monkeypatch, kw, workers, arrays, mode, version
) -> None:
    s3, box = _replay_fakes(tmp_path)
    audits = Mock(wraps=ar.audit_captures)
    monkeypatch.setattr(ar, "audit_captures", audits)
    report = replay(tmp_path, box, s3, **kw)
    assert len(report.verified) == 3 and report.plan.mode == mode
    seen = audits.call_args.kwargs
    assert (seen["workers"], seen["arrays"]) == (workers, arrays)
    assert (seen["mode"], seen["capture_version"]) == (mode, version)
    manifests = [json.loads(s3.objects[key]) for key in report.manifests]
    assert {line["mode"] for line in box.sent.values()} == {mode}
    assert {manifest["mode"] for manifest in manifests} == {mode}


def test_each_run_gets_its_own_instance_tag_and_state_file(
    tmp_path, monkeypatch
) -> None:
    """Two live runs that shared a tag would terminate one box twice.

    Both would reattach to that box.
    """
    monkeypatch.setattr(ar, "STATE_DIR", tmp_path / "state")
    monkeypatch.delenv("EC2_EXPERIMENT_TAG", raising=False)
    write_results(tmp_path)
    tag = f"smolbench-rebuttal-attention-{GEMMA}"
    for kw, own in (({}, tag), ({"run_label": "s0-14"}, tag + "-s0-14")):
        box = CaptureBox(FakeAws())
        replay(tmp_path, box, box.s3, **kw)
        state_file = tmp_path / "state" / f".ec2_state--{own}.json"
        assert box.provisions == [(own, str(state_file))]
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
    jobs, s3 = _jobs(tmp_path), FakeAws()
    tp = ar.plan_replay(tmp_path, [GEMMA], **stubs())[GEMMA].tp_estimate
    assert tp >= 2
    for job in jobs:
        for rank in range(tp):
            s3.objects |= dict.fromkeys(
                attention.rank_keys(job.key, rank), b"{}"
            )
    gone = _drop_rank(s3, jobs[1], tp - 1)
    box = CaptureBox(s3)
    with caplog.at_level(logging.WARNING):
        report = replay(tmp_path, box, s3)
    assert not box.calls and report.partial == [jobs[1].job_id]
    assert len(report.skipped_existing) == 3
    assert all(key in caplog.text for key in gone)
    # Without a known tp only rank 0 can be judged.
    monkeypatch.setitem(ar.INSTANCE_TYPES, GEMMA, ())
    del s3.objects[attention.rank_keys(jobs[0].key, 0)[1]]
    report = replay(tmp_path, box, s3, instance_types=("p5.48xlarge",))
    assert not box.calls and report.partial == [jobs[0].job_id]
    assert "unknown" in caplog.text.lower()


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
    assert plan(both, seeds=[1]) == plan(only) and plan(only).marks == 3
    assert plan(both) == plan(both, seeds=[0, 1]) == plan(both, seeds=[1, 0])
    assert plan(both).marks == 6
    ids = [p.job.job_id for p in build_jobs(both)[0]]
    ends = [ids[0], ids[-1]]
    chosen = plan(both, job_ids=ends[::-1])
    assert chosen.jobs == 2
    assert [item["job_id"] for item in chosen.selected] == ends
    assert [i for i in ids if i in chosen.summary()] == ends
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
        mine = [i for i in sorted(ids) if i.startswith(f"s{seed}.")]
        assert sorted(report.verified) == sorted(box.sent) == mine
        new = set(s3.objects) - before
        assert len(new) == 3 * 4 + 2
        assert all(f"seed={seed}/" in key for key in new)
    for seeds in ([], [7]):
        box = CaptureBox(FakeAws())
        report = replay(both, box, box.s3, seeds=seeds)
        empty = report.plan
        assert (empty.runs, empty.jobs, empty.total_tokens) == (0, 0, 0)
        assert empty.errors == [] and not report.verified
        assert not box.calls and not box.s3.puts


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
    idx: int = 0,
    *,
    status: str | None = "verified",
    ranks=range(2),
    heads: int = 2,
    rows: int = 2,
    pad: float | None = 1.0,
    entropy=(0.0, 0.0, 0.0),
    prompt_entropy=(0.5, 0.5, 0.5),
    windows=(0, 0, 0),
) -> None:
    """Write job ``q<idx>`` of 3 layers: one npz per rank, and a manifest.

    There is no manifest if ``status`` is None. Four of the seven prompt tokens
    are pads that hold ``pad`` times the uniform mass; None is a prompt without
    pads. The entropies are constant per layer, and ``prompt_entropy`` is NaN
    where the layer's window has slid past the prompt, as stored. None leaves
    ``prompt_entropy`` (a version-1 capture) or ``sliding_window`` out.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    if status is not None:
        _record_status(run_dir, idx, status)
    shape = (3, rows, heads)

    def per_layer(values) -> np.ndarray:
        cells = np.reshape(values, (3, 1, 1))
        return np.broadcast_to(cells, shape).astype(np.float16)

    mass = np.zeros((*shape, 4), np.float32)
    mass[..., 1] = (pad or 0.0) * 4 / np.arange(8, 8 + rows)[:, None]
    mass[..., 0] = 1 - mass[..., 1]
    prompt = [0] * 7 if pad is None else [2, 0, 1, 1, 1, 1, 0]
    arrays = {
        "mass": mass.astype(np.float16),
        "entropy": per_layer(entropy),
        "sink": np.zeros(shape, np.float16),
        "classes": np.asarray(prompt + [3] * rows, np.uint8),
        "query_start": np.int32(7),
        "layers": np.arange(3, dtype=np.int32),
        "positions": np.asarray([6 + rows], np.int32),
    }
    if windows is not None:
        arrays["sliding_window"] = np.asarray(windows, np.int32)
    if prompt_entropy is not None:
        arrays["prompt_entropy"] = pe = per_layer(prompt_entropy)
        for layer, window in enumerate(windows):
            if window:
                pe[layer, window - 1 :] = np.nan
    for rank in ranks:
        np.savez(run_dir / f"q{idx}.r{rank}.npz", **arrays)


def _read(root: Path, heads: int = 4, **kw) -> dict:
    config = {"num_hidden_layers": 3, "num_attention_heads": heads}
    return ar.read_captures(GEMMA, root, config=config, **kw)


def _check_stats(stats: dict, prefix: str = "", **expected) -> None:
    """Compare values and shapes under ``<prefix><name>``; NaN equals NaN.

    An expected ``int`` is a count, which must match exactly.
    """
    for name, value in expected.items():
        assert np.shape(stats[prefix + name]) == np.shape(value), name
        if isinstance(value, int):
            assert stats[prefix + name] == value, name
        np.testing.assert_allclose(stats[prefix + name], value, err_msg=name)


def test_read_captures_reads_only_jobs_a_manifest_records_as_verified(
    tmp_path, caplog
) -> None:
    run = _run_dir(tmp_path, "intens")
    _mirror_job(run, status=None)
    _mirror_job(run, 1, status=None, pad=0.0)
    with caplog.at_level(logging.WARNING):
        assert _read(tmp_path) == {}
    assert "skipping 2 job(s)" in caplog.text and str(run) in caplog.text
    failed = "failed: ranks ['1'] of 2 did not report"
    _record_status(run, 0, failed, "2026-11-01")
    _record_status(run, 1, "audit_failed: bad")
    assert _read(tmp_path) == {}
    # A later fill run completed it.
    _record_status(run, 0, "verified", "2026-11-18")
    out = _read(tmp_path)["intens"]
    assert out["jobs"] == 1 and out["skipped_unverified"] == 1
    # The rejected job, at ratio 0, is absent.
    assert out["ratio_mean"] == pytest.approx(1.0, abs=2e-3)
    out = _read(tmp_path, require_verified=False)["intens"]
    assert out["jobs"] == 2 and out["skipped_unverified"] == 0


def test_read_captures_weights_every_job_equally_and_labels_its_mean(
    tmp_path, monkeypatch
) -> None:
    """The mean is that of the job means, not the pooled row mean.

    The captures are a long job and a short one.
    """
    # Only the notebook extra brings pandas; its import fails here.
    monkeypatch.setitem(sys.modules, "pandas", None)
    run = _run_dir(tmp_path, "intens", seed=7)
    for idx, rows, pe, entropy in ((0, 8, 1.0, 2.0), (1, 2, 3.0, 4.0)):
        kw = {"prompt_entropy": [pe] * 3, "entropy": [entropy] * 3}
        _mirror_job(run, idx, rows=rows, pad=None, **kw)
    out = _read(tmp_path)["intens"]
    for stat, per_job in (
        ("prompt_entropy_", [1.0, 3.0]),
        ("entropy_", [2.0, 4.0]),
    ):
        mean = sum(per_job) / 2  # pooled over rows: 1.4 and 2.4
        _check_stats(out, stat, per_job=per_job, global_per_job=per_job)
        _check_stats(out, stat, mean=mean, global_mean=mean, layer=[mean] * 3)
        for name in ("per_job", "mean"):  # every layer is global
            assert out[f"{stat}{name}"] == out[f"{stat}global_{name}"]
        # ddof=1 over the job means; there is no sliding-window layer.
        _check_stats(out, stat, jobs=2, sd=math.sqrt(2.0), window_mean=math.nan)
    assert out["job_labels"] == [f"{run}/q0", f"{run}/q1"]
    assert [ar.job_seed(label) for label in out["job_labels"]] == [7, 7]
    # A version-1 job counts for the whole-row entropy only.
    kw = {"prompt_entropy": None, "entropy": [6.0] * 3}
    _mirror_job(run, 2, rows=3, pad=None, **kw)
    out = _read(tmp_path)["intens"]
    assert out["jobs"] == 3
    _check_stats(out, "prompt_entropy_", v1_jobs=1, jobs=2, mean=2.0)
    _check_stats(out, "entropy_", jobs=3, mean=4.0)


def test_mean_and_sd_over_jobs_are_numpys_to_the_last_bit() -> None:
    rng = np.random.default_rng(0)
    for size in range(2, 300):
        values = rng.lognormal(size=size)
        got = ar._mean_sd_over_jobs([math.nan, *values.tolist(), math.nan])
        assert got == (values.mean(), size, values.std(ddof=1))
    assert ar._mean_sd_over_jobs([2.5, math.nan])[:2] == (2.5, 1)


def test_read_captures_splits_global_and_sliding_window_layers(
    tmp_path,
) -> None:
    # Layer 1 has a window of 4: rows 3 and 4 of 5 see no prompt key (NaN).
    pe, entropy = [1.0, 4.0, 2.0], [2.0, 5.0, 3.0]
    kw = {"prompt_entropy": pe, "entropy": entropy, "windows": (0, 4, 0)}
    _mirror_job(_run_dir(tmp_path, "intens"), rows=5, pad=None, **kw)
    out = _read(tmp_path)["intens"]
    # The job's own mean pools its defined values: 20 x 1.0 + 12 x 4.0 +
    # 20 x 2.0 over 52.
    means = {"mean": 108 / 52, "global_mean": 1.5, "window_mean": 4.0}
    _check_stats(out, "prompt_entropy_", **means, layer=pe)
    _check_stats(out, "prompt_entropy_", jobs=1, sd=math.nan)  # one job
    _check_stats(out, "entropy_", mean=10 / 3, global_mean=2.5, window_mean=5.0)


def test_read_captures_returns_the_per_arm_pad_ratio(tmp_path) -> None:
    run = _run_dir(tmp_path, "noise_intens")
    _mirror_job(run, prompt_entropy=None, windows=None)
    with pytest.raises(ValueError, match="sequence of arm names"):
        _read(tmp_path, arms="intens")
    out = _read(tmp_path)
    assert set(out) == {"noise_intens"}
    stats = out["noise_intens"]
    assert stats["jobs"] == 1 and stats["ratio_layer_head"].shape == (3, 4)
    assert stats["ratio_mean"] == pytest.approx(1.0, abs=2e-3)
    # A version-1 capture: NaN prompt-entropy fields and a count, never an
    # exception.
    nan = math.nan
    _check_stats(stats, "prompt_entropy_", v1_jobs=1, jobs=0)
    _check_stats(stats, "prompt_entropy_", mean=nan, sd=nan, layer=[nan] * 3)
    _check_stats(stats, "entropy_", mean=0.0, jobs=1)


def test_read_captures_refuses_a_job_missing_its_top_rank(tmp_path) -> None:
    """Counting heads tells ranks 0..6 of an 8-way job from a tp=7 job."""
    _mirror_job(_run_dir(tmp_path, "intens"), ranks=range(7), heads=1)
    with pytest.raises(ValueError, match="q0"):
        _read(tmp_path, heads=8)


def test_read_captures_reads_only_the_earliest_run_per_seed_and_arm(
    tmp_path,
) -> None:
    # Seed 0's later run, at ratio 0, is not read.
    for stamp, seed, pad in ((STAMP_A, 0, 1), (STAMP_B, 0, 0), (STAMP_B, 1, 1)):
        _mirror_job(_run_dir(tmp_path, "noise_intens", stamp, seed), pad=pad)
    out = _read(tmp_path)["noise_intens"]
    assert out["jobs"] == 2
    assert out["ratio_mean"] == pytest.approx(1.0, abs=2e-3)


def _files(root: Path) -> dict[str, bytes]:
    files = (path for path in root.rglob("*") if path.is_file())
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def _bucket_of(
    tmp_path: Path, *models: str
) -> tuple[FakeAws, dict[str, bytes]]:
    """A bucket holding one verified two-rank capture per model.

    Returned with it: those files by relative path.
    """
    source = tmp_path / "source"
    for model in models:
        run_dir = source / f"induction/{model}/seed=0/noise_intens--{STAMP_A}"
        _mirror_job(run_dir)
        for rank in (0, 1):
            meta = json.dumps({"rank": rank})
            (run_dir / f"q0.r{rank}.json").write_text(meta)
    files = _files(source)
    objects_ = {f"{S3_PREFIX}/{name}": body for name, body in files.items()}
    return FakeAws(objects_), files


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
    # 2 ranks x (npz, json) + one manifest, of 7 keys below the model.
    assert _pull(s3, mirror) == len(mine) == 5
    assert _files(mirror) == mine and len(s3.sent("list_objects_v2")) == 4
    assert _read(mirror)["noise_intens"]["jobs"] == 1
    # A second pull fetches nothing; a truncated file is replaced; a same-size
    # one is kept.
    s3.calls.clear()
    assert _pull(s3, mirror) == 0 and not s3.sent("get_object")
    victim, bystander = mirror / run / "q0.r1.npz", mirror / run / "q0.r0.npz"
    victim.write_bytes(victim.read_bytes()[:10])
    zeros = b"\0" * bystander.stat().st_size
    bystander.write_bytes(zeros)
    assert _pull(s3, mirror) == 1
    assert _files(mirror) == mine | {f"{run}/q0.r0.npz": zeros}
    # models=None pulls every model found.
    assert _pull(s3, tmp_path / "all", None) == 10
    assert _files(tmp_path / "all") == source
    assert {name for name, _ in s3.calls} == {"list_objects_v2", "get_object"}
    assert s3.objects == before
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
    get, reset = s3.get_object, raiser(ConnectionError("connection reset"))

    def dies(**kw):
        if kw["Key"].endswith("q0.r1.npz"):
            return {"Body": SimpleNamespace(read=reset)}
        return get(**kw)

    monkeypatch.setattr(s3, "get_object", dies)
    with pytest.raises(ConnectionError):
        _pull(s3, tmp_path / "mirror")
    left = list(_files(tmp_path / "mirror"))
    assert left
    assert not any(name.endswith((".part", "q0.r1.npz")) for name in left)


def _jobs(tmp_path: Path, write=write_results, **kw) -> list[attention.Job]:
    """The planned Gemma jobs of the results that ``write`` writes."""
    write(tmp_path)
    planned, errors = build_jobs(tmp_path, **kw)
    assert not errors
    return [p.job for p in planned]


def _stored(
    tmp_path: Path, write=write_results, **kw
) -> tuple[FakeAws, list[attention.Job]]:
    """Captures stored with no manifest: three, or those of ``write``.

    The store is as after a run whose audit never happened.
    """
    s3, jobs = FakeAws(), _jobs(tmp_path, write, **kw)
    for job in jobs:
        store_capture(s3, job)
    return s3, jobs


def _entries(s3: FakeAws, report) -> list[dict]:
    """The job entries of the manifests that ``report`` names."""
    manifests = [json.loads(s3.objects[key]) for key in report.manifests]
    return [entry for manifest in manifests for entry in manifest["jobs"]]


def test_a_job_over_the_capture_context_is_recorded_as_excluded_and_never_sent(
    tmp_path,
) -> None:
    shortest, s3 = _jobs(tmp_path)[0].n_tokens, FakeAws()
    box = CaptureBox(s3)
    report = replay(tmp_path, box, s3, capture_max_model_len=shortest)
    assert len(report.verified) == 1 and report.over_context
    assert not set(report.over_context) & set(box.sent)
    statuses = sorted(entry["status"] for entry in _entries(s3, report))
    assert statuses == ["excluded_over_context", "verified"]


def _with_cell(cell: tuple[int, ...], value: float):
    """An edit of one ``[layer, row, head]`` cell, or of a whole row."""

    def edit(a):
        a[cell] = value
        return a

    return edit


@pytest.mark.parametrize(
    "rank, changes, word",
    [
        (1, {"rank": 0}, "meta rank"),
        (1, {"tp": 4}, "meta tp"),
        (0, {"model": NEMO}, "meta model"),
        (0, {"job_id": "s0.intens.other.q9"}, "meta job_id"),
        (0, {"layers": [0, 1, 2], "rows_shape": [3, 13, 2, 4]}, "layer"),
        (0, {"num_heads_local": 4}, "num_heads_local"),
        (0, {"rows_shape": [2, 1, 2, 4]}, "rows_shape"),
    ],
)
def test_the_audit_checks_every_meta_against_the_job_and_the_config(
    tmp_path, rank, changes, word
) -> None:
    s3, jobs = _stored(tmp_path)
    # Never downloaded by the array sample, so the meta checks must still cover
    # it.
    victim = jobs[1]
    assert victim.n_tokens - int(victim.query_start) == 13
    set_meta(s3, victim, rank, **changes)
    result = audit(s3, jobs, arrays="sample")
    reason = result.pop(victim.job_id)
    assert reason and word in reason.lower(), reason
    assert result == {jobs[0].job_id: None, jobs[2].job_id: None}


def test_arrays_all_checks_every_job_and_rejects_identical_rank_mass(
    tmp_path,
) -> None:
    s3, jobs = _stored(tmp_path)
    victim = jobs[1]  # second job of the intens run: outside the default sample
    (npz0, _), (npz1, _) = (attention.rank_keys(victim.key, r) for r in (0, 1))

    def read_npz() -> set[str]:
        keys = {call["Key"] for call in s3.sent("get_object")}
        return {key for key in keys if key.endswith(".npz")}

    store_edited(s3, victim, entropy=_with_cell((0, -1, 0), 40.0))
    # The sample never looked at its arrays.
    assert audit(s3, jobs, arrays="sample")[victim.job_id] is None
    assert npz0 not in read_npz()
    s3.calls.clear()
    reason = audit(s3, jobs)[victim.job_id]
    assert reason and "entropy" in reason.lower()
    assert read_npz() == {
        attention.rank_keys(j.key, r)[0] for j in jobs for r in range(2)
    }

    store_capture(s3, victim)
    s3.objects[npz1] = s3.objects[npz0]
    result = audit(s3, jobs)
    assert "rank 1 duplicates rank 0" in result.pop(victim.job_id)
    assert result == {jobs[0].job_id: None, jobs[2].job_id: None}
    store_edited(s3, victim, classes=lambda a: a[::-1])
    assert "classes differ" in audit(s3, jobs)[victim.job_id]
    with pytest.raises(ValueError, match="arrays must be"):
        audit(s3, jobs, arrays="some")


# A window of 2: row i = w - 2 = 0 still sees key query_start - 1, later rows
# see no prompt key.
_WINDOW = {"layers": ((2, False), (0, False))}
# Each row still sums to 1.
_BAD_MASS = {
    "mass": lambda a: a * 0 + [1.5, -0.5, 0, 0],
    "sink": lambda a: a * 0,
}


@pytest.mark.parametrize(
    "cap_kw, edit, word",
    [
        ({}, _BAD_MASS, "mass minimum"),
        ({}, _with_cell((1, 0, 1), math.log(30) + 0.2), "above the ceiling"),
        ({}, _with_cell((1, 0, 1), -0.05), "is below -"),
        ({}, _with_cell((1, 0, 1), np.inf), "inf"),
        # A global layer always sees the prompt.
        ({}, _with_cell((1, -1, 0), np.nan), "nan"),
        (_WINDOW, _with_cell((0, 0, 0), np.nan), "row 0"),
        (_WINDOW, _with_cell((0, 1, 1), 0.25), "row 1"),  # no key seen
        # NaN, mass > 0.
        (_WINDOW, {"mass": _with_cell((0, 1, 0, 0), 1e-4)}, "prompt_entropy"),
        (_WINDOW, None, "no prompt_entropy"),
        (_WINDOW, lambda a: a[:, :, :1], "shape"),
    ],
)
def test_the_mass_audit_rejects_a_value_the_geometry_forbids(
    tmp_path, cap_kw, edit, word
) -> None:
    """An ``edit`` that is not a dict is one of ``prompt_entropy``."""
    job, s3 = _jobs(tmp_path)[0], FakeAws()
    assert job.query_start == 30  # the log of it is the ceiling
    cap = job_capture(job, **cap_kw)
    store_capture(s3, job, cap)
    assert audit(s3, [job]) == {job.job_id: None}
    edits = edit if isinstance(edit, dict) else {"prompt_entropy": edit}
    store_edited(s3, job, cap, **edits)
    reason = audit(s3, [job])[job.job_id]
    assert reason and word in reason.lower(), reason
    assert "mass" in word or "prompt_entropy" in reason, reason


def test_the_mass_audit_accepts_the_extremes_and_an_old_version(
    tmp_path,
) -> None:
    job, s3 = _jobs(tmp_path)[0], FakeAws()
    q, two_global = int(job.query_start), ((0, False), (0, False))
    windowed = job_capture(job, **_WINDOW)["prompt_entropy"][0]
    assert np.isnan(windowed[1:]).all() and not np.isnan(windowed[0]).any()
    # The first two heads attend uniformly: each entropy is on its ceiling.
    uniform = job_capture(job, scale=(0.0, 0.0, 1.0, 1.0), layers=two_global)
    highest = uniform["prompt_entropy"].max()
    assert highest == pytest.approx(math.log(q), abs=2e-3)
    # Some rows' prompt mass underflows float16 to 0 while its entropy stays
    # well defined.
    drowned = job_capture(job, boost=20.0)
    assert (drowned["mass"][..., :3].sum(-1) == 0).any()
    assert np.isfinite(drowned["prompt_entropy"]).all()
    peaked = job_capture(job, scale=25.0)  # one key holds nearly every row
    for cap in (uniform, drowned, peaked):
        store_capture(s3, job, cap)
        assert audit(s3, [job]) == {job.job_id: None}
    # Row i attends query_start + i + 1 keys, so its entropy is at most the log
    # of that.
    above = _with_cell((1, 0, 1), math.log(q + 2) + 0.2)
    store_edited(s3, job, uniform, entropy=above)
    assert "exceeds the ceiling" in audit(s3, [job])[job.job_id]
    # Version 1 has no prompt entropy: valid unless version 2 is required.
    store_edited(s3, job, version=1, prompt_entropy=None)
    assert audit(s3, [job]) == {job.job_id: None}
    assert "capture_version" in audit(s3, [job], capture_version=2)[job.job_id]
    store_capture(s3, job, version=1)
    assert audit(s3, [job])[job.job_id].startswith(
        "rank 0: npz holds prompt_entropy but the meta names"
    )


def _mixed_store(tmp_path: Path) -> tuple[FakeAws, list[attention.Job]]:
    """Six stored jobs over two seeds, two of them bad.

    One has a bad meta, one has a bad array outside the sample.
    """
    s3, jobs = _stored(tmp_path, _two_seeds)
    # Written here: ``rank`` is also the name of a parameter of ``set_meta``.
    meta_key = attention.rank_keys(jobs[1].key, 1)[1]
    meta = json.loads(s3.objects[meta_key]) | {"rank": 0}
    s3.objects[meta_key] = json.dumps(meta).encode()
    store_edited(s3, jobs[5], **_BAD_MASS)
    return s3, jobs


@pytest.mark.parametrize("arrays, bad", [("all", [1, 5]), ("sample", [1])])
def test_a_threaded_audit_gives_the_sequential_result_on_a_client_per_thread(
    tmp_path, arrays, bad
) -> None:
    s3, jobs = _mixed_store(tmp_path)
    runs = []

    def new_client(clients):
        client = FakeAws(s3.objects)
        clients.append(client)
        return client

    for workers in (1, 4):
        clients: list[FakeAws] = []
        factory = functools.partial(new_client, clients)
        kw = {"arrays": arrays, "factory": factory, "workers": workers}
        # An iterator, which is read only once, is audited in full too.
        verdicts = list(audit(s3, iter(jobs), **kw).items())
        assert 1 <= len(clients) <= workers and all(c.calls for c in clients)
        read = (c["Key"] for x in clients for c in x.sent("get_object"))
        runs.append((verdicts, sorted(read)))
    assert runs[0] == runs[1], "the same verdicts, order and downloads"
    verdicts = runs[0][0]
    assert [job_id for job_id, _ in verdicts] == [job.job_id for job in jobs]
    assert [i for i, (_, reason) in enumerate(verdicts) if reason] == bad


def test_an_audit_refuses_a_bad_thread_count_and_raises_what_the_factory_does(
    tmp_path,
) -> None:
    s3, jobs = _mixed_store(tmp_path)
    for workers in (0, -1, True, 2.0):
        with pytest.raises(ValueError, match="workers"):
            audit(s3, jobs, workers=workers)
    expired = raiser(RuntimeError("credentials expired"))
    with pytest.raises(RuntimeError, match="credentials expired"):
        audit(s3, jobs, factory=expired, workers=3)  # no verdict on any job


@pytest.mark.parametrize(
    "failure, access",
    [
        (client_error("ExpiredToken", "GetObject"), True),
        (client_error("AccessDenied", "GetObject"), True),
        (client_error("SlowDown", "GetObject"), True),
        (EndpointConnectionError(endpoint_url="https://s3"), True),
        (client_error("NoSuchKey", "GetObject"), False),
    ],
)
def test_an_unreadable_store_stops_the_audit_instead_of_failing_the_capture(
    tmp_path, monkeypatch, failure, access
) -> None:
    """An expired session must not be written as audit_failed.

    The manifest it would be written into is append-only.
    """
    s3, jobs = _stored(tmp_path)
    get, stem = s3.get_object, jobs[1].key.removesuffix("npz")

    def get_object(**kw):
        if kw["Key"].startswith(stem):
            raise failure
        return get(**kw)

    monkeypatch.setattr(s3, "get_object", get_object)
    if access:
        with pytest.raises(type(failure)) as caught:
            audit(s3, jobs)
        assert caught.value is failure
    else:
        result = audit(s3, jobs)
        assert "audit raised ClientError" in result[jobs[1].job_id]
        assert result[jobs[0].job_id] is None


# (window, has_sink) per layer; windows 6 and 10 are below the first Gemma
# job's query_start.
_SYNTH_LAYERS = ((0, False), (6, False), (0, True), (10, True))
_IS_GLOBAL = np.reshape([w == 0 for w, _ in _SYNTH_LAYERS], (4, 1, 1))
# Head 1 of layer 0. It is peaked: doubled it stays in range and is too large.
_PEAKED = np.arange(8).reshape(4, 1, 2) == 1
_CELL = r"\(layer \d+, row \d+, head \d+\)"
_BOUND = (
    f"prompt_entropy fails the chain-rule .* at {_CELL}: m \\* prompt_entropy "
    "= .* is {} the bound .* derived from entropy"
)
_BELOW, _ABOVE, _EITHER = map(
    _BOUND.format, ("below", "above", "(above|below)")
)
_BOTH = (0.0, 3.0)


@pytest.mark.parametrize(
    "edit, boosts, pattern",
    [
        # The first four keep the shape, the NaN pattern and the global ceiling.
        (lambda pe, _: pe * 0.5, _BOTH, _BELOW),
        (lambda pe, _: pe[:, :, ::-1], _BOTH, _EITHER),
        (lambda pe, _: np.where(_IS_GLOBAL, 1.0, pe), _BOTH, _EITHER),
        # Hits a window ceiling first.
        (lambda pe, _: pe * 0 + 1.0, _BOTH, f"prompt_entropy .*{_CELL}"),
        (
            lambda pe, _: np.where(
                _PEAKED, np.minimum(pe * 2, math.log(30)), pe
            ),
            (0.0,),
            _ABOVE,
        ),
        # Row 0 of layer 1 (window 6) sees at most 5 prompt keys, so its ceiling
        # is ln(5), not ln(30).
        (
            lambda pe, _: _with_cell((1, 0), math.log(5) + 0.5)(pe),
            (0.0,),
            r"\(layer 1, row 0, head 0\) is above the ceiling .*window 6",
        ),
        # The whole-row entropy copied into a global layer: caught where
        # responses hold much of the mass.
        (
            lambda pe, entropy: np.concatenate([entropy[:1], pe[1:]]),
            (3.0,),
            "chain-rule .*layer 0",
        ),
    ],
    ids="halved shuffled global constant doubled ceiling copied".split(),
)
def test_the_audit_names_the_rule_and_the_cell_of_a_wrong_prompt_entropy(
    tmp_path, edit, boosts, pattern
) -> None:
    """``edit`` takes a rank's ``prompt_entropy`` and ``entropy``."""
    job = _jobs(tmp_path)[0]
    assert job.query_start == 30

    def corrupt(blob):
        arrays = np.load(io.BytesIO(blob))
        pe = arrays["prompt_entropy"].astype(np.float64)
        pe = edit(pe, arrays["entropy"]).astype(np.float16)
        return edit_npz(blob, prompt_entropy=pe)

    for boost, seed in product(boosts, range(4)):
        # Heads alternate between flat and peaked rows, so that they differ
        # clearly.
        kw = {"layers": _SYNTH_LAYERS, "boost": boost, "scale": (0.3, 4.0)}
        cap, s3 = job_capture(job, seed, **kw), FakeAws()
        store_capture(s3, job, cap)
        assert audit(s3, [job], layers=4) == {job.job_id: None}
        store_capture(s3, job, cap, corrupt=lambda _, blob: corrupt(blob))
        reason = audit(s3, [job], layers=4)[job.job_id]
        assert reason and re.search(pattern, reason), (boost, seed, reason)


def _ci_stats(values, seeds):
    label = "/m/deduction/horn/x/m64/lem/s{}.rep{}"
    return {
        "prompt_entropy_per_job": list(values),
        "prompt_entropy_global_per_job": list(values),
        "job_labels": [label.format(s, i) for i, s in enumerate(seeds)],
    }


def test_entropy_ci_resamples_seeds_not_responses() -> None:
    """A draw of whole seeds has mean 0, 0.5 or 1.

    The data are two seeds of 100 responses, all 0 and all 1.
    """
    stats = _ci_stats([0.0] * 100 + [1.0] * 100, [1] * 100 + [2] * 100)
    # Resampling the 200 responses would give about [0.43, 0.57].
    assert ar.entropy_ci(stats, n_boot=2000) == (0.5, 0.0, 1.0, 200, 2)


def test_entropy_ci_is_reproducible_weights_responses_refuses_bad_arguments():
    stats = _ci_stats([1.0, 1.0, 1.0, 4.0, math.nan], [1, 1, 1, 2, 3])
    first, again = (ar.entropy_ci(stats, n_boot=500) for _ in range(2))
    assert first == again
    mean, lower, upper, n, n_seeds = first
    # The mean over the four defined responses, not over the two seed means
    # (2.5).
    assert mean == pytest.approx(1.75) and (n, n_seeds) == (4, 2)
    assert 1.0 <= lower <= mean <= upper <= 4.0
    undefined = ar.entropy_ci(_ci_stats([math.nan], [1]))
    assert all(math.isnan(v) for v in undefined[:3])
    same = _ci_stats([2.5] * 6, [1, 1, 2, 2, 3, 3])
    interval = ar.entropy_ci(same, layers="global", n_boot=200)[:3]
    assert interval == (2.5, 2.5, 2.5)
    for name, bad in (
        ("stat", "mass"),
        ("layers", "window"),
        ("n_boot", 0),
        ("level", 1.0),
    ):
        with pytest.raises(ValueError):
            ar.entropy_ci(same, **{name: bad})


def test_job_seed_reads_the_label_of_either_study() -> None:
    induction = f"/m/induction/{GEMMA}/seed=12/extens--{STAMP_A}/q3"
    assert ar.job_seed(induction) == 12
    assert ar.job_seed(f"/m/deduction/horn/{GEMMA}/m64/tjunk/s187.rep2") == 187
    with pytest.raises(ValueError, match="no seed"):
        ar.job_seed("/m/somewhere/q3")


def test_write_manifest_never_replaces_a_key(monkeypatch) -> None:
    monkeypatch.setattr(ar, "format_run_ts", lambda _now: "fixed")
    # The listing shows the key: refused before any put. Then it does not (a
    # racing writer): S3 answers 412.
    s3 = FakeAws({"p/run/manifest--fixed.json": b"{}"})
    with pytest.raises(FileExistsError):
        ar.write_manifest(s3, "b", "p/run/", {"jobs": []})
    monkeypatch.setattr(s3, "list_objects_v2", lambda **_: {"Contents": []})
    with pytest.raises(FileExistsError):
        ar.write_manifest(s3, "b", "p/run/", {"jobs": []})
    assert not s3.puts
    key = ar.write_manifest(s3, "b", "p/other/", {"jobs": []})
    assert key == "p/other/manifest--fixed.json"
    assert s3.sent("put_object")[0]["IfNoneMatch"] == "*"
    # Any other S3 error still surfaces unchanged.
    denied = client_error("AccessDenied", "PutObject")
    monkeypatch.setattr(s3, "put_object", raiser(denied))
    with pytest.raises(ClientError):
        ar.write_manifest(s3, "b", "p/new/", {"jobs": []})


def test_write_manifest_refuses_a_value_json_cannot_encode() -> None:
    s3, jobs = FakeAws(), [{"gate_max_rel": np.float32(0.01)}]
    with pytest.raises(TypeError, match="float32 is not JSON serializable"):
        ar.write_manifest(s3, "b", "p/run/", {"jobs": jobs})
    assert not s3.puts


@pytest.mark.parametrize(
    "kw, script",
    [
        ({"attn_exc": KeyboardInterrupt()}, ()),
        ({"attn_exc": RuntimeError("box unreachable")}, ()),
        # A spot request can land a box and then fail, so termination runs for
        # provisioning too.
        (
            {"provision_exc": RuntimeError("spot request failed after launch")},
            (),
        ),
        # The capture error stays the raised one when the shutdown also fails.
        ({"attn_exc": RuntimeError("box unreachable")}, _DENIED),
        # Ctrl-C during the graceful shutdown escapes before the termination,
        # which is tried again.
        ({}, (KeyboardInterrupt(), None)),
        ({}, (KeyboardInterrupt(), RuntimeError("terminate failed"))),
    ],
)
def test_the_box_is_shut_down_however_the_capture_ends_and_nothing_is_audited(
    tmp_path, monkeypatch, caplog, kw, script
) -> None:
    """The first error is raised as it is; a failed shutdown is logged.

    The retry after an interrupt skips the termination waiter and ignores
    SIGINT, so a second Ctrl-C cannot cut it short.
    """
    s3, box = _replay_fakes(tmp_path, shutdown_script=script, **kw)
    audited = AssertionError("audited a failed capture")
    monkeypatch.setattr(ar, "audit_captures", raiser(audited))
    before, error = signal.getsignal(signal.SIGINT), [*kw.values(), *script][0]
    with caplog.at_level(logging.ERROR), pytest.raises(type(error)) as caught:
        replay(tmp_path, box, s3)
    assert caught.value is error
    calls, shutdowns = _lifecycle(), [{"wait": True, "sigint": before}]
    if "provision_exc" in kw:
        del calls[1]
    if not kw:  # interrupted: one retry
        calls.append("shutdown")
        shutdowns.append({"wait": False, "sigint": signal.SIG_IGN})
    assert box.calls == calls and box.shutdowns == shutdowns
    assert signal.getsignal(signal.SIGINT) == before
    failures = [str(e) for e in script if isinstance(e, RuntimeError)]
    assert all(failure in caplog.text for failure in failures)
    assert not any("manifest--" in key for key in s3.objects)


def test_box_is_shut_down_before_audit_reads_s3_and_before_manifests(
    tmp_path, monkeypatch
) -> None:
    """The box must not idle and bill during the audit.

    The audit downloads every array.
    """
    s3, box = _replay_fakes(tmp_path)
    # One log: the box appends strings, S3 (operation, arguments).
    s3.calls = events = box.calls = []
    real = ar.audit_captures
    monkeypatch.setattr(
        ar,
        "audit_captures",
        lambda *a, **kw: events.append("audit") or real(*a, **kw),
    )
    report = replay(tmp_path, box, s3)
    assert events.count("shutdown") == events.count("audit") == 1
    shut, audited = events.index("shutdown"), events.index("audit")
    assert shut < audited
    assert not any(isinstance(e, tuple) for e in events[shut:audited])
    # Every array (3 jobs x 2 ranks) is read, and the manifests are written,
    # after the audit began.
    reads = [e[1]["Key"] for e in events[audited:] if e[0] == "get_object"]
    puts = [
        i
        for i, e in enumerate(events)
        if e[0] == "put_object" and "manifest--" in e[1]["Key"]
    ]
    assert sum(key.endswith(".npz") for key in reads) == 6
    assert len(report.verified) == 3
    assert len(puts) == 2 and min(puts) > audited


@pytest.mark.parametrize(
    "script, written", [(_DENIED, 2), ((), 1), (_DENIED, 0)]
)
def test_a_failed_shutdown_or_manifest_keeps_the_report_and_the_manifests(
    tmp_path, monkeypatch, caplog, script, written
) -> None:
    """The shutdown fails or not; ``written`` manifest puts of 2 succeed.

    A failed shutdown is raised after the audit, with the whole report.
    """
    s3, box = _replay_fakes(tmp_path, shutdown_script=script)
    # ``wraps`` answers a call whose side effect is DEFAULT.
    denied = repeat(OSError("manifest PUT denied"))
    writes = chain([DEFAULT] * written, denied)
    flaky_write = Mock(wraps=ar.write_manifest, side_effect=writes)
    monkeypatch.setattr(ar, "write_manifest", flaky_write)
    if script:
        with pytest.raises(ar.ShutdownFailed, match=str(script[0])) as caught:
            replay(tmp_path, box, s3)
        assert caught.value.__cause__ is script[0]
        report = caught.value.report
    else:
        report = replay(tmp_path, box, s3)
    assert len(report.verified) == 3
    assert not report.failed and not report.audit_failures
    assert report.instance_type == "p5.48xlarge"
    assert report.manifests == [k for k in s3.objects if "manifest--" in k]
    assert len(report.manifests) == written
    if written == 2:
        assert report.manifest_error is None
    else:
        assert "manifest PUT denied" in report.manifest_error
        assert (
            f"writing the manifests failed after {written} were written; the "
            "capture results are kept on the report: OSError: manifest PUT "
            "denied"
        ) in caplog.text
    assert box.calls == _lifecycle()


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
        pytest.raises(ar.ShutdownFailed, match=str(_DENIED[0])) as caught,
    ):
        replay(tmp_path, box, s3)
    assert caught.value.report.model == GEMMA
    # Both failures are logged: the shutdown at once, the audit when it raised.
    assert "TerminateInstances denied" in caplog.text
    assert "audit read failed" in caplog.text
    assert box.calls.index("shutdown") < box.calls.index("audit")
    # Raised as it is when the box is down.
    clean = CaptureBox(FakeAws())
    with pytest.raises(OSError, match="audit read failed"):
        replay(tmp_path, clean, clean.s3)
    assert clean.calls[-1] == "shutdown"


def test_the_default_s3_client_signs_the_no_overwrite_condition(
    monkeypatch,
) -> None:
    """SigV2, boto3's default for presigning S3, drops IfNoneMatch."""
    set_fake_key(monkeypatch)
    key = "bedrock-trio/attention/induction/m/seed=0/intens--t/q0.r0.npz"
    url = objects.presign_put(
        ar._default_s3_factory(), ar.BUCKET, key, "application/octet-stream", 60
    )
    (signed,) = parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"]
    assert "if-none-match" in signed.split(";"), url


# the intens rules; related_intens adds more before the question
RULES = "Every 2 positions write ab.\n"
QUESTION = "\nQuestion: next?"
ASKED = RULES + QUESTION
GOOD = RULES + "Every 4 positions write mk.\n  \t" + QUESTION


def test_related_intens_pad_is_the_added_lines_and_trailing_whitespace(
    tmp_path: Path,
) -> None:
    head = RULES + "Every 4 positions write mk.\n" * 3 + "  \t"
    questions = (QUESTION, "\nQuestion: and then?")
    write = functools.partial(write_run, tmp_path, model=DSV31)
    write("intens", [RULES + q for q in questions])
    write("related_intens", [head + q for q in questions])
    write("noise_intens", ["ab" + PAD + "c"])

    def jobs(tok=None):
        planned, errors = build_jobs(tmp_path, model=DSV31, tok=tok)
        assert errors == []
        return {(p.run.arm, p.mark_index): p for p in planned}

    planned, lo, hi = jobs(), len(RULES), len(head)
    note = (
        "pad span by construction: {} tokens class 1, "
        "{} straddle an edge of the span"
    )
    for idx, question in enumerate(questions):
        item, query = planned[("related_intens", idx)], head + question
        # One token per character after two template tokens. Class 1 is the pad
        # and nothing else; outside it, whitespace is 2 and every visible
        # character 0.
        assert list(item.job.classes[2 : 2 + len(query)]) == [
            1 if lo <= i < hi else 2 if ch.isspace() else 0
            for i, ch in enumerate(query)
        ]
        assert note.format(hi - lo, 0) in item.notes
    assert planned[("noise_intens", 0)].job.classes.count(1) == len(PAD)
    assert 1 not in planned[("intens", 0)].job.classes
    # "\t" and the question's newline as one token: it crosses the pad's end, so
    # it is class 2 and counted.
    item = jobs(CharTokenizer(DS_SPECIALS + ("\t\n",)))[("related_intens", 0)]
    assert item.job.classes[2 + lo : 3 + hi - 1] == (1,) * (hi - lo - 1) + (2,)
    assert note.format(hi - lo - 1, 1) in item.notes


def test_a_related_intens_mark_pairs_with_its_own_seed_and_question(
    tmp_path: Path,
) -> None:
    write = functools.partial(write_run, tmp_path, model=DSV31)
    other = "Every 9 positions write zz.\n"
    # Seed 0: question 1 of intens has other rules than the related mark. Seed
    # 1: other rules in both.
    write("intens", [ASKED, other + QUESTION])
    write("related_intens", [GOOD, GOOD])
    intens = write("intens", [other + QUESTION], seed=1)
    write("related_intens", [GOOD.replace(RULES, other)], seed=1)
    planned, errors = build_jobs(tmp_path, model=DSV31)
    related = [p for p in planned if p.run.arm == "related_intens"]
    assert [(p.run.seed, p.mark_index) for p in related] == [(0, 0), (1, 0)]
    (error,) = errors
    assert "#q1: " in error
    assert error.endswith("does not start with the intens query's rules")
    intens.unlink()  # seed 0's intens run must not stand in for seed 1's
    planned, (error,) = build_jobs(tmp_path, model=DSV31, seeds=[1])
    assert planned == [] and "no intens run for seed 1" in error


@pytest.mark.parametrize(
    "intens, related, reason",
    [
        (None, [GOOD], "no intens run for seed 0"),
        ([ASKED], [GOOD, GOOD], "question 1 is missing from the intens run"),
        (
            [ASKED],
            ["Every 5 positions write qq.\n" + QUESTION],
            "does not start with the intens query's rules",
        ),
        ([ASKED], [ASKED], "empty pad"),
        (
            [ASKED],
            [RULES + "no question here"],
            "no '\\nQuestion:' after the rules",
        ),
    ],
)
def test_related_intens_mark_with_no_usable_intens_query_is_an_error_not_a_job(
    tmp_path: Path, intens, related, reason: str
) -> None:
    """The last related mark is the bad one; every one before it still plans."""
    if intens is not None:
        write_run(tmp_path, "intens", intens, model=DSV31)
    path = write_run(tmp_path, "related_intens", related, model=DSV31)
    write_run(tmp_path, "noise_intens", ["ab" + PAD + "c"], model=DSV31)
    planned, errors = build_jobs(tmp_path, "p", model=DSV31)
    good = [p.mark_index for p in planned if p.run.arm == "related_intens"]
    bad = len(related) - 1
    assert good == list(range(bad))
    (error,) = errors
    assert f"{path.name}#q{bad}: " in error and reason in error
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
    ids = [job.job_id for job in jobs]
    # An old capture, audited as version 1.
    store_edited(s3, jobs[0], version=1, prompt_entropy=None)
    set_meta(s3, jobs[1], 0, n_tokens=999)
    # The state the function exists to repair.
    assert _mirror_and_read(s3, tmp_path / "before") == {}
    with caplog.at_level(logging.WARNING):
        report = audit_existing(tmp_path, s3)
    assert report.verified == [ids[0], ids[2]]
    assert list(report.audit_failures) == [ids[1]]
    assert "n_tokens" in report.audit_failures[ids[1]]
    assert report.instance_type is None and report.manifest_error is None
    assert not report.partial and not report.skipped_existing
    assert report.not_captured == 0
    # One manifest per run folder, marked post hoc, with the captures' own tp
    # and mode.
    stored = [key for key in s3.objects if "manifest--" in key]
    assert sorted(report.manifests) == sorted(stored) and len(stored) == 2
    expected = {
        "post_hoc_audit": True,
        "tp": 2,
        "mode": "mass",
        "model": GEMMA,
        "instance_type": None,
    }
    for key in stored:
        manifest = json.loads(s3.objects[key])
        assert {name: manifest[name] for name in expected} == expected
    entries = {entry["job_id"]: entry for entry in _entries(s3, report)}
    assert [entries[i]["mark_index"] for i in ids] == [0, 1, 0]
    good, bad, also_good = (entries[i]["status"] for i in ids)
    assert good == also_good == "verified"
    assert bad.startswith("audit_failed: rank 0: meta n_tokens")
    # The plan guessed tp=8; the capture's own meta says 2, and the log says the
    # meta won.
    assert "capture meta says tp=2" in caplog.text
    after = _mirror_and_read(s3, tmp_path / "after")
    assert after["intens"]["jobs"] == after["noise_intens"]["jobs"] == 1
    assert after["intens"]["skipped_unverified"] == 1


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_skips_only_jobs_with_an_audit_outcome(tmp_path) -> None:
    s3, jobs = _stored(tmp_path)
    folders = [job.key.rsplit("/", 1)[0] + "/" for job in jobs]
    # A later replay listed job 1 as stored without auditing it, so it still
    # needs an audit.
    for folder, statuses in (
        (folders[0], {0: "verified", 1: "skipped_existing"}),
        (folders[2], {2: "audit_failed: rank 0: an old verdict"}),
    ):
        entries = [
            {"job_id": jobs[i].job_id, "status": status}
            for i, status in statuses.items()
        ]
        manifest = json.dumps({"jobs": entries}).encode()
        s3.objects[folder + "manifest--earlier.json"] = manifest
    report = audit_existing(tmp_path, s3)
    skipped = sorted([jobs[0].job_id, jobs[2].job_id])
    assert sorted(report.skipped_existing) == skipped
    assert report.verified == [jobs[1].job_id]
    # Only the intens run had something to audit, so only it gets a new
    # manifest.
    (written,) = report.manifests
    assert written.startswith(folders[0])


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_finds_manifests_under_a_prefix_with_glob_characters(
    tmp_path,
) -> None:
    prefix = "run[1]/a*b"
    s3, jobs = _stored(tmp_path, prefix=prefix)
    s3.bucket, uri = "bucket", f"s3://bucket/{prefix}"
    kw = {"s3_client_factory": lambda: s3, **stubs()}
    first = ar.audit_existing(GEMMA, tmp_path, uri, **kw)
    again = ar.audit_existing(GEMMA, tmp_path, uri, **kw)
    ids = sorted(job.job_id for job in jobs)
    assert ids and sorted(first.verified) == ids
    assert sorted(again.skipped_existing) == ids and not again.verified


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_keeps_finished_folders_and_touches_only_chosen_seeds(
    tmp_path, monkeypatch
) -> None:
    s3, jobs = _stored(tmp_path, _two_seeds)
    outcomes = chain([DEFAULT, RuntimeError("boom")], repeat(DEFAULT))
    second_explodes = Mock(wraps=ar.audit_captures, side_effect=outcomes)
    with monkeypatch.context() as patch:
        patch.setattr(ar, "audit_captures", second_explodes)
        with pytest.raises(RuntimeError, match="boom"):
            audit_existing(tmp_path, s3, seeds=[1])
    (done,) = s3.puts
    finished = [e["job_id"] for e in json.loads(s3.objects[done])["jobs"]]
    ids = sorted(job.job_id for job in jobs)
    seed0, seed1 = ([i for i in ids if i.startswith(s)] for s in ("s0.", "s1."))
    # The rerun resumes: the finished folder is skipped, the other one is
    # audited.
    resumed = audit_existing(tmp_path, s3, seeds=[1])
    assert finished and sorted(finished + resumed.verified) == seed1
    assert resumed.plan.jobs == 3
    assert sorted(resumed.skipped_existing) == sorted(finished)
    assert all("seed=1/" in key for key in s3.puts)
    rest = audit_existing(tmp_path, s3)
    assert len(rest.verified) == 3 and sorted(rest.verified) == seed0
    assert sorted(rest.skipped_existing) == seed1


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_keeps_report_without_manifest_and_never_audits_twice(
    tmp_path, monkeypatch, caplog
) -> None:
    s3, jobs = _stored(tmp_path)
    ids = [job.job_id for job in jobs]
    denied = raiser(RuntimeError("manifest PUT denied"))
    with monkeypatch.context() as patch:
        # An audit writes nothing but manifests.
        patch.setattr(s3, "put_object", denied)
        report = audit_existing(tmp_path, s3)
    assert "manifest PUT denied" in report.manifest_error
    # The log names the folder of the run, also when no client can be built.
    folder = jobs[0].key.rsplit("/", 1)[0] + "/"
    failed = (
        f"writing the manifest of {folder} failed after 0 were written; no "
        "further run is audited: RuntimeError: "
    )
    assert f"{failed}manifest PUT denied" in caplog.text
    # Clients: the listing's, the one audit worker's, the manifest's.
    clients = Mock(side_effect=[s3, s3, RuntimeError("no client")])
    kw = {"s3_client_factory": clients, "workers": 1, **stubs()}
    ar.audit_existing(GEMMA, tmp_path, S3_URI, **kw)
    assert f"{failed}no client" in caplog.text
    assert report.manifests == [] and report.verified == ids[:2]
    assert not any("manifest--" in k for k in s3.objects)
    audit_existing(tmp_path, s3)
    puts = list(s3.puts)
    again = audit_existing(tmp_path, s3)
    assert not again.verified and not again.audit_failures
    assert not again.manifests and s3.puts == puts
    assert sorted(again.skipped_existing) == sorted(ids)
    assert all(again.skipped_existing.values())


@pytest.mark.usefixtures("no_ec2")
def test_audit_existing_refuses_bad_arguments_and_an_unreadable_manifest(
    tmp_path,
) -> None:
    s3, jobs = _stored(tmp_path)
    for kw, error, word in (
        ({"arrays": "every"}, ValueError, "arrays"),
        ({"workers": 0}, ValueError, "workers"),
        # A stored capture is audited in its own mode.
        ({"mode": "mass"}, TypeError, "keyword argument"),
        ({"seed": [0]}, TypeError, "keyword argument"),
    ):
        with pytest.raises(error, match=word):
            audit_existing(tmp_path, s3, **kw)
    assert audit_existing(tmp_path, s3, seeds=[]).plan.jobs == 0
    assert not s3.calls
    folder = jobs[2].key.rsplit("/", 1)[0]
    s3.objects[f"{folder}/manifest--broken.json"] = b"not json"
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
    # A partial or absent job must not appear in a manifest.
    recorded = {entry["job_id"] for entry in _entries(s3, report)}
    assert recorded == {jobs[1].job_id}
    # The partial job is audited by nobody, so it is still not readable.
    assert _mirror_and_read(s3, tmp_path / "mirror")["intens"]["jobs"] == 1
