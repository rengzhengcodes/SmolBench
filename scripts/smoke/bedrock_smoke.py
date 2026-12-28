"""Run a Bedrock-mantle live smoke test: list_models plus one seeded evaluate.

Checks ``smolbench/serving/bedrock.py`` end to end: ``list_models``, the
default bedrock-mantle base URL built at call time,
``get_model_context_length``'s env-or-default path, and one seeded inference
round trip.
"""

import os

# aws-bedrock-token-generator: declared in the project's `aws` extra.
from aws_bedrock_token_generator import provide_token

from smolbench.common import Numeric
from smolbench.serving import provider
from smolbench.serving import bedrock as aws

os.environ["AWS_BEARER_TOKEN_BEDROCK"] = provide_token(region="us-east-1")
os.environ["AWS_REGION"] = "us-east-1"
os.environ["INFERENCE_PROVIDER"] = "aws"

models = aws.list_models()
print(f"list_models: {len(models)} models; sample: {models[:5]}", flush=True)
assert len(models) > 10

ctx = aws.get_model_context_length("anything")
print(f"get_model_context_length default: {ctx}")
assert ctx == 200000

# A small, cheap, non-reasoning chat model for the content check. gemma-3, not
# gemma-4: google.gemma-4-* 401s for this account ("Berm is not enabled") even
# though it appears in the catalog.
preferred = [
    m
    for m in models
    if "qwen3-8b" in m or "mistral-small" in m.lower() or "gemma-3" in m.lower()
]
model = preferred[0] if preferred else models[0]
print(f"evaluate model: {model}")

how = "Answer with exactly one integer and nothing else."
quiz = tuple(
    Numeric(prompt=f"What is {a} + {b}? {how}", answer=a + b)
    for a, b in ((7, 8), (12, 30))
)
marks = provider.evaluate(
    quiz, model, seed=1776, max_parallel=2, show_progress=False
)
print(
    f"evaluate: correct={marks.correct} incorrect={marks.incorrect} "
    f"invalid={marks.invalid}"
)
for m in marks.marks:
    print(
        f"  response={m.response!r} score={m.score} "
        f"reasoning={"yes" if m.reasoning else "no"}"
    )
assert marks.correct + marks.incorrect + marks.invalid == 2
print("bedrock smoke: OK")
