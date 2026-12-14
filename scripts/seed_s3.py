"""Seed a local S3 emulator (RustFS in docker-compose.yml) with test datasets.

Creates the bucket if needed and uploads every dataset under the source
directory (by default tests/fixtures), keeping relative paths, so for example
tests/fixtures/zarr_store_v3.zarr becomes s3://<bucket>/zarr_store_v3.zarr.

Connection settings come from the standard AWS environment variables
(AWS_ENDPOINT_URL, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_REGION).

    python scripts/seed_s3.py [SOURCE_DIR] [--bucket BUCKET]
"""

import argparse
import os
import sys
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError

# generator scripts and recorded HTTP responses are not datasets
SKIP_SUFFIXES = {".py", ".pyc"}
SKIP_DIRS = {"responses", "__pycache__"}


def wait_for_s3(client, timeout: float = 60.0) -> None:
    """Block until the S3 endpoint answers, or exit after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            client.list_buckets()
            return
        except (EndpointConnectionError, ClientError) as e:
            if time.monotonic() > deadline:
                sys.exit(f"S3 endpoint not ready after {timeout:.0f}s: {e}")
            time.sleep(1)


def main() -> None:
    """Create the bucket and upload the datasets."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", nargs="?", default="tests/fixtures", type=Path)
    parser.add_argument(
        "--bucket", default=os.environ.get("SEED_BUCKET", "titiler-multidim-local")
    )
    args = parser.parse_args()

    if not args.source.is_dir():
        sys.exit(f"source directory not found: {args.source}")

    # path-style addressing: emulators don't resolve <bucket>.<host> names
    client = boto3.client("s3", config=Config(s3={"addressing_style": "path"}))
    print(f"Waiting for S3 at {client.meta.endpoint_url} ...", flush=True)
    wait_for_s3(client)

    try:
        client.head_bucket(Bucket=args.bucket)
    except ClientError:
        client.create_bucket(Bucket=args.bucket)
        print(f"Created bucket {args.bucket}")

    count = 0
    for path in sorted(args.source.rglob("*")):
        rel = path.relative_to(args.source)
        if (
            not path.is_file()
            or path.suffix in SKIP_SUFFIXES
            or SKIP_DIRS.intersection(rel.parts)
        ):
            continue
        client.upload_file(str(path), args.bucket, rel.as_posix())
        count += 1

    print(f"Uploaded {count} files from {args.source} to s3://{args.bucket}/")
    for top in sorted(args.source.iterdir()):
        if top.name not in SKIP_DIRS and top.suffix not in SKIP_SUFFIXES:
            print(f"  s3://{args.bucket}/{top.name}")


if __name__ == "__main__":
    main()
