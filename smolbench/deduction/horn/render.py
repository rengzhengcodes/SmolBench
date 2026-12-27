"""Render a theory into one arm's prompt.

The four default arms:
    lem: The lemma library (chain lemmas and open alternatives) in master order.
    both: The library and every lemma's derivation tree (the axioms) in master
        order, so every added line is a true rule on a derivation of the goal.
    pad: ``lem`` with each axiom's slot filled by a lorem-ipsum line of the same
        token count, keeping every lemma in ``both``'s position with matching
        tokens and lines.
    disc: ``both`` with every tree's leaves (the lemma's body atoms) renamed to
        fresh predicates that are never facts. Trees keep their shape, same-head
        root rules, and token counts, but cannot be entered from the facts.

Ablation arms (``ABLATION_ARMS``, not in the default ladder) change only what
``both``'s tree slots hold. A tree touches the rest of the theory at its leaves
(the lemma's body atoms) and its root head (the lemma's head); internal
predicates are private to it:
    fwd: ``both`` with every tree's root head renamed to a fresh predicate, so
        each tree fires from the facts but derives nothing another rule uses.
    tjunk: ``both`` with leaves and root head renamed: the same tree shapes,
        connected to nothing.
    rep: ``lem`` with each tree slot holding a copy of its own lemma: the same
        proof graph, each lemma shown ``1 + |tree|`` times.
    marked-lemma: ``both`` with every lemma line tagged ``[lemma]`` and one line
        stating that a proof using only ``[lemma]`` rules exists.

Rules are listed without IDs; a proof step names a rule by its content (the
derived atom and the ``from`` atoms). ``Rendered.ids`` maps display index
``R<n>`` (line order) to the rule key for checker bookkeeping, and
``Rendered.extra_rules`` holds the rules of ``disc``, ``fwd``, and ``tjunk``,
which are not theory rules.
"""

from __future__ import annotations

import functools
import json
import random
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .theory import Rule, Theory, fresh_words

#: The arms, in ladder order.
ARMS = ("lem", "pad", "disc", "both")
#: Control arms added as ablations after the ICLR 2027 runs; rendered on request
#: only.
ABLATION_ARMS = ("fwd", "tjunk", "rep", "marked-lemma")
ALL_ARMS = ARMS + ABLATION_ARMS
#: Arms whose tree slots hold renamed tree rules, with the salt of each arm's
#: names. The salts decide the rendered bytes.
_RENAME_SALTS = {"disc": 3, "fwd": 5, "tjunk": 7}
#: Arms in which the trees can be used to reach the goal.
USABLE_TREE_ARMS = frozenset({"both", "marked-lemma"})

#: The heading line that opens the rule list of a rendered prompt.
LIBRARY_HEADING = "## Library"
LEMMA_TAG = "[lemma] "
MARKED_NOTE = (
    "Rules marked [lemma] are enough: the goal has a proof that uses only "
    "[lemma] rules."
)

SYSTEM = (
    "You are a careful theorem prover. Answer with a proof in exactly the "
    "requested format and nothing else."
)


class Tokenizer:
    """Token counter using ``tiktoken`` cl100k_base, which must load."""

    def __init__(self) -> None:
        # Imported late: only rendering counts tokens, scoring does without it.
        import tiktoken  # pylint: disable=import-outside-toplevel

        self._enc = tiktoken.get_encoding("cl100k_base")

    def count(self, s: str) -> int:
        """Return the token count of ``s``."""
        return len(self._enc.encode(s))


def check_arm(arm: str) -> str:
    """Return ``arm`` if it is in ``ALL_ARMS``.

    Otherwise raise ``ValueError``.
    """
    if arm not in ALL_ARMS:
        raise ValueError(f"bad arm {arm!r}; the arms are {", ".join(ALL_ARMS)}")
    return arm


def arm_keys(theory: Theory, arm: str) -> tuple[list[str], set[str]]:
    """Return rule keys shown by ``arm`` and keys whose slots are filled.

    The keys shown are in master order.
    """
    check_arm(arm)
    lemmas = {r.key for r in theory.lemmas()}
    trees = set(theory.tree_keys())
    if arm == "lem":
        present, padded = lemmas, set()
    elif arm in USABLE_TREE_ARMS:
        present, padded = lemmas | trees, set()
    else:  # pad, disc, fwd, tjunk, rep: the axioms' slots hold something else
        present, padded = lemmas, trees
    shown = [k for k in theory.order if k in present or k in padded]
    return shown, padded


@dataclass
class Rendered:
    """Rendered prompt and metadata the checker needs to score answers."""

    arm: str
    seed: int
    prompt: str
    system: str
    ids: dict[
        str, str
    ]  # "R3" -> rule key (line order; not shown in the prompt)
    constant: str
    facts: tuple[str, ...]
    goal: str
    n_tokens: int
    n_rules: int
    filler_tokens: int = 0
    lemma_offsets: dict[str, int] = field(
        default_factory=dict
    )  # key -> token offset
    extra_rules: list[dict] = field(
        default_factory=list
    )  # disc/fwd/tjunk rules, as dicts

    @classmethod
    def from_meta(
        cls, meta: dict, prompt: str = "", system: str = ""
    ) -> Rendered:
        """Rebuild from a ``meta.json`` dict.

        Keys that are not fields are ignored.
        """
        names = {f.name for f in fields(cls)} - {"prompt", "system"}
        kw = {k: v for k, v in meta.items() if k in names}
        kw["facts"] = tuple(kw["facts"])
        return cls(prompt=prompt, system=system, **kw)


def load_arm(arm_dir: Path) -> tuple[Theory, Rendered]:
    """Load the theory and ``Rendered`` from one arm directory.

    The directory is ``<rung>/s<seed>/<arm>`` (``cli.write_seed``).
    """
    theory = Theory.from_json(
        (arm_dir.parent / "theory.json").read_text(encoding="utf-8")
    )
    rendered = Rendered.from_meta(
        json.loads((arm_dir / "meta.json").read_text(encoding="utf-8")),
        prompt=(arm_dir / "prompt.md").read_text(encoding="utf-8"),
        system=(arm_dir / "system.md").read_text(encoding="utf-8"),
    )
    return theory, rendered


_LOREM = (
    "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod "
    "tempor incididunt ut labore et dolore magna aliqua ut enim ad minim "
    "veniam quis nostrud exercitation ullamco laboris nisi ut aliquip ex ea "
    "commodo consequat duis aute irure dolor in reprehenderit in voluptate "
    "velit esse cillum dolore eu fugiat nulla pariatur excepteur sint occaecat "
    "cupidatat non proident sunt in culpa qui officia deserunt mollit anim id "
    "est laborum"
).split()


def _filler_line(tok: Tokenizer, target: int, salt: int) -> str:
    """Return a line of lorem text costing ``target`` tokens.

    The line is found via binary search on words.

    Prose filler keeps characters per token close to a rule line's, so the
    padded prompt stays matched under other tokenizers.

    Args:
        salt: Rotates the starting word so lines differ.
    """
    if target <= 0:
        return ""

    def build(n: int) -> str:
        return " ".join(_LOREM[(salt + k) % len(_LOREM)] for k in range(n))

    hi = max(4, target * 2)
    while tok.count(build(hi)) < target:
        hi *= 2
    return build(
        bisect_left(range(hi), target, lo=1, key=lambda n: tok.count(build(n)))
    )


def _tree_renamer(
    theory: Theory, arm: str, tok: Tokenizer
) -> Callable[[Rule], Rule]:
    """Return a function mapping an axiom to the rule ``arm`` shows in its slot.

    ``disc`` and ``tjunk`` rename leaf predicates (the lemma's body atoms) so
    the tree cannot be entered from the facts. ``fwd`` and ``tjunk`` rename the
    root head (the lemma's head) so the tree derives nothing on a path to the
    goal. Renames are per tree and token-matched; internal predicates are
    private to the tree and kept. Call the returned function in master order
    because names are drawn as needed.
    """
    rng = random.Random(theory.seed * 104729 + _RENAME_SALTS[arm])
    used = {p for r in theory.rules.values() for p in (r.head, *r.body)}
    used.update(theory.facts, (theory.constant,))
    names = fresh_words(rng, used)

    @functools.cache
    def fresh(link: int, pred: str) -> str:
        """Return the renamed predicate for ``pred`` in one tree.

        The name is the best of 40 draws.
        """
        # Unused: part of the cache key, so each tree draws its own names.
        del link
        want = tok.count(f"{pred}(x)")
        draws: list[tuple[int, str]] = []
        while len(draws) < 40 and not (draws and draws[-1][0] == 0):
            word = next(names)
            draws.append((abs(tok.count(f"{word}(x)") - want), word))
        return min(draws, key=lambda d: d[0])[1]

    def rename(slot: Rule) -> Rule:
        leaves = () if arm == "fwd" else theory.library[slot.link - 1].body
        body = tuple(
            fresh(slot.link, b) if b in leaves else b for b in slot.body
        )
        new_head = slot.depth == 0 and arm != "disc"
        head = fresh(slot.link, slot.head) if new_head else slot.head
        return Rule(f"{arm}.{slot.key}", head, body, arm, slot.link, slot.depth)

    return rename


def render(theory: Theory, arm: str, tok: Tokenizer | None = None) -> Rendered:
    """Render ``arm`` of ``theory``."""
    tok = tok or Tokenizer()
    shown, padded = arm_keys(theory, arm)
    extra: list[Rule] = []
    rename = _tree_renamer(theory, arm, tok) if arm in _RENAME_SALTS else None
    c = theory.constant
    facts = [f"{f}({c})" for f in theory.facts]
    random.Random(theory.seed * 7919 + 1).shuffle(facts)  # one order per seed
    tag = LEMMA_TAG if arm == "marked-lemma" else ""
    head = [
        "Prove the goal from the facts using the library rules. The goal is "
        "always provable from the facts and the library rules.",
        *([MARKED_NOTE] if arm == "marked-lemma" else []),
        "",
        "## Facts",
        *facts,
        "",
        LIBRARY_HEADING,
    ]
    ids: dict[str, str] = {}
    lines: list[str] = []
    offsets: dict[str, int] = {}
    filler = 0
    target = 0  # tokens the filled slots should have cost so far
    n = 0
    for key in shown:
        rule = theory.rules[key]
        if key in padded:
            if rename:
                extra.append(rename(rule))
                block = extra[-1].text()
                n += 1
            elif arm == "rep":
                block = theory.rules[Theory.lemma_key(rule.link)].text()
                n += 1
            else:
                target += tok.count(f"{rule.text()}\n")
                block = _filler_line(
                    tok, target - filler, len(lines)
                )  # carry rounding debt
            filler += tok.count(block + "\n")
            lines.append(block)
            continue
        n += 1
        ids[f"R{n}"] = key
        if rule.kind == "lemma":
            offsets[key] = tok.count("\n".join([*head, *lines, ""]))
        lines.append(tag + rule.text() if rule.kind == "lemma" else rule.text())
    tail = [
        "",
        "## Goal",
        f"{theory.goal}({c})",
        "",
        "## Answer format",
        "One step per line, nothing else:",
        "derive <atom> from <atom>[, <atom>]",
        "A step applies one library rule with x set to one constant. The atoms "
        "after `from` are exactly that rule's body atoms for that constant, "
        "each a fact or an atom derived on an earlier line. The atom after "
        "`derive` is the rule's head for the same constant. Write every atom "
        "as predicate(constant). The last line derives the goal.",
    ]
    prompt = "\n".join([*head, "\n".join(lines), *tail, ""])
    return Rendered(
        arm=arm,
        seed=theory.seed,
        prompt=prompt,
        system=SYSTEM,
        ids=ids,
        constant=c,
        facts=theory.facts,
        goal=theory.goal,
        n_tokens=tok.count(prompt),
        n_rules=n,
        filler_tokens=filler,
        lemma_offsets=offsets,
        extra_rules=[asdict(r) for r in extra],
    )
