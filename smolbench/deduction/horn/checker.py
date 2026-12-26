"""Parse and verify step proofs; certify that a rendered arm is sound.

A proof line is ``derive h(c) from a(c), b(c)``: it applies the rule
``a(x) ∧ b(x) → h(x)``, which must appear in the prompt. A trailing ``by ...``
is ignored. Lines that do not start with ``derive`` (after optional numbering)
are ignored, so a model may think before it answers. Any valid derivation of
the goal passes, not only the designed one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .render import USABLE_TREE_ARMS, Rendered, arm_keys
from .theory import Rule, Theory

_STEP_RE = re.compile(
    r"^\s*(?:(?:step\s*)?\d+\s*[.):-]\s*)?derive\s+(?P<head>\w+(?:\(\w+\))?)"
    r"\s+from\s+(?P<body>.+?)(?:\s+by\s+\S+)?\s*\.?\s*$",
    re.IGNORECASE,
)
_ATOM_RE = re.compile(r"\w+(?:\(\w+\))?")
_SPLIT_ATOM_RE = re.compile(r"(\w+)(?:\((\w+)\))?")
_GIVE_UP_RE = re.compile(r"^\s*give\s+up\s*\.?\s*$", re.IGNORECASE)

Sig = tuple[str, frozenset[str]]


@dataclass(frozen=True)
class Step:
    """One parsed proof line."""

    head: str
    body: tuple[str, ...]
    line: str


@dataclass
class Verdict:
    """Outcome of checking one answer.

    ``success`` is the only pass; ``exception`` is infrastructure, not scored.
    ``route`` is ``short`` (lemma steps only), ``long`` (tree steps only) or
    ``mixed``, over the valid steps plus, for a failure on a recognised rule,
    that rule; it is empty when no step used a recognised rule.
    """

    verdict: str
    steps: int = 0
    route: str = ""
    reason: str = ""
    ignored_lines: int = 0
    step_lines: list[str] = field(default_factory=list)


def parse(text: str) -> tuple[list[Step], bool, int]:
    """Parse ``text`` into proof steps.

    Returns:
        A tuple of parsed steps, whether a ``give up`` line appeared, and the
        count of ignored non-empty lines.
    """
    steps: list[Step] = []
    gave_up = False
    ignored = 0
    for raw in text.splitlines():
        line = raw.strip().strip("`")
        if not line:
            continue
        if _GIVE_UP_RE.match(line):
            gave_up = True
            continue
        mt = _STEP_RE.match(line)
        if not mt:
            ignored += 1
            continue
        atoms = tuple(
            a for a in _ATOM_RE.findall(mt.group("body")) if a.lower() != "and"
        )
        steps.append(Step(mt.group("head").lower(), atoms, line))
    return steps, gave_up, ignored


def _predicate(atom: str, c: str) -> str:
    """Return the predicate of ``pred(c)`` or bare ``pred``; raise ``ValueError`` otherwise."""
    mt = _SPLIT_ATOM_RE.fullmatch(atom)
    if mt is None:
        raise ValueError(f"atom {atom!r} is malformed")
    if mt[2] not in (None, c):
        raise ValueError(f"unknown constant {mt[2]!r}")
    return mt[1]


def extra_rules(rendered: Rendered) -> list[Rule]:
    """Rules shown by ``rendered`` that are not in the theory (the disc arm)."""
    return [
        Rule(**{**d, "body": tuple(d["body"])}) for d in rendered.extra_rules
    ]


def content_index(theory: Theory, rendered: Rendered) -> dict[Sig, Rule]:
    """Return ``(head, body set) -> rule`` over every rule shown in ``rendered``."""
    rules = [theory.rules[k] for k in rendered.ids.values()] + extra_rules(
        rendered
    )
    return {(r.head, frozenset(r.body)): r for r in rules}


def verify(  # pylint: disable=too-many-locals
    theory: Theory, rendered: Rendered, text: str, finish_reason: str = "stop"
) -> Verdict:
    """Score ``text`` as an answer to ``rendered``.

    Atoms are ``pred(c)``; a bare ``pred`` is read as the theory's constant.
    """
    if finish_reason == "length":
        return Verdict("length", reason="finish_reason=length")
    steps, gave_up, ignored = parse(text)
    if not steps:
        return Verdict(
            "given_up" if gave_up else "no_answer", ignored_lines=ignored
        )
    c = theory.constant
    known = set(theory.facts)
    content = content_index(theory, rendered)
    kinds: list[str] = []  # rules of the valid steps, plus the failing step's
    lines: list[str] = []
    for i, st in enumerate(steps, 1):
        try:
            head = _predicate(st.head, c)
            body = {_predicate(a, c) for a in st.body}
            rule = content.get((head, frozenset(body)))
            if rule is None:
                raise ValueError(
                    f"no library rule {" ∧ ".join(sorted(body))} → {head}"
                )
            kinds.append(rule.kind)
            if missing := sorted(f"{p}({c})" for p in body - known):
                raise ValueError(f"premise not derived: {missing}")
        except ValueError as err:
            route = route_of(kinds) if kinds else ""
            return Verdict(
                "invalid_step", i, route, f"step {i}: {err}", ignored, lines
            )
        known.add(head)
        lines.append(st.line)
    verdict, reason = (
        ("success", "")
        if rendered.goal in known
        else ("incomplete", "goal not derived")
    )
    return Verdict(verdict, len(steps), route_of(kinds), reason, ignored, lines)


def route_of(kinds: list[str] | tuple[str, ...]) -> str:
    """Return the route label for a sequence of rule kinds.

    Returns ``short`` if only lemmas, ``long`` if only tree rules, else
    ``mixed``. ``disc``, ``fwd``, and ``tjunk`` rules count as tree rules
    (an attempt to enter a tree).
    """
    path = set(kinds)
    if path <= {"lemma"}:
        return "short"
    if "lemma" not in path:
        return "long"
    return "mixed"


# -- closure, designed proofs and the certificate ---------------------------


def closure(rules: list[Rule], facts: set[str]) -> set[str]:
    """Return predicates derivable from ``facts`` by forward chaining."""
    known = set(facts)
    changed = True
    while changed:
        changed = False
        for r in rules:
            if r.head not in known and all(b in known for b in r.body):
                known.add(r.head)
                changed = True
    return known


def designed_proof(theory: Theory, route: str = "short") -> list[str]:
    """Return proof lines along the chain.

    The ``short`` route applies each chain lemma; the ``long`` route applies
    each chain lemma's tree (axioms, leaves first).
    """
    if route not in ("short", "long"):
        raise ValueError(f"route {route!r}")
    c = theory.constant
    out: list[str] = []
    for i in range(1, theory.m + 1):
        rules = (
            [theory.rules[Theory.lemma_key(i)]]
            if route == "short"
            else theory.tree(i)
        )
        for r in sorted(rules, key=lambda r: (-r.depth, r.key)):
            body = ", ".join(f"{b}({c})" for b in r.body)
            out.append(f"derive {r.head}({c}) from {body}")
    return out


@dataclass
class Certificate:
    """Soundness certificate for a rendered arm.

    ``min_steps`` is the chain length ``m``: every route to the goal applies at
    least one rule per chain level, and the lemma route applies exactly one.
    """

    arm: str
    ok: bool
    min_steps: int
    designed_steps: int
    reasons: list[str] = field(default_factory=list)


def certify(
    theory: Theory, rendered: Rendered
) -> Certificate:  # pylint: disable=too-many-locals
    """Check that ``rendered`` is a sound instance of its arm.

    Every arm: rule content is unique; the goal is derivable; every library
    lemma lies on a path to the goal and fires for the constant; every given
    fact is a premise of a chain lemma; the chain heads are distinct; the
    lemma route verifies in ``m`` steps. Control arms (``pad``, ``disc``,
    ``tjunk``, ``rep``): the added rules never fire and derive nothing new; the
    tree route is invalid. ``fwd``: the added rules fire, but no atom they add is
    a premise of any other shown rule, so they derive nothing on a path to the
    goal; the tree route is invalid. ``both`` and ``marked-lemma``: the tree route
    verifies as a ``long`` route.
    """
    arm_keys(
        theory, rendered.arm
    )  # validates the arm; a missing rule is a KeyError
    rules = [theory.rules[k] for k in rendered.ids.values()]
    extra = extra_rules(rendered)
    facts = set(theory.facts)
    reasons: list[str] = []

    def expect(ok: bool, reason: str) -> None:
        if not ok:
            reasons.append(reason)

    seen: dict[Sig, str] = {}
    for r in rules + extra:
        sig: Sig = (r.head, frozenset(r.body))
        expect(
            sig not in seen,
            f"duplicate rule content: {r.key} = {seen.get(sig)}",
        )
        seen[sig] = r.key
    full = closure(rules, facts)
    expect(theory.goal in full, "goal not derivable")
    # Predicates on some path to the goal: close the goal under "head -> each premise".
    back = [
        Rule("", b, (lm.head,), "")
        for lm in reversed(theory.library)
        for b in lm.body
    ]
    anc = closure(back, {theory.goal})
    off = [lm.index for lm in theory.library if lm.head not in anc]
    expect(
        not off,
        f"{len(off)} library lemmas are not on a path to the goal: {off[:5]}",
    )
    lib_closure = closure(theory.lemmas(), facts)
    dead = [
        lm.index
        for lm in theory.library
        if not all(b in lib_closure for b in lm.body)
    ]
    expect(
        not dead,
        f"{len(dead)} library lemmas do not fire for the constant: {dead[:5]}",
    )
    idle = facts - {b for lm in theory.links for b in lm.body}
    expect(not idle, f"given facts no chain lemma uses: {sorted(idle)[:5]}")
    heads = [lk.head for lk in theory.links]
    expect(len(set(heads)) == len(heads), "chain heads not distinct")
    full_all = closure(rules + extra, facts)
    added = full_all - full
    if rendered.arm == "fwd":
        roots = {r.head for r in extra if r.depth == 0}
        expect(roots <= added, "a fwd root rule does not fire for the constant")
        used = added & ({b for r in rules for b in r.body} | {theory.goal})
        expect(
            not used,
            f"fwd rules derive atoms other rules use: {sorted(used)[:5]}",
        )
        own_body = {b for r in extra for b in r.body}
        expect(
            not roots & own_body,
            "a fwd root head is a premise of another fwd rule",
        )
    else:
        for r in extra:
            fires = all(b in full_all for b in r.body)
            expect(not fires, f"extra rule {r.key} fires for the constant")
        expect(not added, "extra rules derive new atoms")
    short = verify(theory, rendered, "\n".join(designed_proof(theory, "short")))
    if short.verdict != "success":
        reasons.append(f"lemma route fails: {short.reason}")
    elif short.steps != theory.m:
        reasons.append(
            f"lemma route has {short.steps} steps, expected {theory.m}"
        )
    long = verify(theory, rendered, "\n".join(designed_proof(theory, "long")))
    if rendered.arm in USABLE_TREE_ARMS:
        if long.verdict != "success" or long.route != "long":
            reasons.append(f"tree route fails in {rendered.arm}: {long.reason}")
    elif long.verdict == "success":
        reasons.append(f"tree route is valid in {rendered.arm}")
    return Certificate(
        rendered.arm, not reasons, theory.m, short.steps, reasons
    )
