"""The fakes and helpers that more than one test file uses.

``FakeAws`` is the one in-memory AWS client (S3 over a dict, every other
operation from scripted replies), ``CaptureBox`` the one fake capture instance,
``CharTokenizer`` the one stub tokenizer of the replay tests. The rest builds
what those tests feed them: synthetic captures, stored runs, Horn cells and the
stubbed calls of ``notebooks/ablations/attention_replay.py``.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import inspect
import io
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import huggingface_hub
import numpy as np
import pytest
from botocore.exceptions import ClientError

from smolbench.common import Mark, Marks, Numeric
from smolbench.experiments import attention, attention_analysis
from smolbench.common.quiz import COMPLIANT
from smolbench.io.result_files import marks_to_yaml, yaml_dumps
from smolbench.serving import provider
from smolbench.serving import vllm as specs
from smolbench.serving.tokenization import HFTokenizer, pinned_revision
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests._paths import load_by_path

GEMMA, NEMO, DSV31 = (
    "gemma-4-31b",
    "nemotron-3-super-120b-a12b",
    "deepseek-v3.1",
)


def raiser(exc: BaseException) -> Callable[..., Any]:
    """A function that raises ``exc`` whatever it is called with."""

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return fail


def _argv(folder: Path, **keys: Any) -> list[str]:
    """Write ``keys`` as the one run of a run file; return its command line."""
    config = folder / "config.yaml"
    config.write_text(yaml_dumps({"runs": {"one": keys}}))
    return [str(config), "one"]


# ------------------------------------------------------------------ AWS


def client_error(
    code: str, operation: str = "Operation", status: int = 400
) -> ClientError:
    """The botocore error of a failed call."""
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        operation,
    )


#: S3 operation -> (arguments boto3 needs, further arguments the repository
#: sends).
_S3_ARGUMENTS = {
    "put_object": ({"Bucket", "Key", "Body"}, {"IfNoneMatch", "ContentType"}),
    "copy_object": ({"Bucket", "Key", "CopySource"}, {"TaggingDirective"}),
    "get_object": ({"Bucket", "Key"}, set()),
    "head_object": ({"Bucket", "Key"}, set()),
    "list_objects_v2": ({"Bucket"}, {"Prefix", "MaxKeys", "ContinuationToken"}),
    "presign": ({"Bucket", "Key"}, {"ContentType", "IfNoneMatch"}),
}


def _check_s3_arguments(operation: str, kwargs: dict) -> None:
    """Refuse a call boto3 would refuse.

    Such a call has a missing, empty or misspelled argument.
    """
    required, optional = _S3_ARGUMENTS[operation]
    missing, unknown = {
        n for n in required if not kwargs.get(n) and n != "Body"
    }, set(kwargs) - required - optional
    if (
        missing
        or unknown
        or ("Body" in required and not isinstance(kwargs.get("Body"), bytes))
    ):
        raise TypeError(
            f"{operation}: missing {sorted(missing)}, "
            f"unknown {sorted(unknown)}, got {sorted(kwargs)}"
        )


def set_fake_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set a key that lets boto3 build a client without a lookup.

    The key reaches nothing.
    """
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, "/dev/null")
    # Botocore would refuse the fake key once an inherited expiry has passed.
    monkeypatch.delenv("AWS_CREDENTIAL_EXPIRATION", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x" * 40)


class FakeAws:
    """In-memory AWS client: S3 over ``objects``, the rest from ``replies``.

    An S3 call with a missing or unknown argument is a ``TypeError``, as in
    boto3. ``objects`` is one ``bucket``, the one the first S3 call names unless
    a test sets it: a call that names (or copies from) another fails the test. A
    listing is one page unless ``page_size`` is set.

    ``calls`` holds every ``(operation, kwargs)`` in order (a refused put is not
    a call), and ``sent(operation)`` the kwargs of one operation. A reply is a
    value, an exception to raise or a function of the kwargs; an operation
    without one answers ``default(operation, **kwargs)``, or is an
    ``AttributeError`` when there is no default. ``append_only`` makes a write
    to an existing key fail the test, and ``etags`` overrides an object's ETag.
    """

    def __init__(
        self,
        objects: dict[str, bytes] | None = None,
        *,
        append_only: bool = False,
        replies: dict[str, Any] | None = None,
        default: Callable[..., Any] | None = None,
    ) -> None:
        self.objects = {} if objects is None else objects
        self.bucket: str | None = None
        self.append_only, self.replies, self.default = (
            append_only,
            dict(replies or {}),
            default,
        )
        self.etags: dict[str, str] = {}
        self.page_size: int | None = None  # keys per ``list_objects_v2`` page
        self.calls: list[tuple[str, dict]] = []

    def fresh(self, service: str, region: str | None = None) -> FakeAws:
        """Stand in for ``storage.s3.fresh_client``."""
        self.calls.append(
            ("fresh_client", {"service": service, "region": region})
        )
        return self

    def sent(self, operation: str) -> list[dict]:
        return [kwargs for name, kwargs in self.calls if name == operation]

    @property
    def puts(self) -> list[str]:
        return [kwargs["Key"] for kwargs in self.sent("put_object")]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or (
            name not in self.replies and self.default is None
        ):
            raise AttributeError(name)

        def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            reply = self.replies.get(
                name,
                functools.partial(self.default, name) if self.default else None,
            )
            if isinstance(reply, BaseException):
                raise reply
            return reply(**kwargs) if callable(reply) else reply

        return call

    def _check(self, operation: str, kwargs: dict) -> None:
        _check_s3_arguments(operation, kwargs)
        self.bucket = self.bucket or kwargs["Bucket"]
        named = {kwargs["Bucket"], kwargs.get("CopySource", kwargs)["Bucket"]}
        assert named == {
            self.bucket
        }, f"{operation} on bucket(s) {sorted(named)}, not {self.bucket!r}"

    def _body(self, operation: str, kwargs: dict, code: str) -> bytes:
        self._check(operation, kwargs)
        self.calls.append((operation, kwargs))
        if kwargs["Key"] not in self.objects:
            raise client_error(code, operation, 404)
        return self.objects[kwargs["Key"]]

    def _refuse_overwrite(self, kwargs: dict) -> None:
        exists = self.append_only and kwargs["Key"] in self.objects
        assert not exists, f"overwrote s3://{kwargs["Bucket"]}/{kwargs["Key"]}"

    def put_object(self, **kwargs: Any) -> None:
        self._check("put_object", kwargs)
        key = kwargs["Key"]
        # S3's conditional write: "*" refuses to replace an existing key.
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            raise client_error("PreconditionFailed", "PutObject", 412)
        self._refuse_overwrite(kwargs)
        self.calls.append(("put_object", kwargs))
        self.objects[key] = kwargs["Body"]

    def copy_object(self, **kwargs: Any) -> None:
        self._check("copy_object", kwargs)
        self._refuse_overwrite(kwargs)
        self.calls.append(("copy_object", kwargs))
        self.objects[kwargs["Key"]] = self.objects[kwargs["CopySource"]["Key"]]

    def get_object(self, **kwargs: Any) -> dict:
        return {
            "Body": io.BytesIO(self._body("get_object", kwargs, "NoSuchKey"))
        }

    def head_object(self, **kwargs: Any) -> dict:
        return {"ContentLength": len(self._body("head_object", kwargs, "404"))}

    def list_objects_v2(self, **kwargs: Any) -> dict:
        self._check("list_objects_v2", kwargs)
        self.calls.append(("list_objects_v2", kwargs))
        keys = sorted(
            k for k in self.objects if k.startswith(kwargs.get("Prefix", ""))
        )
        # The token is the index of the next page's first key, as an opaque
        # string.
        start = int(kwargs.get("ContinuationToken", 0))
        stop = min(
            [len(keys)]
            + [
                start + n
                for n in (self.page_size, kwargs.get("MaxKeys"))
                if n is not None
            ]
        )
        entries = [
            {
                "Key": k,
                "Size": len(self.objects[k]),
                "ETag": self.etags.get(
                    k, f'"{hashlib.md5(self.objects[k]).hexdigest()}"'
                ),
            }
            for k in keys[start:stop]
        ]
        more = {"NextContinuationToken": str(stop)} if stop < len(keys) else {}
        return {"Contents": entries, "IsTruncated": bool(more), **more}

    def get_paginator(self, operation: str) -> FakeAws:
        assert operation == "list_objects_v2"
        return self

    def paginate(self, **kwargs: Any) -> Iterator[dict]:
        """One key per page, plus a trailing page carrying no ``Contents``."""
        more = True
        while more:
            listing = self.list_objects_v2(**kwargs)
            yield from ({"Contents": [entry]} for entry in listing["Contents"])
            if more := listing["IsTruncated"]:
                kwargs["ContinuationToken"] = listing["NextContinuationToken"]
        yield {}

    # boto3 fixes the argument names Params and ExpiresIn.
    def generate_presigned_url(
        self,
        op: str,
        Params: dict,  # pylint: disable=invalid-name
        ExpiresIn: int,  # pylint: disable=invalid-name
    ) -> str:
        assert op == "put_object"
        self._check("presign", Params)
        self.calls.append(("presign", Params))
        # Mirror a SigV4 URL: the signed-headers list names If-None-Match only
        # when the condition was passed, as boto3 does under
        # signature_version="s3v4".
        signed = "content-type%3Bhost" + (
            "%3Bif-none-match" if Params.get("IfNoneMatch") == "*" else ""
        )
        return (
            f"https://signed/{Params["Key"]}?ttl={ExpiresIn}"
            f"&X-Amz-SignedHeaders={signed}"
        )


# ------------------------------------------------------------------ quizzes


def make_quizzes(seed: int, model: str) -> dict[str, tuple[Numeric, ...]]:
    """Two ``intens`` questions and one ``extens`` question.

    The counts are uneven, to test pooled slicing.
    """
    return {
        "intens": (
            Numeric(prompt=f"i1/{seed}/{model}", answer=1),
            Numeric(prompt=f"i2/{seed}/{model}", answer=2),
        ),
        "extens": (Numeric(prompt=f"e1/{seed}/{model}", answer=3),),
    }


def compliant_marks(model: str, rows: Iterable[tuple]) -> Marks:
    """Compliant marks of (query, answer, response, score[, reasoning]) rows."""
    return Marks(
        model, tuple(Mark(*row[:4], COMPLIANT, *row[4:]) for row in rows)
    )


def stub_study() -> dict[str, Any]:
    """The arguments, fresh each call, of a study over ``make_quizzes``."""
    return {
        "archetype_tags": {"stub-model": "decode"},
        "make_quizzes": make_quizzes,
        "info_types": ("intens", "extens"),
    }


def graded_marks(
    quiz: Sequence[Numeric], model: str, *, right: bool = True
) -> Marks:
    """The marks of a model on ``quiz``.

    The model answers every question of ``quiz`` correctly, or with "0".
    """
    rows = (
        (q.prompt, q.answer, str(q.answer) if right else "0", int(right))
        for q in quiz
    )
    return compliant_marks(model, rows)


# ----------------------------------------------------------- synthetic captures

#: A global layer without and one with a sink: the layers of ``CONFIG``.
TWO_LAYERS = ((0, False), (0, True))


def _plogp(p: np.ndarray) -> np.ndarray:
    return np.where(p > 0.0, p * np.log(np.where(p > 0.0, p, 1.0)), 0.0)


def summarize_rows(
    mass,
    entropy,
    sink,
    prompt_entropy,
    classes,
    query_start,
    prompt_entropy_by_class=None,
) -> dict:
    """The summary-mode definition, applied to per-row arrays in float64.

    This is the reference the plugin's summary must match: the sums over the
    response rows of the mass-mode per-row statistics, with ``prompt_entropy``
    summed and counted where it is defined (not NaN), the pad ratio
    (``whitespace_ratio``'s per-row quantity) summed and counted where its
    baseline is positive, and the three chain-rule sums over the rows where
    ``prompt_entropy`` is defined. Version 4: the same sums restricted to the
    answer rows (row token class 4) and ``rows_answer``; with
    ``prompt_entropy_by_class`` (``[L, P, H, 3]``, NaN where ``prompt_entropy``
    is) also the class split, over all rows and over the answer rows. The
    per-row arrays are ``[L, P, H(, 4)]``.
    """
    mass, entropy, sink, pe = (
        np.asarray(a, np.float64) for a in (mass, entropy, sink, prompt_entropy)
    )
    classes = np.asarray(classes)
    p = entropy.shape[1]
    rows = slice(query_start, query_start + p)

    def per_row(values: np.ndarray) -> np.ndarray:
        return np.broadcast_to(values[None, :, None], entropy.shape)

    def total(values: np.ndarray, where: np.ndarray) -> np.ndarray:
        return np.where(
            where if values.ndim == 3 else where[..., None], values, 0.0
        ).sum(1)

    defined, answer = ~np.isnan(pe), per_row(classes[rows] == 4)
    every = np.ones(entropy.shape, bool)
    baseline = per_row(
        np.cumsum(classes == 1)[rows]
        / (np.arange(query_start, query_start + p) + 1.0)
    )
    m, r = mass[..., :3].sum(-1), mass[..., 3]
    chain = entropy + _plogp(m) + _plogp(r) + _plogp(sink)
    out = {
        "rows": p,
        "rows_answer": int(answer[0, :, 0].sum()) if entropy.size else 0,
        "sum_entropy": total(entropy, every),
        "sum_entropy_answer": total(entropy, answer),
        "sum_prompt_entropy": total(pe, defined),
        "sum_prompt_entropy_answer": total(pe, defined & answer),
        "n_prompt_entropy": defined.sum(1).astype(np.int64),
        "n_prompt_entropy_answer": (defined & answer).sum(1).astype(np.int64),
        "sum_mass": total(mass, every),
        "sum_mass_answer": total(mass, answer),
        "sum_sink": total(sink, every),
        "sum_pad_ratio": total(
            mass[..., 1] / np.where(baseline > 0, baseline, 1.0), baseline > 0
        ),
        "n_pad_ratio": (baseline > 0).sum(1).astype(np.int64),
        "sum_m_hp": total(m * pe, defined),
        "sum_chain_hi": total(chain, defined),
        "sum_chain_lo": total(
            chain - r * per_row(np.log(np.arange(1, p + 1, dtype=np.float64))),
            defined,
        ),
    }
    if prompt_entropy_by_class is not None:
        by_class = np.asarray(prompt_entropy_by_class, np.float64)
        out["sum_prompt_entropy_by_class"] = total(by_class, defined)
        out["sum_prompt_entropy_by_class_answer"] = total(
            by_class, defined & answer
        )
    return out


def synthetic_capture(
    seed: int,
    *,
    layers=((0, False), (5, False), (0, True), (9, True)),
    query_start: int = 14,
    classes: Sequence[int] = (0,) * 4 + (1,) * 6 + (0,) * 3 + (2,) + (3,) * 11,
    scale: float | tuple[float, ...] = 1.5,
    boost: float = 0.0,
) -> dict:
    """One sequence's attention statistics from real softmax rows of 4 heads.

    They are computed as the plugin computes them. ``layers`` holds ``(sliding
    window, has sink)`` per layer (window 0 = global). ``classes`` labels every
    token: 0 informative prompt token, 1 pad, 2 the last prompt token, 3 a
    response token, 4 an answer token; the prompt ends at ``query_start``.
    ``scale`` is the spread of the logits, one value or a cycle over heads, and
    ``boost`` favours response keys. Returns the float16 mass-mode rows, the
    summary of the UNROUNDED rows (what the plugin's summary mode stores) and
    ``summary_f16``, the summary of the float16 rows, which holds the same
    numbers as a mass capture exactly.
    """
    rng = np.random.default_rng(seed)
    classes = np.asarray(classes, np.uint8)
    qs, t, heads = query_start, len(classes), 4
    shape = (len(layers), t - qs, heads)
    mass, ent, sink = np.zeros((*shape, 4)), np.zeros(shape), np.zeros(shape)
    pe, by_class = np.full(shape, np.nan), np.full((*shape, 3), np.nan)
    key_classes = np.minimum(
        classes, 3
    )  # an answer token (4) is a response key like 3
    j = np.arange(t)
    for li, (window, has_sink) in enumerate(layers):
        for h in range(heads):
            sink_logit = rng.normal(1.0, 1.0) if has_sink else -np.inf
            for i in range(t - qs):
                pos, cell = qs + i, (li, i, h)
                allowed = (j <= pos) & (
                    (window == 0) | (j >= pos - (window - 1))
                )
                logits = rng.normal(0.0, np.resize(scale, heads)[h], t)
                logits[qs:] += boost
                full = np.append(np.where(allowed, logits, -np.inf), sink_logit)
                probs = np.exp(full - full.max())
                probs /= probs.sum()
                mass[cell] = np.bincount(
                    key_classes, weights=probs[:t], minlength=4
                )
                ent[cell], sink[cell] = -_plogp(probs).sum(), probs[t]
                keys = allowed & (j < qs)
                if keys.any():
                    prompt = np.exp(logits[keys] - logits[keys].max())
                    parts = -_plogp(prompt / prompt.sum())
                    pe[cell] = parts.sum()
                    by_class[cell] = np.bincount(
                        classes[keys], weights=parts, minlength=3
                    )[:3]
    f16 = {
        name: arr.astype(np.float16)
        for name, arr in (
            ("mass", mass),
            ("entropy", ent),
            ("sink", sink),
            ("prompt_entropy", pe),
        )
    }
    return {
        "classes": classes,
        "query_start": qs,
        "n_tokens": t,
        "sliding_window": np.asarray([w for w, _ in layers], np.int32),
        "has_sink": np.asarray([s for _, s in layers], bool),
        **f16,
        "summary": summarize_rows(mass, ent, sink, pe, classes, qs, by_class),
        "summary_f16": summarize_rows(
            *f16.values(), classes, qs, by_class.astype(np.float16)
        ),
    }


def capture_npz(
    cap: dict,
    rank: int,
    tp: int,
    kind: str,
    *,
    version: int = 4,
    summary: str = "summary",
) -> bytes:
    """One rank's upload of ``cap`` in the plugin's layout.

    ``kind`` is "mass" or "summary". ``summary`` picks the summary stored
    ("summary" or "summary_f16"). ``version`` is the summary capture version: 4
    (what the plugin writes) adds the class split and the answer sums, 3 is the
    layout of the stored earlier captures.
    """
    n_layers, _, heads = cap["entropy"].shape
    local = slice(rank * (heads // tp), (rank + 1) * (heads // tp))
    arrays = {
        "classes": cap["classes"],
        "query_start": np.asarray(cap["query_start"], np.int32),
        "layers": np.arange(n_layers, dtype=np.int32),
        "positions": np.asarray([cap["n_tokens"] - 1], np.int32),
        "has_sink": cap["has_sink"],
        "sliding_window": cap["sliding_window"],
        "kv_shared_from": np.full(n_layers, -1, np.int32),
    }
    if kind == "mass":
        return npz_bytes(
            arrays
            | {
                n: cap[n][:, :, local]
                for n in ("mass", "entropy", "sink", "prompt_entropy")
            }
        )
    for name, value in cap[summary].items():
        if version >= 4 or not name.endswith(("_answer", "_by_class")):
            arrays[name] = (
                np.asarray(value, np.int64)
                if name.startswith("rows")
                else value[:, local]
            )
    return npz_bytes(
        arrays | {"capture_version": np.asarray(version, np.int32)}
    )


def npz_bytes(arrays: dict) -> bytes:
    buf = io.BytesIO()
    np.savez(buf, **arrays)
    return buf.getvalue()


def edit_npz(blob: bytes, **changes: Any) -> bytes:
    """Rewrite one npz.

    Each change is a new array, a callable of the old one, or None (drop).
    """
    arrays = dict(np.load(io.BytesIO(blob)))
    for name, change in changes.items():
        if change is None:
            arrays.pop(name)
        else:
            arrays[name] = (
                change(arrays[name].copy()) if callable(change) else change
            )
    return npz_bytes(arrays)


def job_capture(
    job: attention.Job, seed: int = 0, *, layers=TWO_LAYERS, **kw: Any
) -> dict:
    """A synthetic capture of a planned job.

    The default layers fit ``CONFIG``.
    """
    return synthetic_capture(
        seed,
        query_start=int(job.query_start),
        classes=job.classes,
        layers=layers,
        **kw,
    )


def capture_job(
    cap: dict, *, mode: str = "summary", key: str = "p/q0.npz"
) -> attention.Job:
    """The job whose capture ``cap`` is."""
    qs, t = cap["query_start"], cap["n_tokens"]
    return attention.mass_job(
        "q0",
        tuple(range(qs)),
        tuple(range(t - qs)),
        cap["classes"].tolist(),
        key,
        mode=mode,
    )


def capture_meta(
    cap: dict,
    blob: bytes,
    rank: int,
    tp: int,
    *,
    job_id: str,
    mode: str,
    model: str = GEMMA,
    version: int | None = None,
    gate_max_rel: float = 0.001,
    gate_tol: float = 0.03,
) -> dict:
    """The meta json the plugin writes beside one rank's npz."""
    layers, p, heads = cap["entropy"].shape
    return {
        "job_id": job_id,
        "rank": rank,
        "tp": tp,
        "model": model,
        "n_tokens": cap["n_tokens"],
        "bytes": len(blob),
        "mode": mode,
        "capture_version": version or (4 if mode == "summary" else 2),
        "query_start": cap["query_start"],
        "layers": list(range(layers)),
        "num_heads_local": heads // tp,
        "rows_shape": [layers, p, heads // tp, 4],
        "gate_max_rel": gate_max_rel,
        "gate_tol": gate_tol,
    }


def store_capture(
    s3: FakeAws,
    job: attention.Job,
    cap: dict | None = None,
    *,
    ranks: Sequence[int] = (0, 1),
    version: int | None = None,
    corrupt: Callable[[int, bytes], bytes] | None = None,
    **meta: Any,
) -> None:
    """Store a job's per-rank objects as an earlier two-rank run would have.

    ``corrupt(rank, blob)`` edits an npz before its meta is written; ``meta``
    overrides meta fields.
    """
    cap = cap or job_capture(job)
    for rank in ranks:
        blob = capture_npz(
            cap, rank, 2, job.mode, version=3 if version == 3 else 4
        )
        if corrupt is not None:
            blob = corrupt(rank, blob)
        npz_key, meta_key = attention.rank_keys(job.key, rank)
        s3.objects[npz_key] = blob
        s3.objects[meta_key] = json.dumps(
            capture_meta(
                cap,
                blob,
                rank,
                2,
                job_id=job.job_id,
                mode=job.mode,
                version=version,
            )
            | meta
        ).encode()


def store_edited(
    s3: FakeAws,
    job: attention.Job,
    cap: dict | None = None,
    *,
    edited: Sequence[int] = (0, 1),
    version: int | None = None,
    **edits: Any,
) -> None:
    """Store a job after ``edit_npz(**edits)`` on the ``edited`` ranks."""
    store_capture(
        s3,
        job,
        cap,
        version=version,
        corrupt=lambda rank, blob: (
            edit_npz(blob, **edits) if rank in edited else blob
        ),
    )


def set_meta(
    s3: FakeAws, job: attention.Job, rank: int, /, **changes: Any
) -> None:
    """Change fields of one stored meta."""
    key = attention.rank_keys(job.key, rank)[1]
    s3.objects[key] = json.dumps(json.loads(s3.objects[key]) | changes).encode()


def load_stored(s3: FakeAws, tp: int = 2) -> dict:
    """Read the stored capture ``p/q0`` through the reader."""
    return attention_analysis.load_capture(
        lambda key: s3.get_object(Bucket="b", Key=key)["Body"].read(),
        "p/",
        "q0",
        tp,
    )


# --------------------------------------------------------- the capture instance


@dataclasses.dataclass(eq=False, repr=False)
class CaptureBox:
    """Fake EC2 provider that records the lifecycle calls.

    ``/attn`` uploads as the plugin does. Provision and serve take only the
    arguments of the real provider. ``provisions`` holds the (experiment tag,
    state file) of each provision, ``serve_kwargs`` each serve's context and the
    capture settings that were set (an unset one is ``None`` or ``False``), and
    ``shutdowns`` each shutdown's ``wait`` and the SIGINT handler then in force.

    Every upload goes through the minted URL and honours the condition that URL
    signed. In fill mode (what the serve was told, or ``fill`` for a box used
    without a serve) a rank whose npz existed keeps it and writes
    ``npz_put: "existing"`` with this run's own size; otherwise an object that
    exists fails the rank, and its meta is not uploaded after a refused npz. The
    box counts the tokens it was sent: ``classes`` of another length never arm
    the ranks. A rank gates at ``gate_max_rel`` against the tolerance the serve
    was given (0.03 unless set). Failures by job id: ``lost`` ranks neither
    upload nor report, ``gate_failures`` report rank 0 not ok, ``bad_shape``
    uploads miss a row, ``agent_errors`` never reach the ranks. ``full_status``
    is what ``attn_full_status`` answers, or raises; without it the call is an
    error. ``provision_exc`` and ``attn_exc`` break their calls and
    ``shutdown_script`` lists what each shutdown raises (None = nothing).
    """

    s3: FakeAws
    tp: int = 2
    _: dataclasses.KW_ONLY
    lost: dict[str, Sequence[int]] = dataclasses.field(default_factory=dict)
    gate_failures: Sequence[str] = ()
    bad_shape: Sequence[str] = ()
    agent_errors: dict[str, str] = dataclasses.field(default_factory=dict)
    full_status: Any = None
    meta_version: int | None = None
    gate_max_rel: float = 0.001
    fill: bool = False
    provision_exc: BaseException | None = None
    attn_exc: BaseException | None = None
    shutdown_script: Sequence[BaseException | None] = ()

    def __post_init__(self) -> None:
        self.shutdown_script = list(self.shutdown_script)
        self.calls: list[str] = []
        self.batches: list[dict] = []
        self.provisions: list[tuple[str, str]] = []
        self.serve_kwargs: list[dict] = []
        self.shutdowns: list[dict] = []
        self.full_status_calls = 0
        self._status: list[dict] = []

    @property
    def sent(self) -> dict[str, dict]:
        """Every job line sent to the box, by job id, in order.

        No job may be sent twice.
        """
        lines = [line for batch in self.batches for line in batch["jobs"]]
        by_id = {line["job_id"]: line for line in lines}
        assert len(by_id) == len(lines), "a job was sent twice"
        return by_id

    @staticmethod
    def _bind(name: str, *args: Any, **kwargs: Any) -> None:
        """``TypeError`` for a call the real provider function would refuse."""
        inspect.signature(getattr(provider, name)).bind(*args, **kwargs)

    def regions(self):
        return ("us-east-1",)

    def model_cache_uri(self):
        return "s3://mirror/hf"

    def provision_spot_instance(self, instance_types=None, **kw):
        self._bind("provision_spot_instance", instance_types, **kw)
        self.calls.append(f"provision:{",".join(instance_types)}")
        # A KeyError here is a run without its own tag or state file.
        self.provisions.append(
            (os.environ["EC2_EXPERIMENT_TAG"], os.environ["EC2_STATE_FILE"])
        )
        if self.provision_exc is not None:
            raise self.provision_exc
        return {"instance_type": "p5.48xlarge", "public_ip": "x"}

    def derive_tp(self, model, instance_type, spec):
        self._bind("derive_tp", model, instance_type, spec)
        return self.tp

    @contextlib.contextmanager
    def serve_model(self, model, *, capture=None, **kw):
        self._bind("serve_model", model, capture=capture, **kw)
        if capture is not None:
            provider.check_capture_settings(**capture)
        self.serve_kwargs.append(
            kw
            | {
                k: v
                for k, v in (capture or {}).items()
                if v not in (None, False)
            }
        )
        self.calls.append(f"serve:{model}:capture={capture is not None}")
        yield model

    def _put(self, url: str, body: bytes) -> int | str:
        """The status of the plugin's ``_put``.

        200, or for an object that exists 412 or its fill-mode answer.
        """
        key, query = url.split("signed/", 1)[1].split("?", 1)
        condition = {"IfNoneMatch": "*"} if "if-none-match" in query else {}
        try:
            self.s3.put_object(
                Bucket=self.s3.bucket, Key=key, Body=body, **condition
            )
        except ClientError as err:
            if err.response["Error"]["Code"] != "PreconditionFailed":
                raise
            fill = (
                self.serve_kwargs[-1].get("fill")
                if self.serve_kwargs
                else self.fill
            )
            return "412-exists" if fill else 412
        return 200

    def _capture(self, seed: int, line: dict, payload: dict) -> dict:
        jid, tp, mode = line["job_id"], payload["tp"], line["mode"]
        cap = synthetic_capture(
            seed,
            query_start=line["query_start"],
            classes=line["classes"],
            layers=TWO_LAYERS,
        )
        tol = (
            self.serve_kwargs[-1].get("gate_tol") if self.serve_kwargs else None
        ) or 0.03
        ranks = {}
        for rank in set(range(tp)) - set(self.lost.get(jid, ())):
            blob = capture_npz(cap, rank, tp, mode)
            if jid in self.bad_shape:
                blob = edit_npz(
                    blob,
                    **dict.fromkeys(
                        ("mass", "entropy", "sink"), lambda a: a[:, :-1]
                    ),
                )
            meta = capture_meta(
                cap,
                blob,
                rank,
                tp,
                job_id=jid,
                mode=mode,
                model=payload["served_model_name"],
                version=self.meta_version,
                gate_max_rel=self.gate_max_rel,
                gate_tol=tol,
            )
            statuses = [self._put(line["put_urls"][rank], blob)]
            if statuses[0] == "412-exists":
                meta.update(npz_put="existing", bytes=len(blob) + 7)
            if statuses[0] != 412:
                statuses.append(
                    self._put(
                        line["meta_put_urls"][rank], json.dumps(meta).encode()
                    )
                )
            gate = (
                0.4
                if rank == 0 and jid in self.gate_failures
                else self.gate_max_rel
            )
            error = (
                f"gate {gate} > {tol}"
                if gate > tol
                else f"upload failed: {statuses}" if 412 in statuses else None
            )
            ranks[str(rank)] = {
                "ok": error is None,
                "error": error,
                "gate_max_rel": gate,
            }
        return ranks

    def attn_start(self, state, payload):
        del state  # Unused: the real provider's signature has it.
        if self.attn_exc is not None:
            raise self.attn_exc
        self.batches.append(payload)
        results = {}
        for seed, line in enumerate(payload["jobs"]):
            jid, n_prompt = line["job_id"], len(line["prompt_token_ids"])
            # The real box cannot see a wrong split of prompt and completion:
            # refuse it here.
            assert (
                line["query_start"] == n_prompt
            ), f"{jid}: query_start is not the prompt length {n_prompt}"
            if jid in self.agent_errors:
                results[jid] = {"error": self.agent_errors[jid]}
            elif len(line["classes"]) != n_prompt + len(
                line["completion_token_ids"]
            ):
                results[jid] = {"error": f"{jid}: 0/{payload["tp"]} ranks done"}
            elif ranks := self._capture(seed, line, payload):
                results[jid] = ranks
        self._status = [
            {"running": True, "results": {}},
            {"running": False, "results": results, "error": None},
        ]
        return {"ok": True}

    def attn_status(self, state):
        del state  # Unused: the real provider's signature has it.
        return self._status.pop(0) if len(self._status) > 1 else self._status[0]

    def attn_full_status(self, state):
        del state  # Unused: the real provider's signature has it.
        self.full_status_calls += 1
        assert (
            self.full_status is not None
        ), "the full status was asked for without an engine error"
        if isinstance(self.full_status, BaseException):
            raise self.full_status
        return self.full_status

    def shutdown_instance(self, wait=True):
        self.calls.append("shutdown")
        self.shutdowns.append(
            {"wait": wait, "sigint": signal.getsignal(signal.SIGINT)}
        )
        step = self.shutdown_script.pop(0) if self.shutdown_script else None
        if step is not None:
            raise step


# ------------------------------------------------- tokenizer and chat templates

GEMMA_SPECIALS = (
    "<bos>",
    "<|turn>",
    "<turn|>",
    "<|think|>",
    "<|channel>",
    "<channel|>",
)
#: Renders the system message inside the system turn, after the thinking marker,
#: as the real Gemma-4 template does.
GEMMA_TEMPLATE = (
    "{{ bos_token }}<|turn>system\n"
    "{% if enable_thinking %}<|think|>\n{% endif %}"
    "{% for m in messages %}{% if m['role'] == 'system' %}"
    "{{ m['content'] | trim }}{% endif %}{% endfor %}"
    "<turn|>\n{% for m in messages %}{% if m['role'] == 'user' %}"
    "<|turn>user\n{{ m['content'] | trim }}"
    "<turn|>\n{% endif %}{% endfor %}"
    "{% if add_generation_prompt %}<|turn>model\n{% endif %}"
)
DS_SPECIALS = (
    "<｜begin▁of▁sentence｜>",
    "<｜User｜>",
    "<｜Assistant｜>",
    "<think>",
    "</think>",
    "<｜end▁of▁sentence｜>",
)
DS_TEMPLATE = (
    "{{ bos_token }}{% for m in messages %}"
    "<｜User｜>{{ m['content'] }}{% endfor %}"
    "{% if add_generation_prompt %}<｜Assistant｜>"
    "{% if thinking %}<think>{% endif %}{% endif %}"
)


class CharTokenizer:
    """Deterministic stub: one token per listed special string or other char."""

    def __init__(self, specials: tuple[str, ...] = GEMMA_SPECIALS) -> None:
        self.specials = tuple(sorted(specials, key=len, reverse=True))
        self.vocab: dict[str, int] = {}
        self._re = re.compile(
            "|".join(re.escape(s) for s in self.specials) + "|.", re.S
        )

    def encode_offsets(self, text: str) -> list[tuple[int, int]]:
        return [m.span() for m in self._re.finditer(text)]

    def encode_ids(self, text: str) -> list[int]:
        return [
            self.vocab.setdefault(piece, len(self.vocab))
            for piece in self._re.findall(text)
        ]

    def encode(self, text: str) -> SimpleNamespace:
        return SimpleNamespace(
            ids=self.encode_ids(text), offsets=self.encode_offsets(text)
        )

    def decode_tokens(self, ids: Sequence[int]) -> list[str]:
        pieces = list(self.vocab)
        return [pieces[int(i)] for i in ids]

    def token_to_id(self, token: str) -> int | None:
        return self.encode_ids(token)[0] if token in self.specials else None


# -------------------------------------- notebooks/ablations/attention_replay.py

S3_PREFIX = "bedrock-trio/attention"
S3_URI = f"s3://bucket/{S3_PREFIX}"
CONFIG = {"num_hidden_layers": 2, "num_attention_heads": 4}
STAMP_A, STAMP_B = "2026-11-13T01:00:00.000001Z", "2026-11-13T02:00:00.000001Z"
PAD = " \t" * 40  # an 80-character whitespace run, like the noise arm's pad


@functools.cache
def attention_replay() -> ModuleType:
    """The replay driver, loaded once.

    Every test file and helper shares this copy.
    """
    module = load_by_path(
        "notebooks/ablations/attention_replay.py", "attention_replay_under_test"
    )
    assert (
        module.bt is sys.modules["bedrock_trio"]
    ), "the driver must share a loaded bedrock_trio"
    return module


def chat_template(model: str = GEMMA) -> Any:
    text, bos = (
        (DS_TEMPLATE, DS_SPECIALS[0])
        if model == DSV31
        else (GEMMA_TEMPLATE, "<bos>")
    )
    return attention_replay().ChatTemplate(text, bos_token=bos)


def cached_checkpoint(model: str, monkeypatch: Any) -> tuple[Any, Any]:
    """The real tokenizer and chat template from the local Hugging Face cache.

    Skips the test when the tokenizer is not cached; the template is then None
    when only it is missing.
    """
    # Looked up before the setenv: the package loads its parts on first use, and
    # its constants module reads HF_HUB_OFFLINE then.
    try_to_load_from_cache = huggingface_hub.try_to_load_from_cache

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    spec = EC2_DEPLOY_SPECS[model]
    revision = pinned_revision(spec)
    if not isinstance(
        try_to_load_from_cache(
            spec["hf_model_id"], "tokenizer.json", revision=revision
        ),
        str,
    ):
        pytest.skip(f"{model} tokenizer.json not in the local HF cache")
    tokenizer = HFTokenizer.from_repo(spec["hf_model_id"], revision)
    try:
        return tokenizer, attention_replay().load_chat_template(
            model, local_files_only=True
        )
    except attention_replay().TemplateUnavailable:
        return tokenizer, None


def stubs() -> dict:
    """The keyword arguments that keep the driver off the hub.

    They are the tokenizer, template and config.
    """
    toks = {
        m: CharTokenizer(DS_SPECIALS if m == DSV31 else GEMMA_SPECIALS)
        for m in (GEMMA, NEMO, DSV31)
    }
    return {
        "tokenizer_for": toks.__getitem__,
        "template_for": chat_template,
        "config_for": lambda _model: CONFIG,
    }


def build_jobs(
    root: Path,
    prefix: str = S3_PREFIX,
    *,
    model: str = GEMMA,
    tok: Any = None,
    **kw: Any,
):
    """``(planned jobs, errors)`` under the stub tokenizer and template."""
    ar = attention_replay()
    kw = {
        "tokenizer_for": lambda m: tok or stubs()["tokenizer_for"](m),
        "template_for": chat_template,
        **kw,
    }
    selection = ar.ReplaySelection(results_root=root, **kw)
    built = ar._select(model, selection)
    ar._rebuild(model, selection, prefix, built)
    return built.planned, built.errors


def replay(
    root: Path,
    box: CaptureBox,
    s3: FakeAws | None,
    *,
    model: str = GEMMA,
    **kw: Any,
) -> Any:
    """``replay_model`` against the fakes, approved unless told otherwise."""
    if s3 is not None:
        s3.bucket = "bucket"  # the one S3_URI names
    kw = {"approved": True, "s3_client_factory": lambda: s3, **stubs(), **kw}
    return attention_replay().replay_model(
        model,
        root,
        S3_URI,
        ec2=box,
        poll_s=0,
        batch_timeout_s=10,
        url_ttl_s=99,
        **kw,
    )


def audit_existing(root: Path, s3: FakeAws, **kw: Any) -> Any:
    """``audit_existing`` of Gemma against the fakes."""
    s3.bucket = "bucket"
    return attention_replay().audit_existing(
        GEMMA, root, S3_URI, s3_client_factory=lambda: s3, **stubs(), **kw
    )


def audit(
    s3: FakeAws,
    jobs: Sequence[attention.Job],
    *,
    layers: int = 2,
    arrays: str = "all",
    factory: Callable[[], FakeAws] | None = None,
    **kw: Any,
) -> dict:
    """``audit_captures`` of two-rank Gemma captures.

    The captures have ``layers`` layers of 4 heads.
    """
    return attention_replay().audit_captures(
        factory or (lambda: s3),
        "b",
        jobs,
        2,
        model=GEMMA,
        arrays=arrays,
        config=CONFIG | {"num_hidden_layers": layers},
        **kw,
    )


def write_run(
    root: Path,
    arm: str,
    marks: Sequence[Any],
    *,
    model: str = GEMMA,
    stamp: str = STAMP_A,
    seed: int = 0,
    reasoning: str | None = "r",
) -> Path:
    """Write one stored induction run.

    A mark is a query or ``(query, reasoning, response)``.
    """
    rows = [(m, reasoning, "1") if isinstance(m, str) else m for m in marks]
    path = root / "induction" / model / f"seed={seed}" / f"{arm}--{stamp}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    graded = compliant_marks(model, ((q, 1, a, 1, r) for q, r, a in rows))
    path.write_text(marks_to_yaml(graded))
    return path


def read_mirrored(
    root: Path,
    jobs: Sequence[tuple[dict, str, int]],
    *,
    summary: str = "summary",
) -> dict:
    """Write captures to a local mirror and read them back.

    The captures ``(capture, kind, summary version)`` are written as marks 0, 1,
    ... of one verified run of the mirror. Returns what ``read_captures`` makes
    of that ``intens`` arm.
    """
    run_dir = root / "induction" / GEMMA / "seed=0" / f"intens--{STAMP_A}"
    run_dir.mkdir(parents=True)
    for idx, (cap, kind, version) in enumerate(jobs):
        for rank in range(2):
            blob = capture_npz(
                cap, rank, 2, kind, version=version, summary=summary
            )
            (run_dir / f"q{idx}.r{rank}.npz").write_bytes(blob)
    entries = [
        {"job_id": f"j{idx}", "mark_index": idx, "status": "verified"}
        for idx in range(len(jobs))
    ]
    (run_dir / "manifest--x.json").write_text(json.dumps({"jobs": entries}))
    config = CONFIG | {"num_hidden_layers": len(jobs[0][0]["sliding_window"])}
    return attention_replay().read_captures(
        GEMMA, root, arms=("intens",), config=config
    )["intens"]


def write_results(root: Path, model: str = GEMMA) -> None:
    """Three marks in two arms, plus a later ``intens`` run.

    The later run must be ignored: the earliest wins.
    """
    write_run(root, "intens", ["ab", "abcd"], model=model)
    write_run(root, "intens", ["zzzzzzzz"], model=model, stamp=STAMP_B)
    write_run(
        root, "noise_intens", ["ab" + PAD + "c"], model=model, reasoning=None
    )


# ------------------------------------------------------- deduction (Horn) cells

HORN_SYSTEM = "You are a careful prover. Answer in the format."
HORN_PROMPTS = {
    "lem": "Facts: a(x).\nRules: b(x) from a(x).\nGoal: b(x).\n",
    "pad": (
        "Facts: a(x).\nRules: b(x) from a(x).\nLorem ipsum dolor sit "
        "amet.\nGoal: b(x).\n"
    ),
}


def write_rung(root: Path) -> Path:
    """Rung ``m20`` with seeds 100 and 101, arms ``lem`` and ``pad``."""
    for seed in (100, 101):
        for arm, text in HORN_PROMPTS.items():
            cell = root / "m20" / f"s{seed:04d}" / arm
            cell.mkdir(parents=True)
            (cell / "prompt.md").write_text(
                text + f"Seed {seed}.\n", encoding="utf-8"
            )
            (cell / "system.md").write_text(HORN_SYSTEM, encoding="utf-8")
    return root


def horn_row(
    seed: int, arm: str, rep: int = 0, *, prompt: str | None = None, **over: Any
) -> dict:
    """One successful cell.

    ``prompt`` defaults to the text ``write_rung`` writes.
    """
    prompt = prompt or HORN_PROMPTS[arm] + f"Seed {seed}.\n"
    return {
        "model": "google.gemma-4-31b",
        "spec_key": GEMMA,
        "rung": "m20",
        "arm": arm,
        "seed": seed,
        "rep": rep,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
        "provider_system_prompt": False,
        "ts": "2026-11-16T07:00:00Z",
        "verdict": "success",
        "finish_reason": "stop",
        "content": "derive b(x) from a(x)",
        "reasoning": "I see a(x).",
        "completion_tokens": 11,
        "prompt_tokens": 50,
        "provider": "bedrock-mantle:us-east-1",
        **over,
    }


def write_rows(path: Path, rows: Sequence[dict], *, torn: str = "") -> Path:
    """Write a rows file.

    ``torn`` is a last line without its newline (a writer cut off mid-row).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + torn, encoding="utf-8"
    )
    return path


def horn_plan(horn: dict, **kw: Any) -> Any:
    """Plan the deduction cells.

    ``horn`` holds the ``study``, ``horn_rows`` and ``rungs_dir`` arguments.
    """
    return attention_replay().plan_replay(
        models=[GEMMA], s3_uri=S3_URI, **horn, **stubs(), **kw
    )[GEMMA]


def horn_replay(
    tmp_path: Path,
    horn: dict,
    box: CaptureBox,
    s3: FakeAws | None,
    monkeypatch: Any,
    **kw: Any,
) -> Any:
    """``replay`` of the deduction cells.

    The state files are under ``tmp_path``.
    """
    monkeypatch.setattr(attention_replay(), "STATE_DIR", tmp_path / "state")
    # The resume check expects every rank of the plan's tp (derived from the
    # real specs before any box exists); align it with the fake box's tp so a
    # complete job is complete.
    monkeypatch.setattr(specs, "derive_tp", lambda *a, **k: box.tp)
    return replay(Path("unused"), box, s3, **horn, **kw)
