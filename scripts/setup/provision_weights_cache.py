"""Set up the S3 model-weights cache of the EC2 instances with ADMIN rights.

Creates the cache bucket if it is absent, and creates or updates the role and
instance profile that let an instance read and write it. A launch creates none
of this: it checks that both exist and names this script if one does not.

There is nothing to configure here. The bucket, its region and the role are the
ones a launch from the same environment uses: ``EC2_S3_MODEL_CACHE``,
``EC2_S3_CACHE_REGION`` and ``EC2_INSTANCE_ROLE_NAME``, as
``smolbench.hosting`` reads them. The script loads no ``keys.env``, whose
operator key would replace the ADMIN credentials.

Run it once, and again after a change of any of the three: the role reaches only
the bucket of the last run. Every step is idempotent. Denied calls exit 1.

Examples:
    EC2_S3_MODEL_CACHE=s3://<bucket>/hf EC2_S3_CACHE_REGION=us-west-2 \\
        .venv/bin/python scripts/setup/provision_weights_cache.py
"""

import logging
import sys
from collections.abc import Sequence
from typing import Optional

import aws_setup

from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.serving import provider


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Set up the cache and return 1 when an AWS call is denied, else 0."""
    run_from_argv(RunModel, argv)  # takes no parameters
    # Shows that a refused look at the bucket was accepted for its name.
    logging.basicConfig(level=logging.INFO)
    cache = provider.weights_cache()
    if cache is None:
        sys.exit(
            "error: EC2_S3_MODEL_CACHE is not set; set it to the s3:// URI "
            "that the launches will use"
        )

    print(
        f"Provisioning {cache.bucket!r} in {cache.region} "
        f"(role {cache.role_name!r})..."
    )
    denied = aws_setup.provision_weights_cache(
        cache.bucket, cache.region, cache.role_name, report=print
    )
    if denied:
        print(aws_setup.denied_message(denied))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
