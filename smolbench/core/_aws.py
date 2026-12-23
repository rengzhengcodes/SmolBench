"""Provide AWS provisioning primitives for the EC2 provider and S3 tools.

Includes fresh-Session clients, ``Error.Code`` extraction, IAM role and
instance-profile creation, and a poll loop. There is deliberately no shared
provision -> poll -> teardown framework: ``ec2`` provisions one instance per
experiment and tears down nothing on exit (an on-box idle watchdog plus a
max-lifetime shutdown cover abandonment, since the instance outlives any one
section).

Functions import ``boto3`` and ``botocore`` lazily so inference paths do not
require AWS credentials or the SDK.
"""

import logging
import time
from typing import Callable, List, Optional, Required, TypedDict, TypeVar

#: Generic success-value type for `poll_until` -- whatever `check` returns.
T = TypeVar("T")


def fresh_client(service: str, region: Optional[str] = None):
    """Build a boto3 client from a new ``boto3.session.Session``.

    Avoids ``boto3.client(...)`` because the process-wide default session resolves
    ``~/.aws/credentials`` once and never re-reads it. Long-lived callers (such as
    notebook kernels running multi-hour evals) outlive short-lived IdP sessions and
    would otherwise fail with ``RequestExpired``/``ExpiredToken`` until restarted.
    A fresh session per call (without reusing clients) picks up rotated credentials
    on the next call.

    Args:
        region: If ``None``, defers to boto3's resolution order (used for IAM, a
            global service).
    """
    import boto3  # lazy: keep the inference paths boto3-free

    return boto3.session.Session().client(service, region_name=region)


def error_code(err: Exception) -> str:
    """Return ``err.response["Error"]["Code"]``, or ``""`` if absent.

    Accepts any exception: a missing, ``None``, or non-mapping ``.response`` or
    ``Error`` returns ``""`` instead of raising. Callers run this inside ``except``
    blocks to classify AWS errors, where a new exception would mask the original
    failure and abort remaining cleanup in teardown paths.
    """
    response = getattr(err, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return error.get("Code", "") if isinstance(error, dict) else ""


def ensure_instance_profile(role_name: str, bucket: str, propagation_sleep_s: int) -> str:
    """Return the EC2 instance-profile name for the S3 model cache, creating it if absent.

    Grants the role S3 list on ``bucket``, get/put on its objects, and
    ``AmazonSSMManagedInstanceCore`` (break-glass shell for instances launched
    without an SSH key). ``put_role_policy`` overwrites idempotently so the grant
    re-targets ``bucket`` even for a pre-existing role.

    Args:
        role_name: Name used for both the IAM role and the instance profile;
            returned as-is.
        propagation_sleep_s: Seconds to sleep before returning only when the role
            or profile is freshly created, so ``RunInstances`` sees the new IAM
            object.

    Raises:
        botocore.exceptions.ClientError: On any IAM failure except
            ``EntityAlreadyExists`` (``create_role``/``create_instance_profile``),
            ``LimitExceeded`` (``add_role_to_instance_profile``, meaning a role is
            already attached), and ``AccessDenied`` on ``create_role`` (scoped
            credentials; returns ``role_name`` optimistically).
    """
    import json as _json

    from botocore.exceptions import ClientError

    iam = fresh_client("iam")
    name = role_name
    # Key order is fixed: tests pin the exact ``AssumeRolePolicyDocument`` string.
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ec2.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    created = False
    try:
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=_json.dumps(trust))
        created = True
    except ClientError as err:
        if error_code(err) == "AccessDenied":
            # Scoped credentials (the EC2-only operator key) cannot manage IAM
            # at all, and create_role is the first IAM call, so this fails even
            # when the role/profile already exist from a prior
            # admin-credentialed run (the common case: the name is fixed).
            # Proceed optimistically -- if the profile genuinely does not
            # exist, RunInstances fails cleanly when it references it.
            logging.info(
                f"ensure_instance_profile: iam:CreateRole denied for scoped "
                f"credentials; assuming role/profile {name!r} already exists"
            )
            return name
        if error_code(err) != "EntityAlreadyExists":
            raise
    # put_role_policy overwrites idempotently, so the grant tracks the bucket.
    iam.put_role_policy(
        RoleName=name,
        PolicyName="smolbench-s3-model-cache",
        PolicyDocument=_json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:ListBucket"],
                        "Resource": f"arn:aws:s3:::{bucket}",
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject", "s3:PutObject"],
                        "Resource": f"arn:aws:s3:::{bucket}/*",
                    },
                ],
            }
        ),
    )
    iam.attach_role_policy(
        RoleName=name,
        PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    )
    try:
        iam.create_instance_profile(InstanceProfileName=name)
        created = True
    except ClientError as err:
        if error_code(err) != "EntityAlreadyExists":
            raise
    try:
        iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)
    except ClientError as err:
        if error_code(err) != "LimitExceeded":  # role already attached
            raise
    if created:
        time.sleep(propagation_sleep_s)  # let IAM propagate before RunInstances references it
    return name


def poll_until(
    check: Callable[[], Optional[T]],
    *,
    timeout_s: float,
    interval_s: float,
    on_timeout: Callable[[], Exception],
) -> T:
    """Poll ``check`` until it returns a non-``None`` value or times out.

    A non-``None`` result from ``check()`` returns immediately without consulting
    the deadline, so a success at or just past the deadline wins over
    ``on_timeout()``.

    Args:
        check: One poll attempt. Non-``None`` succeeds and is returned, ``None``
            keeps waiting, and exceptions propagate unchanged (for example, a
            reclaimed spot instance). All I/O belongs in this callable.
        timeout_s: Deadline in seconds, measured from entry.
        on_timeout: Returns (does not raise) the exception raised on timeout;
            deferred so it can close over state from the last ``check()`` call
            (for example, ``ec2.py`` embeds the last polled status in
            ``TimeoutError``).
    """
    deadline = time.time() + timeout_s
    while True:
        result = check()
        if result is not None:
            return result
        if time.time() > deadline:
            raise on_timeout()
        time.sleep(interval_s)


class DeploySpec(TypedDict, total=False):
    """Hold one model's EC2/vLLM deployment parameters.

    ``hf_model_id`` is the only required field; all other fields are optional,
    each with a documented default.
    """

    #: HuggingFace repo id to serve, e.g. ``"Qwen/Qwen2.5-1.5B-Instruct"``,
    #: passed as the control agent's ``hf_model_id`` payload field, i.e. vLLM's
    #: ``--model`` flag (``ec2.serve_model`` / ``_serve`` in ``payloads/agent.py.txt``).
    hf_model_id: Required[str]
    #: Tensor-parallel degree, ``spec.get("tp", 1)``: the ``tp`` payload field
    #: (vLLM's ``--tensor-parallel-size``).
    tp: int
    #: Context window vLLM launches with (``--max-model-len``),
    #: doubling as ``get_model_context_length``'s soft token guard. Read via
    #: ``spec.get("max_model_len", EC2_CONTEXT_LENGTH)``.
    max_model_len: int
    #: Extra CLI flags appended verbatim to the ``docker run``
    #: vLLM command (e.g. ``["--trust-remote-code"]``, ``["--reasoning-parser",
    #: "qwen3"]``); read via ``spec.get("vllm_args", [])``.
    vllm_args: List[str]
    #: A system prompt the provider layer injects ahead of every
    #: user prompt for this model (e.g. Nemotron-Ultra's "detailed thinking on"
    #: CoT toggle); read via ``spec.get("system_prompt")``. Uniquely, it has no
    #: non-None default: absence means "no provider-injected system prompt".
    system_prompt: str
    #: Repo id to load this model's TOKENIZER from when that
    #: differs from ``hf_model_id``; ``tokenization.for_model`` reads it via
    #: ``spec.get("tokenizer_hf_id")``, falling back to ``hf_model_id``. Exists
    #: because a quantized redistribution occasionally ships weights with no
    #: ``tokenizer.json`` while its unquantized base repo has one; the
    #: tokenizer is identical either way, so pointing at the base repo keeps
    #: token-matched prompts (the induction noise arm) buildable.
    tokenizer_hf_id: str
    #: LoRA adapters to stage from S3 and register with vLLM,
    #: as ``[{"name": ..., "s3": "<prefix>/<base_key>[/<sub>]", "region": ...}]``.
    #: ``ec2.serve_model`` consumes this field and passes the staging plan to
    #: the on-box agent. Base-only studies never set it.
    adapters: list
