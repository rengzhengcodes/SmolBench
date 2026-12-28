# tests/fixtures/

`golden_quizzes.json` holds SHA-256 hashes of the prompts, answers and question
types that the induction generation pipeline must produce at the studies'
production configs; `tests/induction/test_golden_quizzes.py` regenerates and
compares them. A hash change is a generation change that must be explained, never
just re-recorded. The `zero`-arm entries are the range-free rendering (no
`$seq_len`), so a leaked range fails here too. Hashes alone cannot show *what*
changed: storing the prompt text beside them is tracked in issue #61.
