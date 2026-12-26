"""The noise-length cell on arms of unequal length.

The cell is the one of ``induction_eval.ipynb``.
"""

import json
import runpy
from types import SimpleNamespace

import pytest
from conftest import StubTokenizer

from smolbench.serving import tokenization
from tests._paths import NOTEBOOKS


def test_the_noise_length_check_covers_every_question(tmp_path, monkeypatch):
    notebook = NOTEBOOKS / "induction" / "induction_eval.ipynb"
    sources = [
        "".join(cell["source"])
        for cell in json.loads(notebook.read_text(encoding="utf-8"))["cells"]
    ]
    (source,) = [
        text for text in sources if "tok = for_model(VALIDATION_MODEL)" in text
    ]
    path = tmp_path / "cell.py"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(
        tokenization, "for_model", lambda _model: StubTokenizer()
    )
    question = SimpleNamespace(prompt="one two three")
    quizzes = {
        "intens": [question],
        "extens": [question] * 2,
        "noise_intens": [question] * 2,
    }
    names = {"VALIDATION_MODEL": "stub", "quizzes": quizzes}
    runpy.run_path(str(path), names)  # equal arms pass
    quizzes["noise_intens"].pop()
    with pytest.raises(ValueError, match="shorter than argument 1"):
        runpy.run_path(str(path), names)
