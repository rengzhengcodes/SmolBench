"""The repository root and ``s3://`` URIs: pure path helpers with no IO."""

from pathlib import Path

import smolbench


def repo_root() -> Path:
    """Return the absolute repository root for cwd-independent result paths."""
    return Path(smolbench.__file__).resolve().parents[1]


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Parse an ``s3://`` URI into its bucket and base prefix.

    Parses ``s3://bucket[/base-prefix]`` into ``(bucket, base_prefix)``. Central
    parsing keeps readers and writers on the same prefix; surrounding env
    whitespace is stripped by ``resolve_store``, but URI segments may not
    contain whitespace.

    Raises:
        ValueError: On a missing ``"s3://"`` scheme or an empty or
            whitespace-bearing segment.
    """
    if not uri.startswith("s3://"):
        raise ValueError(
            f"S3 URI {uri!r} is malformed: must start with 's3://'"
        )
    rest = uri[len("s3://") :].removesuffix("/")
    segments = rest.split("/")
    for i, seg in enumerate(segments):
        kind = "bucket name" if i == 0 else "prefix segment"
        if not seg:
            raise ValueError(
                f"S3 URI {uri!r} is malformed: empty {kind} (a double slash, "
                "or nothing between/after slashes)"
            )
        if seg != seg.strip() or any(ch.isspace() for ch in seg):
            raise ValueError(
                f"S3 URI {uri!r} is malformed: {kind} {seg!r} "
                "contains whitespace"
            )
    bucket, *prefix_segments = segments
    base_prefix = "/".join(prefix_segments)
    return bucket, base_prefix
