# Attention capture inside vLLM's prefill -- the interface contract

This file is the one description of the capture protocol. The code is, with paths below
`smolbench/` except the last:

| Part | Where |
|---|---|
| Plugin inside vLLM | `hosting/payloads/attention_capture_plugin.py.txt` (its docstrings only point here) |
| Agent on the box | `hosting/payloads/agent.py.txt` (`/attn`, `/serve`, `/status`) |
| Capture serve | `hosting/lifecycle.py` (`CaptureSettings`, `serve_model`) |
| Jobs, batches, URLs | `experiments/attention.py`, `serving/capture.py` |
| Reader | `experiments/attention_analysis.py` |
| Caller, key layout, audit | `notebooks/ablations/attention_replay.py` |

## Principle

One prefill (`max_tokens=1`) of a stored token sequence, prompt + completion, runs
through the checkpoint in the serving stack that also generates (same kernels, same
precision). A vLLM general plugin wraps the attention layers' `forward` and computes
the softmax rows of the completion tokens from the post-RoPE queries and keys that
each layer receives. Causal attention at a position depends only on the prefix, so
the rows of the prefill are the rows a token-by-token run of that sequence has. No
`T x T` matrix is stored: the plugin reduces each row on the GPU. The present caller
replays re-encoded text of a hosted model, so its rows are not exactly those of the
original generation; its `APPROXIMATIONS` list the differences.

## The capture serve

`provider.serve_model(model, capture={...})` serves the generation spec with these
changes (`CaptureSettings.apply`):

* `--max-num-batched-tokens <max_model_len>`: one un-chunked prefill puts the whole
  sequence into a single `forward`.
* `--gpu-memory-utilization` is replaced when the caller sets it.
* The plugin package goes to the box in `files`, and `env` holds:

| Variable | Value |
|---|---|
| `PYTHONPATH` | `/root/.cache/huggingface/attn_plugin` |
| `VLLM_PLUGINS` | `smolbench_attn` |
| `SMOLBENCH_ATTN_DIR` | `/root/.cache/huggingface/attn`, also the plugin's default |
| `SMOLBENCH_ATTN_MODEL` | the served model name; it becomes `model` in the meta |
| `VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS` | vLLM's bound on one model step: 3600 by default, never below 300. vLLM's own 300 s killed the engine during a capture of about 87K tokens |
| `SMOLBENCH_ATTN_GATE_TOL` | only when the caller sets a tolerance; the plugin's default is `3e-2` |
| `SMOLBENCH_ATTN_FILL` | `1` in fill mode, otherwise absent |

Every spec already carries `--enforce-eager` and `--max-num-seqs 1`, and no spec may
carry `--kv-sharing-fast-prefill`. Eager mode is needed because a Python wrapper with
tensor math and file IO cannot live inside vLLM's fullgraph compile; without
CUDA-graph padding, and with one sequence at a time, `query.shape[0] == n_tokens`
identifies the job's forward. Fast prefill would make KV-shared layers (Gemma-4) skip
query positions that the capture needs.

### Plugin package

`/serve` takes `env` (`{NAME: value}`, each `docker run -e NAME=value`) and `files`
(`{relpath: text}`, written under `/opt/hf-cache/` before `docker run`; the container
sees that folder as `/root/.cache/huggingface/`). Both must map text to text, and a
relpath may not start with `/` or contain `..`. The files are:

```
attn_plugin/smolbench_attn/__init__.py                    (ATTENTION_CAPTURE_PLUGIN_PY)
attn_plugin/smolbench_attn-0.1.dist-info/METADATA
attn_plugin/smolbench_attn-0.1.dist-info/entry_points.txt
    [vllm.general_plugins]
    smolbench_attn = smolbench_attn:register
```

`importlib.metadata` finds the dist-info on `PYTHONPATH`; vLLM loads general plugins
in every process, tensor-parallel workers included. The plugin is not part of the
user-data that launches the box.

`register()` wraps `Attention.forward` and `MLAAttention.forward` once per process. A
vLLM from which `MLAAttention` cannot be imported gets the `Attention` wrapper alone.
Its last log line, `registered (...)`, states the attention directory, the gate
tolerance, the wrapped classes, the step bound (or `unset`) and the fill mode.

## Agent endpoint `/attn`

The agent listens on port 9000 (HTTP). Every request to it, `/serve` and `/status`
included, needs the header `Authorization: Bearer <control token>`, with the token that
the box got at launch (`control_token` in the client's state). Any other request gets 401.

`POST /attn {"served_model_name": str, "tp": int, "jobs": [job, ...]}`; a job is

```json
{"job_id": "q3", "prompt_token_ids": [1, 2], "completion_token_ids": [3, 4],
 "positions": [2, 3], "mode": "summary", "query_start": 2, "classes": [0, 0, 3, 3],
 "put_urls": ["<presigned PUT of rank 0's .npz>", "..."],
 "meta_put_urls": ["<presigned PUT of rank 0's .json>", "..."]}
```

The reply is 202 (a background thread runs the jobs in the order sent), 400 for a
malformed body, or 409 while a batch runs. Only these faults give 400: the body is not a
JSON object, `served_model_name`, `tp` or `jobs` is missing, `int(tp)` fails, `jobs` is
not a list, or a job has no `job_id`. Every other fault of a job is found after the 202,
when its turn comes, and is reported in `results`. `/status["attn"]` is

```json
{"running": true, "total": 16, "done": 3, "current": "q3", "error": null,
 "results": {"q0": {"0": "<done file of rank 0>", "1": "..."}, "q1": {"error": "..."}}}
```

A job's result holds the done file of each rank, or one `error` if the agent refused
the job, its request failed, or a rank did not report. One failed job does not stop
the batch. The client polls `/status`, which also feeds the idle watchdog. It sends
the longest sequences of a run first, so an out-of-memory prefill fails early.

For each job the agent:

1. removes old done files of that job id;
2. refuses the job before any request if one of the fields shown above is missing (a
   missing `classes` gives the `error` `"'classes'"`), or unless `mode` is `"mass"` or
   `"summary"`, `classes` has one value in `0..4` per token, `query_start` and every gate
   position are in `0 .. n_tokens - 1`, and there is at least one gate position. The
   plugin cannot report a job file that it cannot read, and captures some bad jobs
   wrongly;
3. writes `<attn dir>/current.json` atomically (temporary file, then rename);
4. posts `/v1/completions` to the local vLLM with `prompt` = the ids,
   `max_tokens: 1`, `temperature: 0` and `seed: 0` (timeout 1,200 s);
5. waits up to 1,800 s for `<attn dir>/done/<job_id>.r<rank>.json` of all `tp` ranks.

`current.json` is removed after the batch. Every `/serve` removes it too, with all
done files, so a job of the last serve cannot fire in the next one.

## Job file

`current.json` holds `job_id`, `positions`, `mode`, `query_start`, `classes`,
`put_urls` and `meta_put_urls` as sent, `n_tokens` (the length of prompt +
completion), and `seq`, a counter that starts at the agent's start time and rises by 1
for each job. The agent copies this fixed set of keys, so a new job field needs an
agent change.

The plugin looks at the file at every wrapped `forward`. It reads it again when its
modification time (`st_mtime_ns`) changes, and skips a `seq` that is not above the last
one it finished. Without the file no job is armed. On reading, `positions`, `n_tokens`,
`seq`, `query_start` and `classes` are converted with `int()`, and `mode` must be one of
the two modes; no other field and no range is checked. If the JSON is invalid, or one of
these fields is missing or wrong, the plugin logs it, arms no job, writes no done file,
and does not read the file again until it changes. The agent would then report only that
its wait ended, so it refuses such a job before it writes the file.

* `query_start`: index of the first completion token. The rows of the queries
  `query_start .. n_tokens - 1` are reduced; `P` is their number.
* `positions`: the gate positions, indices into prompt + completion. The client
  (`mass_gate_positions`) sends up to three completion positions, always with the last
  token.
* `classes`: one label per token of prompt + completion. The client
  (`token_classes`, `mass_job`) derives them and refuses a job in which a prompt token
  is not 0..2, or the completion is not a run of 3s followed by a run of 4s. Either
  run may be absent, but not both: a completion has at least one token.

| Class | Token |
|---|---|
| 0 | prompt token with a character that is not whitespace, unless the caller labels it 1 |
| 1 | prompt padding: by rule a whitespace-only token inside the prompt's longest whitespace run, if that has 32 or more characters; or the lines that the caller labels as added |
| 2 | other prompt token without such a character: structural whitespace, or a token that decodes to nothing (chat-template specials) |
| 3 | completion token |
| 4 | answer token: a completion token after the reasoning block and its closing delimiter |

Class 4 labels rows, not keys: every statistic counts it as key class 3, so the class
axis keeps 4 columns. It changes only the stored `classes` and, in summary mode, the
`_answer` arrays.

## Rows

A rank computes, for each layer it runs and for its own heads, with
`x_j = scale * (q_p . k_j)`:

* the row over the tokens `j <= p`: `softmax(x)`, in float32;
* `scale` is `layer.impl.scale`, or `head_size ** -0.5` where the impl has none;
* soft cap, if `impl.logits_soft_cap > 0`: `x_j` becomes `cap * tanh(x_j / cap)`;
* sliding window `w`, if set and positive: only keys `j >= p - (w - 1)` (vLLM's
  convention);
* grouped queries: head `h` uses key head `h // (num_heads // num_kv_heads)`;
* sinks (gpt-oss), if `layer.has_sink` is true and `layer.impl.sinks` is not None: the
  head's sink logit joins the softmax as one more column. Its mass is kept apart, so the
  row over the tokens is the one the kernel used;
* KV sharing (Gemma-4), if the layer gets no key or no value (either is None): the keys
  and values of `kv_sharing_target_layer_name`, kept from earlier in the same forward. A
  layer that names no target, or one that was not seen, fails the job.

`MLAAttention` layers differ only in how the keys and values are made (last section).
Mamba blocks never call in and are absent. Layer indices come from `.layers.<i>.` in
the layer name (-1 without one). A second forward of a captured layer for the same job
is ignored. The expected layers are those of the wrapped classes in vLLM's forward
context (`get_forward_context().no_compile_layers`), listed when the job's first layer
runs. The job is complete when all of them have been captured; a layer there that never
runs (for example a multi-token-prediction drafter) keeps it from completing, and the
job fails only when the agent's wait ends.

### Self-consistency gate

At each layer, `rows @ V` at the gate positions is compared with the kernel's own
output of the same forward. `max_abs` is the largest absolute difference and `max_rel`
is `max_abs / (largest absolute output value there + 1e-6)`. If `max_rel` is not
`<= SMOLBENCH_ATTN_GATE_TOL` (a NaN is not), the job fails at that layer and uploads
nothing. The gate shows that the wrapper read the right tensors with the right mask,
sinks and scale; without it a wrong capture would look like a right one. The tolerance
can be set per serve because one family can drift by a small systematic amount; the
audit refuses a rank whose meta declares more than 0.05 (`MAX_GATE_TOL`).

### Statistics of one row

Both modes use one reduction (`_row_chunks`), so they cannot drift apart. It takes the
queries in chunks of at most 2^28 float32 logits (1 GiB; at least one row), over all
local heads and keys:

* `mass`, 4 values: the row's attention on the keys of each class. The sink is not
  included, so the four masses and the sink mass add up to 1.
* `entropy`: `-sum p ln p` in nats over the tokens, and the sink column if there is one.
* `sink`: the sink mass.
* `prompt_entropy`: the entropy in nats of the row's attention restricted to the
  prompt keys `[0, query_start)` and renormalized to 1. It is computed as a
  log-softmax over those keys' logits, never by dividing low-precision probabilities.
  The sink is not a prompt key. A masked key adds exactly 0.

`prompt_entropy` is NaN where the row has no attendable prompt key. Row
`i = p - query_start` sees a prompt key iff `i < w - 1` on a layer with window `w`, so
these are the rows `i >= w - 1` there, and every row when `query_start == 0`. The mass
of classes 0, 1 and 2 is exactly 0 on such a row. A masking rule other than causal or
sliding-window must put its geometry into the npz: the audit derives the NaN rows from
`sliding_window` and `query_start` alone.

## Mode `mass`

The npz of one rank holds the statistics of every row, rounded to float16 (`L`
captured layers, `H` local heads, `T = n_tokens`):

| Array | Type and shape |
|---|---|
| `mass` | float16 `[L, P, H, 4]` |
| `entropy`, `prompt_entropy` | float16 `[L, P, H]` |
| `sink` | float16 `[L, P, H]`; all 0 for a layer without a sink |

Both modes also store:

| Array | Type and shape |
|---|---|
| `classes` | uint8 `[T]` |
| `query_start` | int32 scalar |
| `positions` | int32, the gate positions |
| `layers` | int32 `[L]`, ascending model layer indices |
| `has_sink` | bool `[L]` |
| `sliding_window` | int32 `[L]`, 0 = no window |
| `kv_shared_from` | int32 `[L]`, layer whose keys and values were used, -1 = its own |

`classes` makes the uniform baseline `n_c(p) / (p + 1)` (class count over the causal
prefix) computable offline.

## Mode `summary`

Mass arrays grow with `P`, and deduction responses run to 10k-120k tokens. Summary
mode stores the sums of the same rows instead, per layer and head, taken before the
float16 rounding. The job fields are the same.

| Array | Type and shape |
|---|---|
| `sum_entropy`, `sum_prompt_entropy`, `sum_sink`, `sum_pad_ratio`, `sum_m_hp`, `sum_chain_hi`, `sum_chain_lo` | float64 `[L, H]` |
| `sum_mass` | float64 `[L, H, 4]` |
| `sum_prompt_entropy_by_class` | float64 `[L, H, 3]` |
| `n_prompt_entropy`, `n_pad_ratio` | int64 `[L, H]` |
| `sum_entropy_answer`, `sum_prompt_entropy_answer` | float64 `[L, H]` |
| `sum_mass_answer` | float64 `[L, H, 4]` |
| `sum_prompt_entropy_by_class_answer` | float64 `[L, H, 3]` |
| `n_prompt_entropy_answer` | int64 `[L, H]` |
| `rows`, `rows_answer` | int64 scalars |
| `capture_version` | int32 scalar |

Definitions, for row `i` at position `p = query_start + i`: `m` is its mass of classes
0+1+2, `r` its class-3 mass, `s` its sink mass (0 without a sink), `H` its entropy,
`Hp` its prompt entropy, `0 ln 0 = 0`, and `G = -(m ln m + r ln r + s ln s)`.

* `rows` is `P`. `sum_entropy`, `sum_mass` and `sum_sink` sum over all rows.
* `sum_prompt_entropy` and `n_prompt_entropy`: sum and number over the rows where `Hp`
  is defined. The other rows add exactly 0 to both. The number is `P` on a layer
  without a window, `min(P, w - 1)` with window `w`, and 0 when `query_start == 0`.
* `sum_prompt_entropy_by_class`: over the same rows, the sum of
  `Hp_c = -sum p_j ln p_j` over the prompt keys `j` of class `c = 0, 1, 2`, with `p_j`
  the renormalized prompt attention. Every value is `>= 0`, and the three add up to
  `sum_prompt_entropy` up to the order of float32 sums. The audit allows
  `1e-3 * |sum_prompt_entropy| + 1e-6 * n_prompt_entropy`, which also covers TF32
  matmuls (`VLLM_FLOAT32_MATMUL_PRECISION` other than its default `highest`). On the
  CPU, 1,000 rows of 11,000 prompt keys agreed to 5.4e-9 relative. A prompt key of
  class 3 or 4 would be left out of the split.
* `sum_pad_ratio` and `n_pad_ratio`: the class-1 mass divided by the uniform baseline
  (the share of class 1 in `classes[:p + 1]`), summed and counted over the rows where
  the baseline is above 0. The number is the same for every head.
* Over the rows where `Hp` is defined: `sum_m_hp` sums `m * Hp`, `sum_chain_hi` sums
  `H - G`, and `sum_chain_lo` sums `H - G - r ln(i + 1)`. The grouping rule
  `sum_chain_lo <= sum_m_hp <= sum_chain_hi` can so be audited without the rows.
* The `_answer` arrays are the same sums over the answer rows, that is the rows whose
  own token (at `p`) is class 4, and `rows_answer` is the number of those rows. All
  are 0 for a job without class 4. Each is the sum of a subset of its counterpart's
  non-negative terms in the same order, so it does not exceed it.

The sums are float64 over the float32 row values, never through float16. The numbers
are exact integers, because the audit compares them with the window geometry.

Memory: the class split reuses the `p ln p` tensor `[rows in chunk, H, query_start]`
that the prompt entropy is summed from, reduced with a `[query_start, 3]` one-hot, so
it adds no tensor of the chunk's size. The prompt-sized tensors are freed before the
softmax over all keys. The answer sums select rows of the reduced `[rows in chunk, H]`
values. Mass mode does not compute the split.

## Meta json

| Field | Value |
|---|---|
| `job_id`, `seq`, `n_tokens`, `positions`, `mode`, `query_start` | from the job file |
| `rank`, `tp` | this rank; the number of `put_urls`, one per rank (1 if there is none, but then the job fails and stores no meta) |
| `capture_version` | see the table below |
| `layers` | the npz array as a list |
| `num_heads_local`, `num_kv_heads_local`, `head_size` | of the last captured layer |
| `attention` | `"mha"`, `"mla"` or `"mixed"` |
| `qk_head_dim`, `v_head_dim`, `kv_lora_rank`, `head_order` | only with an MLA layer |
| `dtype` | `"float16"` (mass) or `"float64"` (summary) |
| `rows_shape` | `[L, P, H, 4]`: the shape of `mass`, in summary mode that of the rows that were summed |
| `n_classes` | 4 |
| `gate` | `{layer name: {"max_abs", "max_rel"}}` |
| `gate_tol`, `gate_max_rel` | the tolerance; the largest `max_rel` |
| `model`, `vllm_commit` | `SMOLBENCH_ATTN_MODEL` and `VLLM_BUILD_COMMIT`, null if unset |
| `wall_s` | seconds from the job's first captured layer |
| `bytes` | size of the npz this run built |
| `npz_put` | only `"existing"`, see fill mode |

| `capture_version` | Kind |
|---|---|
| 1 (field absent) | mass without `prompt_entropy` |
| 2 | mass; what the plugin writes |
| 3 | summary without `sum_prompt_entropy_by_class`, `rows_answer` and the `_answer` arrays |
| 4 | summary; what the plugin writes |

Versions 1 and 3 exist only in stored captures.

## Upload and done file

Rank `r` puts to `put_urls[r]` and `meta_put_urls[r]`. The client that signs the URLs
chooses the keys, `<stem>.r<rank>.npz` and `<stem>.r<rank>.json`. Consumers
concatenate the ranks in rank order along the head axis: local head `j` of rank `r` is
global head `r * num_heads_local + j`.

The npz goes first, and the meta only when the npz is stored. Objects are never
replaced, so a meta that landed without its npz would keep stating the `bytes` of an
object that is not there, and an npz added later could differ from it. An npz without
its meta fails the audit and is reported, and fill mode can add the meta.

Every PUT carries two headers:

| Header | npz | meta |
|---|---|---|
| `Content-Type` | `application/octet-stream` | `application/json` |
| `If-None-Match` | `*` | `*` |

With the second one S3 answers 412 instead of replacing an object. The client presigns
each URL with Signature Version 4 and with both headers in the signature
(`presign_put` in `storage/s3.py`, `signing_client` for the S3 client), so an upload with
another value of either is refused. Version 2 would silently leave `If-None-Match` out;
`presign_put` raises for a URL that does not sign it.

A PUT is tried up to three times, each with a 900 s timeout. An exception and every
status other than 2xx and 412 are tried again, a 403 too. After failed try `n` = 1, 2, 3
the plugin sleeps `2n` seconds, also after the last:

| Answer | Recorded status | Stored |
|---|---|---|
| 2xx | the status | yes |
| 412 on the first try | `412` at once; in fill mode `"412-exists"` | no; in fill mode yes |
| 412 later, after a try that raised or got a status >= 500 | `"412-landed-earlier"` | yes |
| 412 later, after clear refusals only (such as 403) | `412` | no |
| anything else on the last try | the status, `-1` if it raised | no |

`<attn dir>/done/<job_id>.r<rank>.json` is written last, atomically:
`{"ok", "error", "gate_max_rel", "bytes", "uploaded", "http_status", "seq", "rank"}`.

* `ok` and `uploaded` are true only when both objects are stored.
* `http_status` is `[npz]` or `[npz, meta]`, and null when nothing was put.
* `gate_max_rel` is the largest figure once every layer passed its gate, also when an
  upload then failed or a URL was missing. It is the failing layer's figure when the gate
  failed, and null for an earlier failure (a guard, a missing KV target, an unexpected
  error), even after layers that passed. `bytes` is 0 unless an npz was built.
* A rank without a URL in the job file fails after the gate: `ok` is false, `error` names
  the rank, and `bytes` and `gate_max_rel` are set.

The plugin never raises into vLLM. An unexpected error is logged, and it fails the job
through the done file once the job's first layer has been matched; before that it is
only logged, and the agent's wait ends the job.

The box reads nothing back, and a job that every rank reports as `ok` is not yet
verified: after the box is shut down, the caller audits the objects
(`audit_captures`) and records the outcome in a manifest beside them.

### Fill mode

The replay is a deterministic teacher-forced prefill, so a job that is stored only
partly (a rank is missing, or an npz has no meta) is captured again under the same
keys, and only the missing objects are added. The client sends such a job only if a
stored meta has the run's mode, `capture_version` and `tp` (`fill_refusal`). The
capture serve sets `SMOLBENCH_ATTN_FILL=1`. It is a serve variable and not a job field because the agent
copies a fixed set of job keys.

* The variable is read at the PUT. Only the exact string `1` enables fill mode.
* It changes one rule: a 412 on the first try counts as stored, as in the table.
  Nothing is ever replaced.
* If the npz answered `"412-exists"`, the meta carries `npz_put: "existing"`. `bytes`
  is then the size of the new blob, which can differ from the stored npz. A consumer
  skips only that size comparison; every other check applies.

## Multi-head latent attention (DeepSeek-V3.1)

`MLAAttention.forward(q, kv_c_normed, k_pe, ...)` of
`vllm.model_executor.layers.attention.mla_attention` is wrapped too, with the same job
protocol, reductions, gate and upload. The first three arguments are read by position
or keyword. A rank sees, per layer (`P`, `R`, `V` = nope, rope and value dims of a
head, `K` = latent rank):

* `q [T, H, P+R]`, post-RoPE;
* `kv_c_normed [T, K]`;
* `k_pe [T, 1, R]`, post-RoPE, shared by all heads;
* the output `[T, H*V]`, before `o_proj`.

DeepSeek-V3.1 has `P=128`, `R=64`, `V=128`, `K=512`, 128 heads (`H=16` at `tp=8`) and
61 layers.

**Keys and values.** `kv_b_proj(kv_c_normed)[0].view(T, H, P+V)` splits into
`k_nope | v`, and the key is `[k_nope | k_pe]` with `k_pe` broadcast over the heads.
That is vLLM's prefill path (`forward_mha`, `mla_attention.py:2851-2855` at vLLM
commit `8efa13b7`), so the keys come from the same GEMM as the kernel's. The absorbed
`W_UK_T`/`W_UV` of the decode path are not used.

**Shapes and scale.** Every head has its own rebuilt key, so `num_kv_heads_local ==
num_heads_local` and `head_size` is `P+R` (192). The layer's own `num_kv_heads` (1) and
`head_size` (576) describe the latent cache; the shared code gets a view (`_MLAView`)
instead of the layer. There is no window, sink or soft cap. `scale` is read from
`layer.impl.scale` and never recomputed. For DeepSeek-V3.1 it should be
`192**-0.5 * mscale**2` with YaRN `mscale = 0.1*ln(40) + 1`, about 0.1352 (derived, not
measured).

**Short sequences.** vLLM's FLASH_ATTN_MLA metadata builder treats a sequence of up to
`reorder_batch_threshold = 512` tokens as decode, which is served from latents.
`register()` sets that class attribute to 1, the value of vLLM's other MLA builders. A
builder reads it when it is constructed, which is after plugins load. A vLLM without
that builder is left alone; the `prefill-only` guard still protects the capture.

### Guards

Each guard names a condition under which the rebuilt keys could differ from the
kernel's while the gate still passes or says nothing. A failed guard fails the job with
`MLA guard <name> failed at <layer>: <detail>` in the done file. Guards run only on the
job's own forward, in this order; the first failure wins.

| Guard | Fails when | Reason |
|---|---|---|
| `prefill-only` | the forward context has no attention metadata for the layer, `num_decode_tokens != 0`, or there is no prefill part | a decode step is served from latents, not from these keys |
| `chunked-context` | `prefill.chunked_context` is set | the prefill reads its context in chunks |
| `fp8-prefill` | `layer.kv_cache_dtype != "auto"`, or `prefill.q_data_type` is set and is not `q.dtype` | an FP8 prefill uses quantized queries and keys |
| `dcp` | `layer.dcp_q_replicate` is set, or `impl.dcp_world_size != 1` | decode context parallelism changes what a rank holds |
| `pcp` | `layer.use_pcp` is set | prefill context parallelism does too |
| `sparse` | `layer.use_sparse` is set | not every causal key is attended |
| `sliding-window` | `layer.sliding_window` is not None | the MLA view has no window |
| `output-dtype` | the output is not `torch.bfloat16` | the gate compares with a bf16 output |
| `scale` | `impl.scale` is not finite and positive, or `layer.scale` is set and differs from it by more than 1e-6 relative | the gate passes a scale that is wrong by less than its tolerance, and any scale that the kernel used too |

Wrong shapes, or a scale that is no number, have no guard: the job fails with PyTorch's
or Python's own error in the done file.

### Not verified live

DeepSeek-V3.1 was captured on EC2 in November 2026, and every stored capture passed the
gate (`notebooks/ablations/README.md`). Not checked on their own:

* that repeated `kv_b_proj` calls are bit-identical;
* that `prefill.q_data_type` is the bf16 query dtype in the default config;
* that the pinned image's vLLM is the source the line numbers above refer to (only the
  version string was matched).
