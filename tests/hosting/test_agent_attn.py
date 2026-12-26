"""The control agent's ``/attn`` endpoint and ``/serve``'s env/files.

They are run offline from the asset.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from smolbench.hosting.payloads import AGENT_PY
from tests._paths import load_by_path

ROWS_JOBS = [
    {
        "job_id": "q0",
        "prompt_token_ids": [1, 2, 3],
        "completion_token_ids": [4, 5],
        "positions": [3, 4],
        "put_urls": ["u0r0", "u0r1"],
        "meta_put_urls": ["m0r0", "m0r1"],
    },
    {
        "job_id": "q1",
        "prompt_token_ids": [9],
        "completion_token_ids": [8],
        "positions": [1],
        "put_urls": ["u1r0", "u1r1"],
        "meta_put_urls": ["m1r0", "m1r1"],
    },
]
MASS_JOB = {
    "job_id": "q7",
    "prompt_token_ids": [1, 2, 3, 4],
    "completion_token_ids": [5, 6],
    "positions": [5],
    "put_urls": ["u7r0", "u7r1"],
    "meta_put_urls": ["m7r0", "m7r1"],
    "mode": "mass",
    "query_start": 4,
    "classes": [0, 1, 1, 2, 3, 3],
}
RANKS = {
    str(r): {"ok": True, "error": None, "gate_max_rel": g}
    for r, g in enumerate((0.001, 0.002))
}
SERVE = {
    "served_model_name": "demo",
    "hf_model_id": "acme/demo",
    "tp": 2,
    "max_model_len": 4096,
    "vllm_args": ["--enforce-eager"],
}


@pytest.fixture(name="agent")
def fixture_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ModuleType:
    """The agent asset loaded by path, with its surroundings faked.

    Docker, the bash launcher and its directories are faked.
    """
    env = {
        "CONTROL_TOKEN": "tok",
        "VLLM_API_KEY": "key",
        "HF_TOKEN": "hf",
        "SMOLBENCH_VLLM_PORT": "8000",
        "VLLM_IMAGE": "vllm/vllm-openai@sha256:deadbeef",
        "SMOLBENCH_RUN_DIR": str(tmp_path),
        "SMOLBENCH_CACHE_HUB": str(tmp_path / "hub"),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "agent.py").write_text(AGENT_PY)
    mod = load_by_path(tmp_path / "agent.py", "agent_under_test")
    cache = tmp_path / "hf-cache"
    mod.HF_CACHE, mod.ATTN_DIR = str(cache), str(cache / "attn")
    mod.docker = lambda *args, **kw: SimpleNamespace(
        stdout="", stderr="", returncode=int(args[0] == "inspect")
    )
    mod.launched = []

    def popen(cmd, **kw):
        del kw  # Unused: the agent passes subprocess.Popen keywords.
        # Recorded at construction: /serve must stage `files` BEFORE docker
        # runs.
        mod.launched.append(
            (
                cmd,
                {
                    str(p.relative_to(cache))
                    for p in cache.rglob("*")
                    if p.is_file()
                },
            )
        )
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    return mod


def write_done(
    agent: ModuleType, job_id: str, rank: int | str, body: dict
) -> None:
    path = Path(agent.ATTN_DIR, "done", f"{job_id}.r{rank}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture(name="requests_seen")
def fixture_requests_seen(
    agent: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> list[SimpleNamespace]:
    """Stand in for the local vLLM.

    Record each request, then let both ranks finish.
    """
    seen: list[SimpleNamespace] = []

    def urlopen(req, timeout=None):
        current = json.loads(
            Path(agent.ATTN_DIR, "current.json").read_text(encoding="utf-8")
        )
        seen.append(
            SimpleNamespace(
                url=req.full_url,
                headers=dict(req.headers),
                body=json.loads(req.data),
                timeout=timeout,
                current=current,
            )
        )
        for rank, done in RANKS.items():
            write_done(agent, current["job_id"], rank, done)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(agent.urllib.request, "urlopen", urlopen)
    return seen


def handler(agent: ModuleType):
    """A socketless, authed handler.

    ``states`` is ``ATTN`` as it was at each reply.
    """
    h = agent.Handler.__new__(agent.Handler)
    h.replies, h.states = [], []

    def reply(code, body):
        h.replies.append((code, json.loads(json.dumps(body))))
        h.states.append(dict(agent.ATTN))

    h._reply = reply
    h._authed = lambda: True
    return h


def post_attn(agent: ModuleType, *jobs: dict, wait: bool = True):
    h = handler(agent)
    h._attn({"served_model_name": "demo", "tp": 2, "jobs": list(jobs)})
    if wait:
        agent.ATTN_THREAD.join(timeout=30)
    return h


@pytest.mark.parametrize(
    "jobs, prompts",
    [
        (ROWS_JOBS, [[1, 2, 3, 4, 5], [9, 8]]),
        ([MASS_JOB, ROWS_JOBS[1]], [[1, 2, 3, 4, 5, 6], [9, 8]]),
    ],
    ids=["rows", "mass"],
)
def test_attn_runs_every_job_in_order_and_reports_each_rank(
    agent, requests_seen, jobs, prompts
) -> None:
    h = post_attn(agent, *jobs)
    assert h.replies == [(202, {"ok": True, "jobs": 2})]
    # running is visible to the client's very first poll, not only once the
    # thread starts.
    assert h.states[0]["running"] is True
    assert (h.states[0]["total"], h.states[0]["done"]) == (2, 0)
    assert [r.body for r in requests_seen] == [
        {
            "model": "demo",
            "prompt": p,
            "max_tokens": 1,
            "seed": 0,
            "temperature": 0,
        }
        for p in prompts
    ]
    for req in requests_seen:
        assert req.url == "http://127.0.0.1:8000/v1/completions"
        assert req.headers["Authorization"] == "Bearer key"
        assert req.timeout == 1200
    # current.json, armed before the request: mass keys are copied verbatim, a
    # rows job gains none.
    armed = [r.current for r in requests_seen]
    assert armed == [
        {k: v for k, v in job.items() if not k.endswith("_token_ids")}
        | {"seq": doc["seq"], "n_tokens": len(prompt)}
        for job, prompt, doc in zip(jobs, prompts, armed)
    ]
    # seq strictly increases: the plugin drops any job whose seq it has already
    # finished.
    assert armed[1]["seq"] > armed[0]["seq"]
    assert agent.ATTN == {
        "running": False,
        "total": 2,
        "done": 2,
        "current": None,
        "error": None,
        "results": {job["job_id"]: RANKS for job in jobs},
    }
    assert not Path(agent.ATTN_DIR, "current.json").exists()


def test_stale_done_files_are_never_read_as_this_jobs_result(
    agent, monkeypatch
) -> None:
    for rank in (0, 1):
        write_done(
            agent,
            "q0",
            rank,
            {"ok": True, "error": None, "gate_max_rel": 9.9, "stale": True},
        )
    agent.ATTN_WAIT_S = 0.2
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        agent.urllib.request,
        "urlopen",
        lambda req, timeout=None: io.BytesIO(b"{}"),
    )
    post_attn(agent, ROWS_JOBS[0])
    assert list(agent.ATTN["results"]["q0"]) == ["error"]
    assert agent.ATTN["done"] == 1 and agent.ATTN["running"] is False


def test_a_failing_job_is_recorded_and_the_loop_continues(
    agent, requests_seen, monkeypatch
) -> None:
    del requests_seen  # Unused: the fixture is asked for its stand-in vLLM.
    answer, calls = agent.urllib.request.urlopen, []

    def flaky(req, timeout=None):
        calls.append(req)
        if len(calls) == 1:
            raise RuntimeError("vLLM said no")
        return answer(req, timeout)

    monkeypatch.setattr(agent.urllib.request, "urlopen", flaky)
    post_attn(agent, *ROWS_JOBS)
    assert agent.ATTN["results"] == {
        "q0": {"error": "vLLM said no"},
        "q1": RANKS,
    }
    assert (agent.ATTN["done"], agent.ATTN["running"], agent.ATTN["error"]) == (
        2,
        False,
        None,
    )


def test_a_second_attn_while_one_runs_is_refused(
    agent, requests_seen, monkeypatch
) -> None:
    del requests_seen  # Unused: the fixture is asked for its stand-in vLLM.
    answer, gate = agent.urllib.request.urlopen, threading.Event()

    def blocked(req, timeout=None):
        gate.wait(20)
        return answer(req, timeout)

    monkeypatch.setattr(agent.urllib.request, "urlopen", blocked)
    post_attn(agent, ROWS_JOBS[0], wait=False)
    second = post_attn(agent, ROWS_JOBS[0], wait=False)
    gate.set()
    agent.ATTN_THREAD.join(timeout=30)
    assert second.replies == [(409, {"error": "attn already running"})]
    assert (agent.ATTN["running"], agent.ATTN["done"]) == (False, 1)
    seq_before = agent.ATTN_SEQ
    assert post_attn(agent, ROWS_JOBS[1]).replies[0][0] == 202
    assert agent.ATTN_SEQ > seq_before


def test_status_carries_the_attn_block_the_contract_lists(
    agent, requests_seen
) -> None:
    del requests_seen  # Unused: the fixture is asked for its stand-in vLLM.
    h = handler(agent)
    h.path = "/status"
    h.do_GET()
    status = h.replies[0][1]
    assert sorted(status["attn"]) == [
        "current",
        "done",
        "error",
        "results",
        "running",
        "total",
    ]
    assert (
        status["attn"]["running"] is False and status["attn"]["results"] == {}
    )
    assert "healthy" in status  # the pre-existing blocks survive
    assert (
        "replay" not in status
    )  # the HF replay path is not shipped on this branch


def test_serve_stages_files_env_before_docker_and_sweeps_stale_capture_state(
    agent,
) -> None:
    plugin = "attn_plugin/smolbench_attn/__init__.py"
    entry_points = "attn_plugin/smolbench_attn-0.1.dist-info/entry_points.txt"
    write_done(
        agent, "q7", 0, {"ok": True}
    )  # stale capture state from a previous serve
    Path(agent.ATTN_DIR, "current.json").write_text(
        json.dumps({"job_id": "q7", "seq": 3}), encoding="utf-8"
    )
    h = handler(agent)
    h._serve(
        SERVE
        | {
            "env": {
                "VLLM_PLUGINS": "smolbench_attn",
                "SMOLBENCH_ATTN_DIR": "/root/.cache/huggingface/attn",
            },
            "files": {
                plugin: "def register():\n    pass\n",
                entry_points: "[vllm.general_plugins]\n",
            },
        }
    )
    assert h.replies == [(202, {"ok": True, "launching": "demo"})]
    ((cmd, files_present),) = agent.launched
    assert "-e VLLM_PLUGINS=smolbench_attn" in cmd[2]
    assert "-e SMOLBENCH_ATTN_DIR=/root/.cache/huggingface/attn" in cmd[2]
    assert {plugin, entry_points} <= files_present
    assert (
        Path(agent.HF_CACHE, plugin).read_text(encoding="utf-8")
        == "def register():\n    pass\n"
    )
    assert not Path(agent.ATTN_DIR, "current.json").exists()
    assert not list(Path(agent.ATTN_DIR, "done").glob("*"))


@pytest.mark.parametrize(
    "method, payload",
    [
        ("_attn", {"tp": 2, "jobs": []}),  # no model name
        ("_attn", {"served_model_name": "d", "jobs": []}),  # no tp
        (
            "_attn",
            {"served_model_name": "d", "tp": 2, "jobs": {"q0": {}}},
        ),  # jobs not a list
        (
            "_attn",
            {
                "served_model_name": "d",
                "tp": 2,
                "jobs": [
                    {k: v for k, v in ROWS_JOBS[0].items() if k != "put_urls"}
                ],
            },
        ),
        ("_attn", {"served_model_name": "d", "tp": "two", "jobs": []}),
        ("_serve", SERVE | {"env": {"A": 1}}),
        ("_serve", SERVE | {"env": {"A": None}}),
        ("_serve", SERVE | {"files": {"../escape.py": "x"}}),
        ("_serve", SERVE | {"files": {"/etc/passwd": "x"}}),
        ("_serve", SERVE | {"files": {"ok/../../escape.py": "x"}}),
    ],
)
def test_bad_payloads_are_refused_without_starting_anything(
    agent, tmp_path, method, payload
) -> None:
    h = handler(agent)
    getattr(h, method)(payload)
    assert h.replies[0][0] == 400
    assert agent.ATTN["running"] is False and agent.ATTN_THREAD is None
    assert agent.launched == []
    assert not (tmp_path / "escape.py").exists()


def test_the_agent_asset_stays_stdlib_only_and_heredoc_safe() -> None:
    assert "import threading" in AGENT_PY and "import requests" not in AGENT_PY
    assert "AGENT_EOF" not in AGENT_PY
