"""Run Horn-bench rungs against AWS Bedrock (Converse API), one request per cell.

Uses the same cells, rows, resume keys, and scoring as `sweep.py` over `bedrock-runtime`
`converse_stream` with `AWS_BEARER_TOKEN_BEDROCK` (from the repo's `.env`) or the caller's AWS
session. Sends `system.md` as the system message, the prompt as the user message, a sampling
temperature, an output cap trimmed per cell to fit `context_length`, and optional
model-specific request fields (`extra_fields`). Separates reasoning content blocks from
answer text, takes the last `derive` block after stripping inline reasoning, and scores
`stopReason == max_tokens` as `length`.

`BedrockRun` and `sweep.SweepRun` list the keys of a run and their defaults; `--dry-run` lists
cells and the request settings and sends nothing.

Example:
    python scripts/deduction/horn/bedrock_sweep.py <config.yaml> glm-4.7-flash [--dry-run]

    runs:
      glm-4.7-flash: {model: zai.glm-4.7-flash, spec_key: glm-4.7-flash, rung_dir: <rung>,
                      arms: [lem], replicates: 1, out: results/glm-4.7-flash.jsonl}
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(REPO_ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# pylint: disable=wrong-import-position
import sweep  # noqa: E402  (scripts/deduction/horn/sweep.py, same directory)
from smolbench.deduction.horn.render import Rendered  # noqa: E402
from smolbench.core.llm_compat.client import ChatResult  # noqa: E402
from smolbench.core.run_config import run_from_argv  # noqa: E402

_STOP_TO_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}


class BedrockClient:
    """Converse client for one region matching `ChatClient.complete` for `sweep.run_cell`.

    Attributes:
        client: `bedrock-runtime` client whose own config controls timeouts and retries.
    """

    def __init__(self, client: Any, region: str) -> None:
        self.client = client
        self.region = region

    def complete(
        self, prompt: str, model: str, seed: int, *, system: str, extra_args: dict, **_unused: Any
    ) -> ChatResult:
        """Run one streamed Converse call and collect it into a `ChatResult`.

        Converse ignores `seed`.

        Args:
            extra_args: Dict with `max_tokens`, `temperature`, and `extra_fields` (or None).
        """
        del seed
        kw = {
            "modelId": model,
            "system": [{"text": system}],
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            "inferenceConfig": {
                "maxTokens": extra_args["max_tokens"],
                "temperature": extra_args["temperature"],
            },
        }
        if extra_args["extra_fields"]:
            kw["additionalModelRequestFields"] = extra_args["extra_fields"]
        text: list[str] = []
        reasoning: list[str] = []
        stop = None
        usage: dict = {}
        for ev in self.client.converse_stream(**kw)["stream"]:
            if "contentBlockDelta" in ev:
                d = ev["contentBlockDelta"]["delta"]
                if "text" in d:
                    text.append(d["text"])
                elif "reasoningContent" in d:
                    reasoning.append(d["reasoningContent"].get("text", ""))
            elif "messageStop" in ev:
                stop = ev["messageStop"].get("stopReason")
            elif "metadata" in ev:
                usage = ev["metadata"].get("usage", {})
        return ChatResult(
            content="".join(text),
            reasoning="".join(reasoning) or None,
            prompt_tokens=usage.get("inputTokens", 0),
            completion_tokens=usage.get("outputTokens", 0),
            cached_prompt_tokens=usage.get("cacheReadInputTokens", 0),
            total_tokens=usage.get("totalTokens"),
            model=model,
            finish_reason=_STOP_TO_FINISH.get(stop or "", stop or "unknown"),
        )


def connect(region: str, st: sweep.Settings) -> BedrockClient:
    """Build a `BedrockClient` for `region`.

    Loads `.env` from the repository root so `AWS_BEARER_TOKEN_BEDROCK` is used when set;
    otherwise falls back to the standard AWS credential chain (such as an `aws login` session).
    """
    import boto3  # pylint: disable=import-outside-toplevel
    from botocore.config import Config  # pylint: disable=import-outside-toplevel
    from dotenv import load_dotenv  # pylint: disable=import-outside-toplevel

    load_dotenv(REPO_ROOT / ".env")
    config = Config(
        read_timeout=st.timeout,
        connect_timeout=30,
        retries={"max_attempts": st.max_retries, "mode": "adaptive"},
    )
    return BedrockClient(boto3.client("bedrock-runtime", region_name=region, config=config), region)


def run_cell(client: BedrockClient, cell: sweep.Cell, st: sweep.Settings) -> dict:
    """Run `sweep.run_cell` with Bedrock row fields (`ts` records the send time)."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def base_row(cell: sweep.Cell, st: sweep.Settings, rendered: Rendered | None) -> dict:
        row = sweep.cell_fields(cell, st) | {
            "provider": f"bedrock:{client.region}",
            "sampling": st.extra_args | {"context_length": st.context_length},
            "ts": ts,
        }
        return row | ({"n_prompt_tokens_rendered": rendered.n_tokens} if rendered else {})

    row = sweep.run_cell(client, cell, st, base_row)
    row.pop("max_tokens_sent", None)
    return row


class BedrockRun(sweep.SweepRun):
    """The keys of a Bedrock sweep."""

    region: str = "us-east-2"
    #: ``additionalModelRequestFields`` (e.g. a thinking switch).
    extra_fields: Optional[dict[str, Any]] = None
    max_retries: int = 6
    concurrency: int = 4


def run(a: BedrockRun, dry_run: bool = False) -> int:
    """Run one Bedrock sweep and return the exit code of `sweep.run_sweep`."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    st = sweep.Settings(
        model=a.model,
        spec_key=a.spec_key or a.model,
        extra_args={
            "max_tokens": a.max_tokens,
            "temperature": a.temperature,
            "extra_fields": a.extra_fields,
        },
        context_length=a.context_length,
        timeout=a.timeout,
        max_retries=a.max_retries,
        system_prompt=None,
        scoring=a.scoring,
    )
    return sweep.run_sweep(a, st, lambda: connect(a.region, st), run_cell, dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    """Run the sweep a run file describes; return 1 if any cell is missing or failed."""
    a, given = run_from_argv(BedrockRun, argv, switches=("--dry-run",))
    return run(a, dry_run="--dry-run" in given)


if __name__ == "__main__":
    sys.exit(main())
