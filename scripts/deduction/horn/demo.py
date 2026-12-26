"""Run the Horn pipeline end to end on a laptop, with no model.

Renders a small rung, starts a local OpenAI-compatible server that answers every
prompt with the rung's designed proof, runs ``sweep.py`` against it under both
scoring modes, and prints the report. Every cell should pass under ``default``
scoring.

    python scripts/deduction/horn/demo.py \\
        scripts/deduction/horn/configs/demo.yaml clean
    python scripts/deduction/horn/demo.py \\
        scripts/deduction/horn/configs/demo.yaml interleaved

``style: interleaved`` writes a prose line between proof steps, the pattern that
``iclr`` scoring drops (see ``smolbench/deduction/horn/extract.py``): the
``iclr`` rows then fail and the ``default`` rows pass.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The imports below need the repository root that the lines above put on
# sys.path.
# pylint: disable=wrong-import-position
from smolbench.deduction.horn import sweep
from smolbench.experiments.run_config import RunModel, Seeds, run_from_argv
from smolbench.deduction.horn.extract import SCORING_MODES
from smolbench.deduction.horn.repro import render_rung, report

# pylint: enable=wrong-import-position

ECHO = "A step applies one library rule with x set to one constant."


class Oracle(BaseHTTPRequestHandler):
    """HTTP handler that answers each chat completion with a designed proof.

    The proof is the prompt's designed proof.
    """

    proofs: dict[str, list[str]] = {}
    sep = "\n"

    # http.server looks the handler up by this name.
    def do_POST(self):  # pylint: disable=invalid-name
        """Handle one non-streaming chat completion request."""
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        steps = self.proofs[body["messages"][-1]["content"]]
        content = "Proof:\n" + self.sep.join(steps) + "\n"
        data = json.dumps(
            {
                "model": body["model"],
                "choices": [
                    {
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # BaseHTTPRequestHandler.log_message names this argument `format`.
    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        return


def load_proofs(rung: Path) -> dict[str, list[str]]:
    """Return prompt -> designed proof steps for every rendered arm."""
    out = {}
    for meta in rung.glob("s*/*/meta.json"):
        prompt = (meta.parent / "prompt.md").read_text(encoding="utf-8")
        steps = json.loads(meta.read_text(encoding="utf-8"))["designed_proof"]
        out[prompt] = steps
    return out


class DemoRun(RunModel):
    """The keys of a demo."""

    out: str
    #: Chain length.
    m: int = 4
    seeds: Seeds = list(range(5))
    replicates: int = 1
    #: ``interleaved`` writes a prose line between proof steps.
    style: Literal["clean", "interleaved"] = "clean"


def main(argv: list[str] | None = None) -> int:
    """Render a rung, serve the oracle, and run both scoring modes.

    Then print reports.
    """
    a = run_from_argv(DemoRun, argv)
    folder = Path(a.out)

    rung = folder / f"m{a.m}"
    render_rung(rung, a.m, a.seeds)
    Oracle.proofs = load_proofs(rung)
    Oracle.sep = f"\n{ECHO}\n" if a.style == "interleaved" else "\n"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Oracle)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    rows = []
    try:
        for mode in SCORING_MODES:
            out = folder / f"rows_{a.style}_{mode}.jsonl"
            out.unlink(missing_ok=True)
            rc = sweep.run(
                sweep.EndpointRun(
                    endpoint=endpoint, model="oracle", thinking="off",
                    rung_dir=str(rung),
                    seeds=a.seeds, replicates=a.replicates, stream=False,
                    scoring=mode, out=str(out),
                )
            )  # fmt: skip
            if rc:
                print(f"sweep failed under {mode} scoring (exit {rc})")
                return rc
            rows.append(out)
    finally:
        srv.shutdown()
    for out in rows:
        print(f"\n# {out.name}")
        print(report([out]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
