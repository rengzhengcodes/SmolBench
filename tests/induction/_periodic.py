"""Test template, arms and quiz builder shared by the periodic-quiz tests."""

import string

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
    """Render ``cfg`` into one quiz per arm.

    The quizzes are True/False when ``prompter`` is ``TOF_PROMPTER``.
    """
    rendered = get_periodic_prompts(
        cfg, prompter, tokenizer=tokenizer, conditions=conditions
    )
    return quizzes_from_prompts(
        rendered, ToF if prompter is TOF_PROMPTER else Numeric, conditions
    )
