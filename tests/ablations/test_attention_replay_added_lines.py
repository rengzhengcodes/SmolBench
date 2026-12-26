"""Labelling the added lines of a deduction (Horn) prompt as class 1.

The tests run offline.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest

from smolbench.deduction.horn import render as horn_render
from smolbench.deduction.horn.theory import Theory
from smolbench.experiments import attention, attention_analysis
from tests.fakes import (
    CONFIG,
    DS_SPECIALS,
    DSV31,
    GEMMA,
    GEMMA_SPECIALS,
    NEMO,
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
    synthetic_capture,
    write_rows,
)

ar = attention_replay()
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
    offsets = tok.encode_offsets(text)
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
    offsets = tok.encode_offsets(r.prompt_text)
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
        ar._HornRowError, match="disagree"
    ):  # one library line more than the theory shows
        locate(query.replace("## Library\n", "## Library\nextra\n"))
    # A lemma line that differs from the lem arm's line in the same position.
    lines = query.split("\n")
    head = lines.index("## Library")
    starts = [sum(len(x) + 1 for x in lines[:i]) for i in range(len(lines))]
    lines[
        next(i for i in range(head + 1, len(lines)) if starts[i] not in added)
    ] = "zzz(x) → yyy(x)"
    with pytest.raises(ar._HornRowError, match="lemma lines"):
        locate("\n".join(lines))
    with pytest.raises(ar._HornRowError, match="arm 'nope'"):
        locate(query, "nope")
    (seed_dir / "theory.json").unlink()
    with pytest.raises(ar._HornRowError, match="theory.json not found"):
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
    with pytest.raises(
        ar._HornRowError, match="first difference at lemma line 1;"
    ):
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
