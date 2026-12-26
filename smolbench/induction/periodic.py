"""Generate periodic-pattern induction quizzes.

Generators use a fresh seeded RNG; prompt and RNG bytes are golden-pinned.
``CONDITIONS`` is the published arm set; ``ABLATION_CONDITIONS`` holds opt-in
control arms that callers merge in explicitly.
"""

import functools
import itertools
import random
import string
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from math import gcd, lcm
from types import MappingProxyType
from typing import Any, Optional

import numpy as np

from smolbench.common import Answer, QnA, Quiz
from smolbench.serving.tokenization import (
    Tokenizer,
    choose_whitespace_unit,
    token_matched_noise_prompt,
)

#: The intensional view: each rule's period (how often it fires) to its label
#: ("fizz").
PeriodToLabel = dict[int, str]
#: The extensional view: each 1-based position to the ``sep``-joined labels of
#: every rule firing there ("fizz|buzz" at position 6 for periods 2 and 3).
PosToCompound = dict[int, str]

# Lowercase labels avoid visual confusion with positions and must contain no
# separator character (enforced in PeriodicConfig.__post_init__).
_LABEL_CHARSET: str = string.ascii_lowercase


# Missing range-free templates raise rather than leaking position ranges.
@dataclass(frozen=True, slots=True)
class Prompter:
    """Bundle a generated-context prompt.

    Templates require ``$positive_info`` and query keys; range-free templates
    must omit range placeholders. A placeholder that the query does not supply
    raises ``KeyError``. Write a literal dollar as ``$$``.
    """

    #: Prompt template.
    template: string.Template
    #: Query generator yielding substitutions and answers.
    query_gen: Callable[..., Iterable[tuple[dict[str, str], Any]]]
    #: Variant of ``template`` with the position range removed. The range is the
    #: span of positions a query covers, e.g. "positions 1 through $seq_len",
    #: and ``$seq_len`` is the period-1 count, so a zero-information arm that
    #: stated it would leak an answer. Required by range-omitting conditions.
    range_free_template: Optional[string.Template] = None


@dataclass(frozen=True, slots=True)
class RenderedQuery:
    """Rendered prompts and token counts for one query.

    Counts are generation-time values, avoiding inconsistent re-tokenization.
    """

    #: Condition name to rendered prompt.
    prompts: Mapping[str, str]
    #: Condition name to generation-time token count.
    token_counts: Mapping[str, int]
    #: Ground-truth answer, shared across conditions.
    answer: Answer


def quizzes_from_prompts(
    prompts: Iterable[RenderedQuery],
    qna_cls: type[QnA],
    conditions: Iterable[str],
) -> dict[str, Quiz]:
    """Wrap rendered queries into one ``Quiz`` per condition.

    Raises:
        KeyError: If any query lacks a condition in ``conditions``.
    """
    rendered = tuple(prompts)
    return {
        name: tuple(
            qna_cls(prompt=q.prompts[name], answer=q.answer) for q in rendered
        )
        for name in conditions
    }


# Headroom above the unique-label minimum prevents a full sample space.
# Changing this changes label length, and so prompt length, for every config.
LABEL_LENGTH_SAFETY_FACTOR: int = 2


def random_labels(
    count: int,
    seed: int,
    charset: str,
    min_length: int = 0,
) -> tuple[str, ...]:
    """Generate deterministic unique labels for a benchmark configuration.

    Label length includes safety headroom above the unique-label minimum.

    Raises:
        ValueError: If the label length makes more labels than an int64 can
            index.
    """
    # A one-label configuration must not generate an empty label.
    length: int = max(
        min_length,
        1,
        int(np.ceil(np.emath.logn(len(charset), count)))
        * LABEL_LENGTH_SAFETY_FACTOR,
    )
    if len(charset) ** length > np.iinfo(np.int64).max:
        # ``rng.choice`` requires an int64 population.
        raise ValueError(
            f"{len(charset)}**{length} exceeds the int64 sample space "
            "rng.choice supports; reduce length (or count, which drives it)."
        )
    indices = np.random.default_rng(seed).choice(
        len(charset) ** length, size=count, replace=False
    )
    # Decode each index as ``length`` base-``len(charset)`` digits.
    digits = np.empty((count, length), dtype=np.int64)
    for idx in range(length - 1, -1, -1):
        indices, digits[:, idx] = np.divmod(indices, len(charset))
    return tuple("".join(row) for row in np.asarray(tuple(charset))[digits])


@dataclass(frozen=True)
class PeriodicConfig:
    """Configure the generation of one periodic pattern."""

    n: int
    # Labels follow ascending period order.
    labels: Collection[str] | int
    seed: int
    # Must not occur in a label.
    sep: str = "|"
    # Explicit periods prevent default lcm jumps beyond context windows.
    periods: Optional[tuple[int, ...]] = None
    # Pins explicit-period sequence length; otherwise periods must be coprime.
    expect_seq_len: Optional[int] = None

    def __post_init__(self) -> None:
        def check(ok: bool, message: str) -> None:
            if not ok:
                raise ValueError(message)

        check(self.n >= 1, "n must be positive.")
        labels = self.labels
        if isinstance(labels, int):
            check(
                labels == self.n,
                f"When labels is int it must equal n ({self.n}), got {labels}.",
            )
            # Multi-character even at small n, where the information-theoretic
            # minimum allows one letter.
            labels = random_labels(
                labels, self.seed, _LABEL_CHARSET, min_length=2
            )
        labels = tuple(labels)
        if self.periods is None:
            periods = range(1, self.n + 1)
        else:
            periods = tuple(self.periods)
            check(
                # An array or a tensor has ``__index__`` whatever it holds;
                # ``item`` shows the value.
                all(
                    hasattr(p.item() if hasattr(p, "item") else p, "__index__")
                    for p in periods
                    if hasattr(p, "dtype") or not hasattr(p, "__index__")
                ),
                f"Periods must be integers, got {periods}.",
            )
            periods = tuple(map(int, periods))
        # Duplicate labels would create contradictory ground truths.
        for name, values in (("Periods", periods), ("Labels", labels)):
            check(
                len(values) == self.n,
                f"Number of {name} ({len(values)}) must equal n ({self.n}).",
            )
            check(
                len(set(values)) == self.n,
                f"{name} must be distinct, got {values}.",
            )
        check(min(periods) >= 1, f"Periods must be positive, got {periods}.")
        for lbl in labels:
            check(
                self.sep not in lbl,
                f"Label '{lbl}' contains the separator '{self.sep}'.",
            )
            # Precondition of ``_verify_no_range_leak``: the rendered
            # range-free prompt is scanned for the sequence length's
            # digits, so no substitution may carry digits of its own.
            check(
                not any(map(str.isdigit, lbl)),
                f"Label '{lbl}' contains a digit.",
            )
        if self.expect_seq_len is not None:
            check(
                self.periods is not None,
                "expect_seq_len only means something alongside an explicit "
                "`periods` set.",
            )
            # The divisor pathway varies extensional information density:
            # the full period is always lcm(periods), so adding
            # non-coprime periods that divide it grows the intensional
            # rule list while the extensional listing stays the same
            # length, closing the density gap between the two arms.
            # Exact equality is required; a factorisation-based
            # "close enough" backsolve is issue #63.
            check(
                lcm(*periods) == self.expect_seq_len,
                f"lcm(periods) is {lcm(*periods)}, not the declared "
                f"expect_seq_len {self.expect_seq_len}.",
            )
        elif self.periods is not None:
            check(
                all(
                    gcd(a, b) == 1
                    for a, b in itertools.combinations(periods, 2)
                ),
                f"Periods must be pairwise coprime, got {periods}. "
                "Pass expect_seq_len=<length> to use a non-coprime "
                "set on purpose (the divisor pathway).",
            )
        object.__setattr__(self, "labels", labels)
        if self.periods is not None:
            object.__setattr__(self, "periods", periods)

    def generate_sequence(self) -> tuple[PeriodToLabel, PosToCompound]:
        """Generate the period-to-label and position-to-compound mappings."""
        periods = range(1, self.n + 1) if self.periods is None else self.periods
        period_to_label = dict(zip(sorted(periods), self.labels))
        pos_to_compound = {
            pos: self.sep.join(
                x for k, x in period_to_label.items() if pos % k == 0
            )
            for pos in range(1, lcm(*period_to_label) + 1)
        }
        return period_to_label, pos_to_compound


def _render_intensional(period_to_label: PeriodToLabel) -> str:
    """Render the harmonic rules as human-readable text."""
    return "".join(
        f"Every {k} positions write {label}.\n"
        for k, label in sorted(period_to_label.items())
    )


def _render_extensional(pos_to_compound: PosToCompound) -> str:
    """Render the sequence as a position-indexed lookup table."""
    return "".join(
        f"Position {pos}: {compound}.\n"
        for pos, compound in sorted(pos_to_compound.items())
    )


@dataclass(frozen=True)
class Contexts:
    """Hold the two rendered context bodies one sequence produces."""

    #: Compact rule list.
    intensional: str
    #: Enumerated position -> compound-label table.
    extensional: str


@dataclass(frozen=True)
class Condition:
    """Specify an arm's context, padding target, and range handling.

    Attributes:
        context: Picks the context body the arm shows.
        match_tokens_to: Name of the condition whose prompt token count this
            arm must equal exactly, using whitespace padding. ``None`` means no
            padding.
        omit_range: Render from the range-free template and check that it leaks
            nothing.
        filler: Called once per replicate with the real ``period_to_label`` and
            the replicate's seed. Yields rule lines that are appended in order
            after the arm's context and before any whitespace pad, as many as
            fit under the token target. Only meaningful with
            ``match_tokens_to``.

    Raises:
        ValueError: If ``filler`` is set while ``match_tokens_to`` is ``None``.
    """

    context: Callable[[Contexts], str]
    match_tokens_to: Optional[str] = None
    omit_range: bool = False
    filler: Optional[Callable[[PeriodToLabel, int], Iterator[str]]] = None

    def __post_init__(self) -> None:
        if self.filler is not None and self.match_tokens_to is None:
            # Without a token target there is nothing to say how many filler
            # lines to render.
            raise ValueError(
                "filler needs match_tokens_to: it fills up to a token target."
            )


def related_rule_lines(
    period_to_label: PeriodToLabel, seed: int
) -> Iterator[str]:
    """Yield endless irrelevant rule lines in the form of the real rules.

    Each line is ``Every {k} positions write {label}.\\n`` for a real period
    ``k`` and a label that is unrelated to every real label: it is not a real
    label, and it neither contains nor sits inside one. The substring test
    matters because a question asks whether a position includes a label, so a
    filler label that contained a real label would change the answer.

    Labels are drawn at the real labels' length first. Only when every permitted
    (period, label) pair of that length has been yielded does the stream move to
    the next length. Each pair is yielded at most once. The stream depends only
    on ``seed`` and the real rules, never on a tokenizer.

    Cost: the pool for one length is materialised, 26**L labels. At the study's
    n=9 the real labels have 2 characters (667 permitted labels x 9 periods =
    6003 pairs), and a census over 30 seeds never needed length 3.

    Args:
        period_to_label: The replicate's real rules. Must be non-empty, with
            real labels of one length drawn from the lowercase label alphabet.
        seed: Seeds the order of the pairs.

    Yields:
        One rule line, rendered by the same renderer as the real rules.

    Raises:
        ValueError: On the first ``next()``, if the real rules are empty, if the
            real labels differ in length, or if a real label has a character
            outside the label alphabet.

    Examples:
        >>> lines = related_rule_lines({1: "ab", 2: "cd"}, seed=0)
        >>> first = next(lines)
        >>> first.startswith("Every ") and first.endswith(".\\n")
        True
    """
    real = tuple(period_to_label.values())
    if len(set(map(len, real))) != 1 or not set("".join(real)) <= set(
        _LABEL_CHARSET
    ):
        raise ValueError(
            f"real labels must be non-empty, of one length and drawn from "
            f"{_LABEL_CHARSET!r}, got {real}."
        )

    # Design: a string seed is deterministic across processes (unlike hash()
    # of a str) and leaves every numpy generator the quiz uses untouched.
    rng = random.Random(f"related_intens:{seed}")
    for length in itertools.count(len(real[0])):
        # Label-major, periods ascending, then one shuffle of the same
        # continuing rng: the order is fixed by the seed alone.
        pairs = [
            (k, x)
            for x in map(
                "".join, itertools.product(_LABEL_CHARSET, repeat=length)
            )
            if all(r not in x for r in real)
            for k in sorted(period_to_label)
        ]
        rng.shuffle(pairs)
        for k, x in pairs:
            yield _render_intensional({k: x})


# Immutable shared conditions prevent cross-caller mutation.
CONDITIONS: Mapping[str, Condition] = MappingProxyType(
    {
        "intens": Condition(context=lambda c: c.intensional),
        # The listing follows the rules, so extens is intens plus the evidence.
        "extens": Condition(context=lambda c: c.intensional + c.extensional),
        # Matches extens length to isolate prompt length.
        "noise_intens": Condition(
            context=lambda c: c.intensional, match_tokens_to="extens"
        ),
        # Omits the range because it can reveal the period-1 answer. The
        # range-free wording lives in ``Prompter.range_free_template``.
        "zero": Condition(context=lambda c: "", omit_range=True),
    }
)

# Ablation conditions are opt-in: callers merge them with ``CONDITIONS``, e.g.
# ``{**CONDITIONS, **ABLATION_CONDITIONS}``, so code that reads ``CONDITIONS``
# alone (the published reproduction) renders exactly what it always did.
ABLATION_CONDITIONS: Mapping[str, Condition] = MappingProxyType(
    {
        # The rules, then irrelevant rules of the same form, then (if needed)
        # whitespace, to the token count of extens: length matched with
        # rule-shaped text instead of whitespace alone.
        "related_intens": Condition(
            context=lambda c: c.intensional,
            match_tokens_to="extens",
            filler=related_rule_lines,
        ),
    }
)


# ``_verify_no_range_leak`` also searches the rendered prompt for the literal
# range value (e.g. "2520"). A one-digit value such as "1" occurs in ordinary
# wording ("Positions are counted starting from 1"), so it would be a false
# positive; values shorter than this are checked only via placeholders.
_MIN_SEARCHABLE_RANGE_VALUE_LEN: int = 2


def _verify_no_range_leak(
    name: str, query: dict[str, str], template: string.Template, rendered: str
) -> None:
    """Raise if ``template`` or ``rendered`` reveals ``seq_len``.

    ``range_free_template`` is caller-supplied, so ``omit_range`` alone does not
    guarantee the range is gone: the template may still substitute ``$seq_len``
    or spell the range out literally, and for the numeric count task ``seq_len``
    is the period-1 answer. A range placeholder is rejected structurally; the
    rendered text is searched only for values too long to collide with unrelated
    digits.

    Precondition: no non-range substitution contains a digit. Labels satisfy
    this by construction (``_LABEL_CHARSET`` is alphabetic and
    ``PeriodicConfig`` rejects caller labels with digits), so the only digits in
    a rendered range-free prompt come from the template's own wording or from a
    leaked range value.

    Args:
        name: Name of the information condition.
        query: Query substitutions whose range values must remain hidden.
        template: Template whose placeholders must not expose range values.

    Raises:
        KeyError: If ``query`` has no ``seq_len`` to search for.
        ValueError: If ``template`` references ``seq_len`` or ``rendered``
            contains its value when at least ``_MIN_SEARCHABLE_RANGE_VALUE_LEN``
            characters long.
    """
    if "seq_len" in template.get_identifiers():
        raise ValueError(
            f"condition {name!r} is omit_range=True but its "
            "range_free_template substitutes seq_len."
        )
    value = str(query["seq_len"])
    if len(value) >= _MIN_SEARCHABLE_RANGE_VALUE_LEN and value in rendered:
        raise ValueError(
            f"condition {name!r} is omit_range=True but its rendered "
            f"range_free_template prompt still contains seq_len={value!r}."
        )


# Starting guess for the first query's filler line count; later queries start
# from the previous query's measured count.
_FILLER_INITIAL_GUESS: int = 64
# How many whole filler lines may be dropped to make the pad reachable.
_FILLER_MAX_DROPBACKS: int = 3


class _FillerState:
    """Hold one replicate's filler stream for one condition.

    Lines are pulled lazily into a cache shared by all of the replicate's
    queries, so every query renders a prefix of the same line sequence.
    ``last_fit`` carries the previous query's line count as the next search's
    starting point.
    """

    def __init__(self, stream: Iterator[str]) -> None:
        self._stream = stream
        self.lines: list[str] = []
        self.last_fit: Optional[int] = None

    def ensure(self, n: int) -> int:
        """Pull lines until ``n`` are cached and return how many exist.

        The returned count is at most ``n``.
        """
        self.lines += itertools.islice(
            self._stream, max(n - len(self.lines), 0)
        )
        return min(n, len(self.lines))


def _largest_fitting_count(
    name: str, f: Callable[[int], int], target: int, state: _FillerState
) -> int:
    """Return the largest line count N with ``f(N) <= target``.

    Galloping search to bracket N, then bisection. It starts from the previous
    query's N when there is one (the replicate's queries differ by a few
    tokens), otherwise from a small guess; each ``f`` call tokenizes a whole
    prompt, so the search keeps those calls few.

    Args:
        name: Condition name, for messages.
        f: Token count of the prompt with the first n filler lines. Must satisfy
            ``f(0) <= target``.
        target: Token budget.
        state: Source of lines and of the starting point.

    Returns:
        N, with ``f(N) <= target < f(N + 1)`` unless the stream ended at N.

    Raises:
        ValueError: If the bracketed N does not satisfy that, which means the
            count is not monotone in the number of lines.
    """
    prev = state.last_fit
    n = _FILLER_INITIAL_GUESS if prev is None else prev
    step = n if prev is None else 1

    # Phase 1: gallop away from the guess, up while the lines fit and down while
    # they do not, until f(lo) <= target < f(hi).
    lo = hi = None
    while lo is None or hi is None:
        m = state.ensure(n)
        if f(m) <= target:
            if m < n:
                return m  # the stream ended and every line fits
            lo, n = m, m + step
        else:
            hi, n = m, max(m - step, 0)
        step *= 2

    # Phase 2: bisect to the largest fitting count.
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if f(mid) <= target:
            lo = mid
        else:
            hi = mid
    if not f(lo) <= target < f(lo + 1):
        raise ValueError(
            f"condition {name!r}: token count is not monotone in the number of "
            f"filler lines (f({lo})={f(lo)}, f({lo + 1})={f(lo + 1)}, "
            f"target {target})."
        )
    return lo


def _render_with_filler(
    name: str,
    condition: Condition,
    render: Callable[[str], str],
    base_context: str,
    target: int,
    tokenizer: Tokenizer,
    unit: str,
    state: _FillerState,
) -> str:
    """Render ``base_context`` with filler lines and whitespace to ``target``.

    After ``base_context`` come the most filler lines that fit, then whitespace
    to ``target``. The line count is found by measurement, never by an assumed
    tokens-per-line figure, and the prompt has exactly ``target`` tokens.
    Updates ``state.last_fit``.

    Raises:
        ValueError: If the context alone exceeds ``target``, if the token count
            is not monotone in the line count, or if no prompt of N, N-1, N-2 or
            N-3 lines can be padded to ``target``.
    """

    def text(n: int) -> str:
        return base_context + "".join(state.lines[:n])

    @functools.cache
    def f(n: int) -> int:
        return tokenizer.count(render(text(n)))

    if f(0) > target:
        raise ValueError(
            f"condition {name!r}: the rules alone are {f(0)} tokens, over the "
            f"{condition.match_tokens_to!r} target of {target}."
        )
    fit = state.last_fit = _largest_fitting_count(name, f, target, state)

    last_error: Optional[ValueError] = None
    for n in range(fit, max(fit - _FILLER_MAX_DROPBACKS, 0) - 1, -1):
        if f(n) == target:
            # token_matched_noise_prompt raises when the unpadded prompt is
            # already at the target, so it must not be called here.
            return render(text(n))
        try:
            return token_matched_noise_prompt(
                render, text(n), target, tokenizer, unit=unit
            )
        except ValueError as err:
            # Why drop back: the token count is a step function of the pad
            # length. After a line ending ".\n" and the template's
            # "\nQuestion:", the first pad unit costs 2 tokens under every
            # measured tokenizer, so a remainder of 1 is unreachable; under
            # some tokenizers the second unit also costs 2 (the count steps
            # 0, 2, 4, 5, 6, ...), so a remainder of 3 is unreachable too.
            # One whole line fewer leaves a larger remainder the pad can hit.
            # Do not "simplify" this away: it is needed on 13-30% of the
            # 30-seed protocol's questions, measured under the three trio
            # tokenizers.
            last_error = err
    raise ValueError(
        f"condition {name!r}: no prompt of {fit} filler lines or up to "
        f"{_FILLER_MAX_DROPBACKS} fewer could be padded to the target of "
        f"{target} tokens."
    ) from last_error


def get_periodic_prompts(
    config: PeriodicConfig,
    prompter: Prompter,
    *,
    tokenizer: Tokenizer,
    conditions: Mapping[str, Condition] = CONDITIONS,
) -> Iterable[RenderedQuery]:
    """Render every condition for each query.

    Args:
        tokenizer: Must be the model under test's own.

    Raises:
        KeyError: If a query lacks a key that a template names, or lacks
            ``seq_len`` under an ``omit_range`` condition.
        ValueError: Before rendering if a condition's ``match_tokens_to`` is
            not an unpadded condition in ``conditions``; during rendering if
            ``range_free_template`` is missing for an ``omit_range`` condition,
            if padding or filler cannot reach the target token count, if a
            range leak is detected, or if a template has a ``$`` that starts no
            placeholder.
    """
    padded = {
        n: c for n, c in conditions.items() if c.match_tokens_to is not None
    }
    for name, condition in padded.items():
        # A padded arm's own count only exists after its pad search, so a
        # chain of padded arms has nothing to bottom out on.
        if condition.match_tokens_to not in conditions.keys() - padded.keys():
            raise ValueError(
                f"condition {name!r}: "
                f"match_tokens_to={condition.match_tokens_to!r} "
                f"is not an unpadded condition of {sorted(conditions)}."
            )

    period_to_label, pos_to_compound = config.generate_sequence()
    contexts = Contexts(
        intensional=_render_intensional(period_to_label),
        extensional=_render_extensional(pos_to_compound),
    )
    unit = choose_whitespace_unit(tokenizer) if padded else ""

    # One filler stream per condition per replicate, shared by all queries.
    fillers = {
        n: _FillerState(c.filler(period_to_label, config.seed))
        for n, c in padded.items()
        if c.filler is not None
    }

    for query, answer in prompter.query_gen(
        period_to_label, pos_to_compound, config.seed
    ):
        # Keys in the caller's order; the loop renders padded arms after their
        # targets.
        prompts = dict.fromkeys(conditions, "")
        token_counts = dict.fromkeys(conditions, 0)
        for name in sorted(conditions, key=padded.__contains__):
            condition = conditions[name]
            template = prompter.template
            if condition.omit_range:
                template = prompter.range_free_template
                if template is None:
                    raise ValueError(
                        f"condition {name!r} has omit_range=True but "
                        "prompter.range_free_template is None."
                    )

            def render(context: str, template=template, query=query) -> str:
                # ``positive_info`` wins collisions so arms cannot collapse into
                # one.
                return template.substitute(query | {"positive_info": context})

            context = condition.context(contexts)
            if name not in padded:
                rendered = render(context)
                count = tokenizer.count(rendered)
            else:
                # Padding (or an exact filler fit) verifies this count.
                count = token_counts[condition.match_tokens_to]
                if name in fillers:
                    rendered = _render_with_filler(
                        name,
                        condition,
                        render,
                        context,
                        count,
                        tokenizer,
                        unit,
                        fillers[name],
                    )
                else:
                    rendered = token_matched_noise_prompt(
                        render, context, count, tokenizer, unit=unit
                    )
            if condition.omit_range:
                _verify_no_range_leak(name, query, template, rendered)
            prompts[name], token_counts[name] = rendered, count

        yield RenderedQuery(prompts, token_counts, answer)


# Fixed polarity count keeps quiz size stable across n.
MAX_QUERIES_PER_POLARITY: int = 10


def tof_membership_query_gen(
    period_to_label: PeriodToLabel,
    pos_to_compound: PosToCompound,
    seed: int,
) -> Iterable[tuple[dict[str, str], bool]]:
    """Yield True/False queries on whether a label appears at a position.

    The queries are of the form "Does label appear at position pos?".
    """
    rng = np.random.default_rng(seed)

    pools: dict[bool, list[dict[str, str]]] = {True: [], False: []}
    for pos in sorted(pos_to_compound):
        for period, label in sorted(period_to_label.items()):
            if (
                period != 1
            ):  # true for every position -- skip this trivial query
                pools[pos % period == 0].append(
                    {"pos": str(pos), "label": label}
                )

    n = min(*map(len, pools.values()), MAX_QUERIES_PER_POLARITY)

    # True block then False block, unshuffled: each query is a separate prompt,
    # so order leaks nothing.
    for answer, pool in pools.items():
        for idx in rng.choice(len(pool), n, replace=False):
            yield pool[idx], answer


def numeric_count_query_gen(
    period_to_label: PeriodToLabel,
    pos_to_compound: PosToCompound,
    seed: int,
) -> Iterable[tuple[dict[str, str], int]]:
    """Yield count queries on the positions that contain a label.

    The queries are of the form "How many positions 1..seq_len contain label?".

    Ignores ``seed`` to share the query-generator protocol; config labels remain
    seeded.
    """
    del seed  # Unused: ``Prompter.query_gen`` is called with a seed.
    seq_len = max(pos_to_compound.keys())
    for period, label in sorted(period_to_label.items()):
        yield {"label": label, "seq_len": str(seq_len)}, seq_len // period
