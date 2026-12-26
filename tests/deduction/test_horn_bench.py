"""Generator invariants, certificates, checker behaviour and arm matching."""

import json
import subprocess
import sys

import pytest

from smolbench.deduction.horn.checker import (
    certify,
    closure,
    designed_proof,
    parse,
    verify,
)
from smolbench.deduction.horn.cli import (
    build_theory,
    main as cli_main,
    write_seed,
)
from smolbench.deduction.horn.render import (
    ALL_ARMS,
    ARMS,
    LEMMA_TAG,
    MARKED_NOTE,
    USABLE_TREE_ARMS,
    Rendered,
    Tokenizer,
    arm_keys,
    render,
)
from smolbench.deduction.horn.theory import Theory, generate
from tests._paths import REPO_ROOT


@pytest.fixture(name="tok", scope="module")
def fixture_tok() -> Tokenizer:
    return Tokenizer()


def _step(rule: dict, c: str) -> str:
    return f"derive {rule["head"]}({c}) from " + ", ".join(
        f"{b}({c})" for b in rule["body"]
    )


@pytest.mark.parametrize("seed", range(6))
def test_theory_invariants(seed):
    th = generate(seed, m=3, height=3, n_extra=30)
    assert generate(seed, m=3, height=3, n_extra=30).to_json() == th.to_json()
    assert (
        generate(seed + 1, m=3, height=3, n_extra=30).to_json() != th.to_json()
    )
    rules = list(th.rules.values())
    assert th.constant not in {
        name for r in rules for name in (r.head, *r.body)
    }
    assert all(1 <= len(set(r.body)) == len(r.body) <= 2 for r in rules)
    assert len({(r.head, frozenset(r.body)) for r in rules}) == len(rules)
    assert {r.kind for r in rules} == {"lemma", "axiom"} and sorted(
        th.order
    ) == sorted(th.rules)
    assert [lm.role for lm in th.library] == ["chain"] * 3 + ["open"] * 30
    heads = [lk.head for lk in th.links]
    assert th.goal == heads[-1] and all(
        heads[i] in lk.body for i, lk in enumerate(th.links[1:])
    )
    assert len(th.facts) == th.m + 1 and set(th.facts) <= {
        b for lk in th.links for b in lk.body
    }
    derivable = closure(th.lemmas(), set(th.facts))
    for lm in th.library:
        assert {
            pred
            for path, pred in lm.node_pred.items()
            if len(path) == lm.height
        } == set(lm.body)
        assert set(lm.body) <= derivable
        tree = th.tree(lm.index)
        assert len(tree) == 2**th.height - 1 and (
            tree[0].head,
            tree[0].depth,
        ) == (lm.head, 0)
        assert lm.head in closure(tree, set(lm.body))
    # the chain alone proves the goal, and an alternative gives it a second
    # route
    assert th.goal in closure(th.lemmas()[: th.m], set(th.facts))
    assert any(lm.role == "open" and lm.head == th.goal for lm in th.library)


def test_the_alternative_count_is_exact_and_a_rung_follows_from_m(tok):
    for seed in range(4):
        assert [
            generate(seed, m=4, n_extra=n).n_extra for n in (1, 5, 11, 60)
        ] == [1, 5, 11, 60]
    sizes = []
    for m in (3, 12, 48):
        th = build_theory(1, m=m)
        assert (
            th.n_extra == 5 * m
            and len(th.library) == 6 * m
            and len(th.tree_keys()) == 3 * 6 * m
        )
        assert {lm.height for lm in th.library} == {2}
        sizes.append(render(th, "lem", tok).n_tokens)
    assert sizes == sorted(set(sizes))
    th = build_theory(2, m=4, alt_per_lemma=0)
    assert th.n_extra == 0 and certify(th, render(th, "both", tok)).ok


def test_a_theory_short_of_alternatives_is_refused():
    message = "seed 56: only 2 of 3 open alternatives found in 200 draws"
    with pytest.raises(ValueError, match=message):
        generate(56, m=1, n_extra=3)


def test_a_rung_with_a_fractional_alternative_count_is_refused():
    with pytest.raises(ValueError, match="0.5 [*] 3 is not a whole number"):
        build_theory(1, m=3, alt_per_lemma=0.5)


@pytest.mark.parametrize(
    "seed,height,n_extra", [(0, 2, 8), (1, 2, 8), (2, 3, 6), (11, 2, 40)]
)
def test_every_arm_certifies_and_matches_both(seed, height, n_extra, tok):
    """Every arm keeps the lemma route and ``both``'s lines.

    Every arm (``rep`` aside) also keeps ``both``'s tokens and lemma positions.
    """
    th = generate(seed, m=4, height=height, n_extra=n_extra)
    lem, both = render(th, "lem", tok), render(th, "both", tok)
    slots = len(th.tree_keys())
    assert both.n_rules == lem.n_rules + slots
    for arm in ALL_ARMS:
        r = render(th, arm, tok)
        assert render(th, arm, tok).prompt == r.prompt  # deterministic
        cert = certify(th, r)
        assert cert.ok, (arm, cert.reasons)
        assert cert.min_steps == cert.designed_steps == th.m
        short, long = (
            verify(th, r, "\n".join(designed_proof(th, route)))
            for route in ("short", "long")
        )
        assert (short.verdict, short.route, short.steps) == (
            "success",
            "short",
            th.m,
        )
        assert long.verdict == (
            "success" if arm in USABLE_TREE_ARMS else "invalid_step"
        ), arm
        assert long.route == "long" or arm not in USABLE_TREE_ARMS
        if arm in ("lem", *USABLE_TREE_ARMS):
            continue
        assert arm_keys(th, arm)[1] == set(th.tree_keys())
        assert r.prompt.count("\n") == both.prompt.count("\n")
        assert list(r.ids.values()) == list(lem.ids.values())
        assert r.n_rules == (lem if arm == "pad" else both).n_rules
        assert len(r.extra_rules) == (
            slots if arm in ("disc", "fwd", "tjunk") else 0
        )
        if arm != "rep":
            assert abs(r.n_tokens - both.n_tokens) <= slots
            assert all(
                abs(r.lemma_offsets[k] - off) <= slots
                for k, off in both.lemma_offsets.items()
            )
        if arm == "pad":
            assert r.filler_tokens > 0


def test_renamed_arms_cut_one_end_each(tok):
    """disc renames the leaves, fwd the root head, tjunk both.

    The root rule's body stays.
    """
    th = generate(4, m=3, height=2, n_extra=5)
    shown = {arm: render(th, arm, tok) for arm in ("disc", "fwd", "tjunk")}
    roots = {
        arm: {d["link"]: d for d in r.extra_rules if d["depth"] == 0}
        for arm, r in shown.items()
    }
    for lm in th.library:
        root = th.tree(lm.index)[0]
        assert {tuple(roots[arm][lm.index]["body"]) for arm in roots} == {
            root.body
        }
        assert roots["disc"][lm.index]["head"] == root.head == lm.head
        assert lm.head not in (
            roots["fwd"][lm.index]["head"],
            roots["tjunk"][lm.index]["head"],
        )
    # a lemma body atom is a leaf of its tree in fwd only
    keeps_leaves = {
        arm: {
            d["link"]
            for d in r.extra_rules
            if set(d["body"]) & set(th.library[d["link"] - 1].body)
        }
        for arm, r in shown.items()
    }
    assert keeps_leaves == {
        "disc": set(),
        "fwd": {lm.index for lm in th.library},
        "tjunk": set(),
    }
    # a step through a disc root rule fails on its underived premises and counts
    # as entering a tree
    v = verify(th, shown["disc"], _step(roots["disc"][1], th.constant))
    assert "premise not derived" in v.reason and v.route == "long"


def test_rep_and_marked_lemma_text(tok):
    """rep repeats each lemma in its tree slots.

    marked-lemma only tags both's lemma lines.
    """
    th = generate(6, m=3, height=2, n_extra=4)
    library = (
        render(th, "rep", tok)
        .prompt.split("## Library\n", 1)[1]
        .split("\n\n## Goal", 1)[0]
        .splitlines()
    )
    assert {library.count(rule.text()) for rule in th.lemmas()} == {1 + 3}
    both, marked = render(th, "both", tok), render(th, "marked-lemma", tok)
    assert marked.ids == both.ids and MARKED_NOTE in marked.prompt
    assert sum(
        line.startswith(LEMMA_TAG) for line in marked.prompt.splitlines()
    ) == len(th.library)
    assert (
        marked.prompt.replace(MARKED_NOTE + "\n", "").replace(LEMMA_TAG, "")
        == both.prompt
    )


def test_rendering_without_the_encoding_is_refused(monkeypatch):
    def unreachable(name):
        raise OSError(f"no {name}")

    monkeypatch.setattr("tiktoken.get_encoding", unreachable)
    with pytest.raises(OSError, match="cl100k_base"):
        render(generate(1), "lem")
    monkeypatch.setitem(sys.modules, "tiktoken", None)
    with pytest.raises(ImportError, match="tiktoken"):
        render(generate(1), "lem")


def test_unknown_arms_are_refused():
    for bad in (
        "lem:1",
        "both:1",
        "pad:2",
        "ax",
        "unf:1",
        "bothm",
        "padm",
        "deep",
        "dpad",
        "junk",
        "nope",
    ):
        with pytest.raises(ValueError):
            render(generate(1), bad)


def test_checker_rejects_bad_proofs():
    th = generate(5, m=2, height=2)
    r, good = render(th, "lem"), designed_proof(th)
    assert (
        verify(th, r, "\n".join(line + " by R1" for line in good)).verdict
        == "success"
    )
    invented = good[0].replace(
        f"derive {th.links[0].head}", "derive nonsense", 1
    )
    axiom = _step(
        vars(th.tree(1)[0]), th.constant
    )  # a tree rule is not in the lem arm
    for proof, verdict, reason in [
        ("\n".join(reversed(good)), "invalid_step", "premise not derived"),
        (invented, "invalid_step", "no library rule"),
        (axiom, "invalid_step", "no library rule"),
        (good[0], "incomplete", "goal not derived"),
    ]:
        v = verify(th, r, proof)
        assert v.verdict == verdict and reason in v.reason


def test_from_json_loads_recorded_theories_and_rejects_retired_setups():
    th = generate(2, m=3, n_extra=2)
    assert sum(lm.role == "open" for lm in th.library) == th.n_extra == 2
    d = json.loads(th.to_json())
    d.update(
        open_frac=1.0,
        fact_height=0,
        fact_chain=0,
        deep_facts=[],
        constants=[th.constant],
    )
    d["facts_by_const"] = {th.constant: list(th.facts)}
    sublemma = {
        "key": "sub1.0",
        "head": "x",
        "body": ["y"],
        "kind": "sublemma",
        "link": 1,
        "depth": 1,
    }
    d["rules"].append(sublemma)
    d["order"].append("sub1.0")
    assert Theory.from_json(json.dumps(d)).to_json() == th.to_json()
    blocked = json.loads(th.to_json())
    blocked["library"][-1]["role"] = "blocked"
    retired = [
        {"fact_height": 2},
        {"open_frac": 0.25},
        {"deep_facts": ["q"]},
        {"constants": [th.constant, "zz"]},
    ]
    for bad in [{**d, **change} for change in retired] + [blocked]:
        with pytest.raises(ValueError):
            Theory.from_json(json.dumps(bad))


def test_parse_tolerates_fences_numbering_and_prose():
    text = (
        "Let me think.\n```\n1. derive a(c) from b(c), d(c)\n"
        "Step 2: derive e(c) from a(c) by R5.\n```\n"
    )
    steps, gave_up, ignored = parse(text)
    assert [s.head for s in steps] == ["a(c)", "e(c)"]
    assert [s.body for s in steps] == [("b(c)", "d(c)"), ("a(c)",)]
    assert not gave_up and ignored == 1
    assert not parse("I give up.\n")[0] and parse("give up")[1]
    th = generate(1)
    r = render(th, "lem")
    assert verify(th, r, "no idea").verdict == "no_answer"
    assert verify(th, r, "give up").verdict == "given_up"
    assert verify(th, r, "", finish_reason="length").verdict == "length"
    proof, const = designed_proof(th), f"({th.constant})"
    assert (
        verify(th, r, "\n".join(proof).replace(const, "")).verdict == "success"
    )  # bare atoms
    assert (
        "unknown constant"
        in verify(th, r, proof[0].replace(const, "(zz)", 1)).reason
    )


def test_fwd_trees_fire_but_reach_nothing(tok):
    """A fwd tree is followable to its root, a dead end.

    The goal still needs the lemma route.
    """
    th = generate(5, m=3, height=2, n_extra=4)
    r = render(th, "fwd", tok)
    link = 1  # the first chain lemma's body atoms are facts
    tree = sorted(
        (d for d in r.extra_rules if d["link"] == link),
        key=lambda d: -d["depth"],
    )
    proof = [_step(d, th.constant) for d in tree]
    v = verify(th, r, "\n".join(proof))
    assert v.verdict != "invalid_step", v.reason  # every fwd step is valid
    assert v.route == "long"
    root = next(d for d in tree if d["depth"] == 0)
    assert root["head"] != th.library[link - 1].head
    v2 = verify(th, r, "\n".join(proof + designed_proof(th, "short")))
    assert v2.verdict == "success" and v2.route == "mixed"


def test_certify_flags_broken_instances(tok):
    th = generate(6, m=3, height=2, n_extra=4)
    r = render(th, "both", tok)
    # drop the last chain lemma and its tree: the goal is no longer derivable
    goal_keys = {k for k, ru in th.rules.items() if ru.link == th.m}
    ids = {i: k for i, k in r.ids.items() if k not in goal_keys}
    reasons = certify(th, Rendered.from_meta({**vars(r), "ids": ids})).reasons
    assert any("goal not derivable" in s for s in reasons)
    leaky = Rendered.from_meta(
        {**vars(render(th, "pad", tok)), "ids": r.ids}
    )  # a control arm with the trees
    assert any(
        "tree route is valid in pad" in s for s in certify(th, leaky).reasons
    )


def test_cli_render_and_check(tmp_path, tok):
    out = tmp_path / "rung"
    config, answer = tmp_path / "config.yaml", tmp_path / "answer.md"
    config.write_text(f"""runs:
  rung: {{command: render, seeds: [1], m: 3, out: {out}}}
  both: {{command: check, arm_dir: {out}/s0001/both, answer: {answer}}}
  disc: {{command: check, arm_dir: {out}/s0001/disc, answer: {answer}}}
""")
    command = [
        sys.executable,
        "-m",
        "smolbench.deduction.horn.cli",
        str(config),
        "rung",
    ]
    subprocess.run(command, check=True, cwd=REPO_ROOT, capture_output=True)
    sd = out / "s0001"
    assert sorted(p.name for p in sd.iterdir() if p.is_dir()) == sorted(ARMS)
    th = Theory.from_json((sd / "theory.json").read_text())
    meta = json.loads((sd / "both" / "meta.json").read_text())
    assert meta["certificate"]["ok"] and meta["certificate"]["min_steps"] == 3
    answer.write_text("\n".join(designed_proof(th, "long")) + "\n")
    for name in ("prompt.md", "system.md"):  # check needs neither
        (sd / "both" / name).unlink()
    assert cli_main([str(config), "both"]) == 0
    assert cli_main([str(config), "disc"]) == 1
    with pytest.raises(
        RuntimeError
    ):  # a different theory may not be rendered into the same directory
        write_seed(out, generate(1, m=3, n_extra=1), ["lem"], tok=tok)
