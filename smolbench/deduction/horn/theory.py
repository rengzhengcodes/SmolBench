"""Generate a random Horn-rule theory for the Horn bench.

The setup is fixed (``smolbench/deduction/horn/README.md`` describes it in full):

- one constant ``c``; predicates are unary; every rule is over the variable ``x``;
- ``m + 1`` facts ``F0 .. Fm`` about ``c``; each is a premise of a chain lemma;
- the chain ``F0 ∧ F1 → C1``, ``C1 ∧ F2 → C2``, ..., ``C(m-1) ∧ Fm → Cm``,
  where ``Cm`` is the goal;
- ``n_extra`` **open alternatives** (the rung fixes ``n_extra = 5 m``, five per
  chain lemma): lemmas whose head is a chain head (or an
  intermediate introduced by an earlier alternative), whose body is derivable
  for ``c`` and has one premise at most one level below the head, so no route
  skips a chain level. An alternative is either one rule or a two-step detour
  through a fresh intermediate. The goal therefore has many valid routes, and
  every route is at least ``m`` steps long;
- a binary **derivation tree** of depth ``H_i`` (the rung fixes ``H_i = 2``) for
  every lemma ``i``:
  the internal node ``p`` is the two-premise axiom ``pred(p0) ∧ pred(p1) →
  pred(p)`` over fresh intermediate predicates; the ``2^H_i`` leaves are the
  lemma's body atoms (each appears at least once). The axioms derive the
  lemma's head from its body in ``2^H_i - 1`` steps, and the root axiom shares
  the lemma's head.

Names are pseudo-words drawn per seed, so nothing can be recalled. Every rule
is unique by content (head and body set). ``order`` is one shuffle of every
rule per seed; an arm shows a subset of it, so a lemma has the same position
in every arm.
"""

from __future__ import annotations

import itertools
import json
import random
from dataclasses import asdict, dataclass

_CONSONANTS = "bdfgklmnprstvz"
_VOWELS = "aeiou"

_RETIRED_FIELDS = {"open_frac": 1.0, "fact_height": 0, "fact_chain": 0, "deep_facts": []}


@dataclass(frozen=True)
class Rule:
    """One Horn rule ``body -> head`` over the variable ``x``.

    Attributes:
        key: Stable internal key (``lem3``, ``ax3.r``, ``ax3.01``).
        body: One or two body predicates.
        kind: ``lemma`` or ``axiom`` (``disc`` for rules added by the ``disc``
            arm).
        link: 1-based lemma index (``<= m`` means on the chain).
        depth: Tree depth of the head node for an ``axiom`` (0 is the root, which
            shares the lemma's head); 0 for a lemma; -1 otherwise.
    """

    key: str
    head: str
    body: tuple[str, ...]
    kind: str
    link: int = 0
    depth: int = -1

    def text(self, var: str = "x") -> str:
        """Render as ``a(x) ∧ b(x) → c(x)``."""
        return " ∧ ".join(f"{b}({var})" for b in self.body) + f" → {self.head}({var})"


@dataclass
class Lemma:
    """Library lemma ``index`` and its derivation tree.

    ``node_pred`` maps a node path (``""`` root, ``"0"``/``"1"`` children, ...)
    of length ``<= height`` to its predicate. Leaves (length ``height``) are
    body atoms. ``role`` is ``chain`` or ``open`` (an alternative).
    """

    index: int
    head: str
    body: tuple[str, ...]
    height: int
    node_pred: dict[str, str]
    role: str = "chain"


@dataclass
class Theory:
    """A generated theory: facts, lemma library with trees, master order."""

    seed: int
    m: int
    height: int  # base tree depth; per-lemma depths are in ``library``
    n_extra: int
    constant: str
    facts: tuple[str, ...]
    goal: str
    library: list[Lemma]
    rules: dict[str, Rule]
    order: list[str]

    @property
    def links(self) -> list[Lemma]:
        """The ``m`` chain lemmas, in chain order."""
        return self.library[: self.m]

    def fact_atoms(self) -> list[str]:
        """Every fact as ``pred(c)``."""
        return [f"{f}({self.constant})" for f in self.facts]

    # -- keys -------------------------------------------------------------
    @staticmethod
    def lemma_key(i: int) -> str:
        """Key of lemma ``i``."""
        return f"lem{i}"

    @staticmethod
    def axiom_key(i: int, path: str) -> str:
        """Key of the axiom whose head is node ``path`` of lemma ``i``."""
        return f"ax{i}.{path or 'r'}"

    # -- views ------------------------------------------------------------
    def lemmas(self) -> list[Rule]:
        """Every library lemma (chain first)."""
        return [self.rules[self.lemma_key(lm.index)] for lm in self.library]

    def tree(self, i: int) -> list[Rule]:
        """The axioms of lemma ``i``'s derivation tree, root first."""
        height = self.library[i - 1].height
        return [self.rules[self.axiom_key(i, p)] for d in range(height) for p in _paths(d)]

    def tree_keys(self) -> list[str]:
        """Keys of every axiom (all trees)."""
        return [r.key for i in range(1, len(self.library) + 1) for r in self.tree(i)]

    # -- io ---------------------------------------------------------------
    def to_json(self) -> str:
        """Serialize the theory to JSON."""
        d = asdict(self)
        d["rules"] = [asdict(self.rules[k]) for k in self.rules]
        return json.dumps(d, ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, text: str) -> Theory:
        """Deserialize a theory from JSON.

        Files written before the setup was fixed carry fields of retired
        variants. They load when those fields hold this setup's values (one
        constant, no derivations below the facts); their partial-cut rules
        (``sublemma``), which no arm shows, are dropped.

        Raises:
            ValueError: If the JSON uses a retired setup.
        """
        d = json.loads(text)
        for k, v in _RETIRED_FIELDS.items():
            got = d.pop(k, v)
            if got != v:
                raise ValueError(f"theory.json uses a retired setup: {k}={got!r}")
        constants = d.pop("constants", None)
        if constants and list(constants) != [d["constant"]]:
            raise ValueError("theory.json uses a retired setup: several constants")
        d.pop("facts_by_const", None)
        for lm in d["library"]:
            if lm.get("role") not in ("chain", "open"):
                raise ValueError("theory.json uses a retired setup: blocked lemmas")
        d["library"] = [
            Lemma(**{**lm, "body": tuple(lm["body"])}) for lm in d["library"]
        ]
        d["facts"] = tuple(d["facts"])
        rules: dict[str, Rule] = {}
        for r in d["rules"]:
            if r["kind"] == "sublemma":
                continue
            r["body"] = tuple(r["body"])
            rules[r["key"]] = Rule(**r)
        d["rules"] = rules
        d["order"] = [k for k in d["order"] if k in rules]
        return cls(**d)


class _Names:
    """Unique pseudo-words from one RNG."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.used: set[str] = set()

    def word(self, syllables: int = 2) -> str:
        """Return a fresh CVCV(C) word."""
        while True:
            w = "".join(
                self.rng.choice(_CONSONANTS) + self.rng.choice(_VOWELS)
                for _ in range(syllables)
            )
            if self.rng.random() < 0.5:
                w += self.rng.choice(_CONSONANTS)
            if w not in self.used:
                self.used.add(w)
                return w


def _paths(depth: int) -> list[str]:
    """All node paths at ``depth``, in path order."""
    return ["".join(p) for p in itertools.product("01", repeat=depth)]


def generate(  # pylint: disable=too-many-locals
    seed: int, m: int = 12, height: int = 2, n_extra: int = 4
) -> Theory:
    """Build a theory.

    Args:
        m: Chain length (steps in the shortest proof).
        height: Derivation-tree depth of every lemma, at least 2 (at 1 the root
            axiom equals the lemma).
        n_extra: Target number of open alternatives to add (a detour counts as
            two). Bounded by a retry guard, so the returned ``Theory.n_extra``
            may be smaller.

    Raises:
        ValueError: If ``m < 1``, ``height < 2``, or ``n_extra < 0``.
    """
    if m < 1 or height < 2 or n_extra < 0:
        raise ValueError("need m >= 1, height >= 2, n_extra >= 0")
    rng = random.Random(seed)
    names = _Names(rng)
    constant = names.word(1)
    fact_preds = [names.word() for _ in range(m + 1)]
    heads = [names.word() for _ in range(m)]
    rules: dict[str, Rule] = {}
    library: list[Lemma] = []

    # Levels keep the library acyclic: facts 0, chain head i at level i, a
    # detour's intermediate half a level below its head.
    level: dict[str, float] = {f: 0.0 for f in fact_preds}
    for i, h in enumerate(heads, 1):
        level[h] = float(i)
    derivable: set[str] = set(fact_preds)  # facts and the heads of lemmas added so far
    used_sigs: set[tuple[str, frozenset[str]]] = set()

    def add(head: str, body: tuple[str, ...], role: str) -> None:
        """Add the next lemma and its binary derivation tree."""
        sig = (head, frozenset(body))
        assert sig not in used_sigs
        used_sigs.add(sig)
        i = len(library) + 1
        node_pred = {"": head}
        for d in range(1, height):
            node_pred.update((p, names.word()) for p in _paths(d))
        leaves = [rng.choice(body) for _ in range(2**height)]
        for k, b in enumerate(body):  # every body atom appears at least once
            if b not in leaves:
                leaves[k] = b
        node_pred.update(zip(_paths(height), leaves))
        library.append(Lemma(i, head, body, height, node_pred, role))
        derivable.add(head)
        key = Theory.lemma_key(i)
        rules[key] = Rule(key, head, body, "lemma", i, 0)
        for d in range(height):
            for p in _paths(d):
                key = Theory.axiom_key(i, p)
                # two equal leaves: a one-premise axiom
                kids = tuple(dict.fromkeys((node_pred[p + "0"], node_pred[p + "1"])))
                rules[key] = Rule(key, node_pred[p], kids, "axiom", i, d)

    for i, head in enumerate(heads):
        add(head, (heads[i - 1] if i else fact_preds[0], fact_preds[i + 1]), "chain")

    # Open alternatives: a second route into a head already on the way to the
    # goal. One premise sits just below the head (no level is skipped); a
    # second, if any, is any lower derivable predicate.
    targets: list[str] = list(heads)
    guard = 0
    while len(library) < m + n_extra and guard < 50 * (n_extra + 1):
        guard += 1
        head = rng.choice(targets)
        lv = level[head]
        near = [p for p in sorted(derivable) if lv - 1 <= level[p] < lv]
        if not near:
            continue
        p1 = rng.choice(near)
        others = [p for p in sorted(derivable) if level[p] < lv and p != p1]
        body = (p1,) if not others or rng.random() < 0.3 else (p1, rng.choice(others))
        room = m + n_extra - len(library)
        if room >= 2 and rng.random() < 0.4 and lv - 0.5 > 0:
            # two-step detour through a fresh intermediate
            mid = names.word()
            level[mid] = lv - 0.5
            add(mid, body, "open")
            add(head, (mid,), "open")
            targets.append(mid)
        elif (head, frozenset(body)) not in used_sigs:
            add(head, body, "open")

    facts = list(fact_preds)
    rng.shuffle(facts)
    order = list(rules)
    rng.shuffle(order)
    return Theory(
        seed=seed,
        m=m,
        height=height,
        n_extra=len(library) - m,
        constant=constant,
        facts=tuple(facts),
        goal=heads[-1],
        library=library,
        rules=rules,
        order=order,
    )
