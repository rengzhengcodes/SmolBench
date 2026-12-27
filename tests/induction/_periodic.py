"""Template, arms, quiz builder and tokenizers of the periodic-quiz tests."""

import string

import pytest
import tiktoken
from conftest import StubTokenizer

from smolbench.common import Numeric, ToF
from smolbench.induction.periodic import (
    CONDITIONS,
    Prompter,
    get_periodic_prompts,
    numeric_count_query_gen,
    quizzes_from_prompts,
    tof_membership_query_gen,
)

PERIODIC_TMPL = string.Template(  # covers every generator placeholder
    "CTX:\n$positive_info\nQ: How many of positions 1..$seq_len "
    "include '$label'?"
)
#: Excludes ``zero``, which requires a range-free template.
POSITIVE_ARMS = {name: c for name, c in CONDITIONS.items() if not c.omit_range}
NUMERIC_PROMPTER = Prompter(PERIODIC_TMPL, numeric_count_query_gen)
TOF_PROMPTER = Prompter(
    string.Template(
        "CTX:\n$positive_info\nQ: Does position $pos include '$label'? "
        "True/False."
    ),
    tof_membership_query_gen,
)


def build_quizzes(
    cfg, tokenizer, prompter=NUMERIC_PROMPTER, conditions=POSITIVE_ARMS
):
    """One quiz per arm of ``cfg``, True/False under ``TOF_PROMPTER``."""
    rendered = get_periodic_prompts(
        cfg, prompter, tokenizer=tokenizer, conditions=conditions
    )
    return quizzes_from_prompts(
        rendered, ToF if prompter is TOF_PROMPTER else Numeric, conditions
    )


class TiktokenTokenizer:
    """A fixed ``tiktoken`` encoding."""

    def __init__(self, encoding_name: str) -> None:
        self.name = f"tiktoken:{encoding_name}"
        self._encoding = tiktoken.get_encoding(encoding_name)

    def count(self, text: str) -> int:
        return len(self._encoding.encode(text))


def load_tokenizer(name):
    """The stub, or a tiktoken encoding (skipped if unavailable offline)."""
    if name == "stub":
        return StubTokenizer()
    try:
        return TiktokenTokenizer(name)
    # Any failure to load the encoding (network, cache miss, a tiktoken plugin's
    # own error) means that it is unavailable, so skip.
    except Exception as exc:  # pylint: disable=broad-exception-caught
        pytest.skip(f"tiktoken {name} unavailable offline: {exc}")
