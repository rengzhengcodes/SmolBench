"""The control agent's ``/attn``, ``/serve`` and fingerprint, run offline."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from smolbench.hosting.payloads import AGENT_PY
from tests._paths import load_by_path


def _job(job_id, prompt, completion, positions, mode="mass", classes=None):
    urls = [f"{job_id[1:]}r0", f"{job_id[1:]}r1"]
    return {
        "job_id": job_id,
        "prompt_token_ids": prompt,
        "completion_token_ids": completion,
        "positions": positions,
        "put_urls": [f"u{url}" for url in urls],
        "meta_put_urls": [f"m{url}" for url in urls],
        "mode": mode,
        "query_start": len(prompt),
        "classes": classes or [0] * len(prompt) + [3] * len(completion),
    }


JOBS = [_job("q0", [1, 2, 3], [4, 5], [3, 4]), _job("q1", [9], [8], [1])]
SUMMARY_JOB = _job(
    "q7", [1, 2, 3, 4], [5, 6], [5], "summary", [0, 1, 1, 2, 3, 3]
)
ATTN = {"served_model_name": "demo", "tp": 2, "jobs": []}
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


def _load(tmp_path: Path) -> ModuleType:
    (tmp_path / "agent.py").write_text(AGENT_PY)
    return load_by_path(tmp_path / "agent.py", "agent_under_test")


@pytest.fixture(name="agent")
def fixture_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ModuleType:
    """The agent asset by path; docker, bash and its folders are faked."""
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
    mod = _load(tmp_path)
    cache = tmp_path / "hf-cache"
    mod.HF_CACHE, mod.ATTN_DIR = str(cache), str(cache / "attn")
    mod.docker = Mock(
        side_effect=lambda *args, **kw: SimpleNamespace(
            stdout="", stderr="", returncode=int(args[0] == "inspect")
        )
    )
    mod.launched = []

    def popen(cmd, **kw):
        del kw  # Unused: the agent passes subprocess.Popen keywords.
        # Recorded at construction: /serve must stage `files` BEFORE docker
        # runs.
        files = [p for p in cache.rglob("*") if p.is_file()]
        mod.launched.append((cmd, {str(p.relative_to(cache)) for p in files}))
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    return mod


def write_done(
    agent: ModuleType, job_id: str, rank: int | str, body: dict
) -> None:
    path = Path(agent.ATTN_DIR, "done", f"{job_id}.r{rank}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture(name="vllm")
def fixture_vllm(
    agent: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Stand in for the local vLLM: record each request, then finish ``ranks``.

    ``before`` runs first in each request; it may raise or block.
    """
    vllm = SimpleNamespace(seen=[], ranks=RANKS, before=lambda: None)

    def urlopen(req, timeout=None):
        vllm.before()
        armed = Path(agent.ATTN_DIR, "current.json").read_text(encoding="utf-8")
        vllm.seen.append((req, timeout, json.loads(armed)))
        for rank, done in vllm.ranks.items():
            write_done(agent, json.loads(armed)["job_id"], rank, done)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(agent.urllib.request, "urlopen", urlopen)
    return vllm


def handler(agent: ModuleType):
    """A socketless, authed handler; ``states`` is ``ATTN`` at each reply."""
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
    h._attn(ATTN | {"jobs": list(jobs)})
    if wait:
        agent.ATTN_THREAD.join(timeout=30)
    return h


@pytest.mark.parametrize(
    "jobs, prompts",
    [
        (JOBS, [[1, 2, 3, 4, 5], [9, 8]]),
        ([SUMMARY_JOB, JOBS[1]], [[1, 2, 3, 4, 5, 6], [9, 8]]),
    ],
    ids=["mass", "summary"],
)
def test_attn_runs_every_job_in_order_and_reports_each_rank(
    agent, vllm, jobs, prompts
) -> None:
    h = post_attn(agent, *jobs)
    assert h.replies == [(202, {"ok": True, "jobs": 2})]
    # running is visible to the client's very first poll, not only once the
    # thread starts.
    assert h.states[0]["running"] is True
    assert (h.states[0]["total"], h.states[0]["done"]) == (2, 0)
    fixed = {"model": "demo", "max_tokens": 1, "seed": 0, "temperature": 0}
    bodies = [json.loads(req.data) for req, _, _ in vllm.seen]
    assert bodies == [fixed | {"prompt": prompt} for prompt in prompts]
    for req, timeout, _ in vllm.seen:
        assert req.full_url == "http://127.0.0.1:8000/v1/completions"
        assert req.headers["Authorization"] == "Bearer key"
        assert timeout == 1200
    # current.json, armed before the request: the other keys are copied as is.
    armed = [current for _, _, current in vllm.seen]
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
    agent, vllm, monkeypatch
) -> None:
    stale = {"ok": True, "error": None, "gate_max_rel": 9.9, "stale": True}
    for rank in (0, 1):
        write_done(agent, "q0", rank, stale)
    vllm.ranks = {}
    agent.ATTN_WAIT_S = 0.2
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    post_attn(agent, JOBS[0])
    assert list(agent.ATTN["results"]["q0"]) == ["error"]
    assert agent.ATTN["done"] == 1 and agent.ATTN["running"] is False


def test_a_failing_job_is_recorded_and_the_loop_continues(agent, vllm) -> None:
    vllm.before = Mock(side_effect=[RuntimeError("vLLM said no"), None])
    post_attn(agent, *JOBS)
    assert agent.ATTN == {
        "running": False,
        "total": 2,
        "done": 2,
        "current": None,
        "error": None,
        "results": {"q0": {"error": "vLLM said no"}, "q1": RANKS},
    }


def test_a_second_attn_while_one_runs_is_refused(agent, vllm) -> None:
    gate = threading.Event()
    vllm.before = lambda: gate.wait(20)
    post_attn(agent, JOBS[0], wait=False)
    second = post_attn(agent, JOBS[0], wait=False)
    gate.set()
    agent.ATTN_THREAD.join(timeout=30)
    assert second.replies == [(409, {"error": "attn already running"})]
    assert (agent.ATTN["running"], agent.ATTN["done"]) == (False, 1)
    seq_before = agent.ATTN_SEQ
    assert post_attn(agent, JOBS[1]).replies[0][0] == 202
    assert agent.ATTN_SEQ > seq_before


@pytest.mark.usefixtures("vllm")
def test_status_carries_the_attn_block_the_contract_lists(agent) -> None:
    h = handler(agent)
    h.path = "/status"
    h.do_GET()
    status = h.replies[0][1]
    keys = ["current", "done", "error", "results", "running", "total"]
    assert sorted(status["attn"]) == keys
    assert status["attn"]["running"] is False
    assert status["attn"]["results"] == {}
    # The pre-existing blocks survive, and the HF replay path is not shipped on
    # this branch.
    assert "healthy" in status and "replay" not in status


def test_serve_stages_files_env_before_docker_and_sweeps_stale_capture_state(
    agent,
) -> None:
    plugin = "attn_plugin/smolbench_attn/__init__.py"
    entry_points = "attn_plugin/smolbench_attn-0.1.dist-info/entry_points.txt"
    # Stale capture state from a previous serve.
    write_done(agent, "q7", 0, {"ok": True})
    current = Path(agent.ATTN_DIR, "current.json")
    current.write_text(json.dumps({"job_id": "q7", "seq": 3}), encoding="utf-8")
    env = {
        "VLLM_PLUGINS": "smolbench_attn",
        "SMOLBENCH_ATTN_DIR": "/root/.cache/huggingface/attn",
    }
    source = "def register():\n    pass\n"
    files = {plugin: source, entry_points: "[vllm.general_plugins]\n"}
    h = handler(agent)
    h._serve(SERVE | {"env": env, "files": files})
    assert h.replies == [(202, {"ok": True, "launching": "demo"})]
    ((cmd, files_present),) = agent.launched
    for name, value in env.items():
        assert f"-e {name}={value}" in cmd[2]
    assert set(files) <= files_present
    assert Path(agent.HF_CACHE, plugin).read_text(encoding="utf-8") == source
    assert not current.exists()
    assert not list(Path(agent.ATTN_DIR, "done").glob("*"))


def _without(payload, key):
    return {k: v for k, v in payload.items() if k != key}


@pytest.mark.parametrize(
    "method, payload",
    [
        ("_attn", _without(ATTN, "served_model_name")),
        ("_attn", _without(ATTN, "tp")),
        ("_attn", ATTN | {"tp": "two"}),
        ("_attn", _without(ATTN, "jobs")),
        # One malformed entry would end the thread before the jobs after it.
        *(
            ("_attn", ATTN | {"jobs": jobs})
            for jobs in (None, 1, {"q0": {}}, [{}, JOBS[1]], ["q0", JOBS[1]])
        ),
        ("_serve", _without(SERVE, "hf_model_id")),
        ("_serve", SERVE | {"tp": "two"}),
        ("_serve", SERVE | {"env": {"A": 1}}),
        ("_serve", SERVE | {"env": {"A": None}}),
        ("_serve", SERVE | {"files": {"a": None}}),
        ("_serve", SERVE | {"files": {"../escape.py": "x"}}),
        ("_serve", SERVE | {"files": {"/etc/passwd": "x"}}),
        ("_serve", SERVE | {"files": {"ok/../../escape.py": "x"}}),
    ],
)
def test_bad_payloads_are_refused_without_starting_or_stopping_anything(
    agent, tmp_path, method, payload
) -> None:
    h = handler(agent)
    getattr(h, method)(payload)
    assert h.replies[0][0] == 400
    assert agent.ATTN["running"] is False and agent.ATTN_THREAD is None
    assert agent.launched == []
    # A refused request leaves the container that serves now alone.
    agent.docker.assert_not_called()
    assert not (tmp_path / "escape.py").exists()


#: Field of the 5-token job q0 -> values the plugin cannot read (no done file,
#: so a wait of 1800 s) or would capture wrongly.
_BAD_FIELDS = {
    "mode": ("rows", None, "MASS"),
    "query_start": (5, 6, -1, None, "3", 2.5),
    "classes": (
        *([bad, 0, 0, 3, 3] for bad in (-1, -5, 5, None, "0", 0.5)),
        [0, 0, 0, 3],
        [0, 0, 0, 3, 3, 3],
        None,
    ),
    "positions": ([5], [-1], ["4"], None),
}


@pytest.mark.parametrize(
    "bad",
    [
        *(_without(JOBS[0], key) for key in ("put_urls", *_BAD_FIELDS)),
        *(
            JOBS[0] | {key: value}
            for key, values in _BAD_FIELDS.items()
            for value in values
        ),
    ],
    ids=lambda bad: str({k: v for k, v in bad.items() if JOBS[0][k] != v}),
)
def test_a_malformed_job_is_recorded_at_once_and_the_loop_continues(
    agent, vllm, bad
) -> None:
    """Nothing is armed or prefilled for it, so nothing waits for its ranks."""
    vllm.ranks = {"0": {"ok": True}, "1": {"ok": True}}
    post_attn(agent, bad, JOBS[1])
    assert list(agent.ATTN["results"].pop("q0")) == ["error"]
    assert agent.ATTN["results"] == {"q1": vllm.ranks}
    assert [armed["job_id"] for _, _, armed in vllm.seen] == ["q1"]


def test_the_agent_asset_stays_stdlib_only_and_heredoc_safe() -> None:
    assert "import threading" in AGENT_PY and "import requests" not in AGENT_PY
    assert "AGENT_EOF" not in AGENT_PY


def test_fingerprint_computes_the_weights_digest_from_a_synthetic_cache(
    tmp_path,
) -> None:
    """A fresh interpreter runs the asset; nothing is faked."""
    env = {
        "CONTROL_TOKEN": "tok",
        "VLLM_API_KEY": "key",
        "VLLM_IMAGE": "vllm/vllm-openai@sha256:deadbeef",
        "SMOLBENCH_CACHE_HUB": str(tmp_path / "hub"),
    }
    snapshots = tmp_path / "hub" / "models--acme--demo-7b" / "snapshots"
    snapshot = snapshots / "deadbeefcafe"
    snapshot.mkdir(parents=True)
    index = b'{"weight_map": {}}'
    (snapshot / "model.safetensors.index.json").write_bytes(index)
    sizes = [
        ("model-00001-of-00002.safetensors", 100),
        ("model-00002-of-00002.safetensors", 200),
    ]
    for name, size in sizes:
        (snapshot / name).write_bytes(b"a" * size)
    (tmp_path / "agent.py").write_text(AGENT_PY)
    script = (
        "import json, runpy\n"
        "fingerprint = runpy.run_path('agent.py')['fingerprint']\n"
        "fingerprint.__globals__['LAST_HF_ID'] = 'acme/demo-7b'\n"
        "print(json.dumps(fingerprint()))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=os.environ | env,
        stdout=subprocess.PIPE,
        timeout=60,
        check=True,
    )
    fp = json.loads(proc.stdout)  # so the agent itself prints nothing
    assert fp["hf_snapshots"] == ["deadbeefcafe"]
    # Digest spec: index bytes + repr of sorted (filename, size) pairs.
    digest = hashlib.sha256(index + repr(sizes).encode()).hexdigest()
    assert fp["weights_digest"] == digest
    # The docker and nvidia-smi probes degrade to None and never raise.
    assert isinstance(fp["image_repo_digests"], list | None)
    assert isinstance(fp["nvidia_smi"], str | None)
