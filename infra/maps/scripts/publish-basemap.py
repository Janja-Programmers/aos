#!/usr/bin/env python3
"""Stage, verify, activate or roll back a canonical Maps data release."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from maps_release import POINTER, PublicOrigin, ReleaseError, Store, activate_release, publish, require, version


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ReleaseError(f"{name} is required")
    return value


def client(policy=False):
    # Boto3's S3 protocol is used against the configured AOS object store,
    # not an AWS service. Conditional multipart completion is required.
    import boto3
    from botocore.config import Config

    endpoint = env("MAPS_OBJECT_STORAGE_ENDPOINT")
    prefix = "MAPS_OBJECT_STORAGE_POLICY" if policy else "MAPS_OBJECT_STORAGE"
    return boto3.client(
        "s3", endpoint_url=endpoint, aws_access_key_id=env(prefix + "_ACCESS_KEY"),
        aws_secret_access_key=env(prefix + "_SECRET_KEY"), region_name=os.environ.get("MAPS_OBJECT_STORAGE_REGION") or "us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, request_checksum_calculation="when_required", response_checksum_validation="when_required", connect_timeout=10, read_timeout=120),
    )


def provision_policy(bucket):
    storage = client(policy=True)
    try:
        storage.head_bucket(Bucket=bucket)
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") not in ("404", "NotFound", "NoSuchBucket"):
            raise
        region = os.environ.get("MAPS_OBJECT_STORAGE_REGION") or "us-east-1"
        args = {} if region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": region}}
        storage.create_bucket(Bucket=bucket, **args)
    policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": ["*"]}, "Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{bucket}/basemap/*"]}]}
    storage.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
    return {"bucket": bucket, "policy": "basemap-read-only"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("provision-policy")
    commands.add_parser("status")
    stage = commands.add_parser("stage")
    stage.add_argument("--scope", choices=("global", "regional"), default="global", help="Regional is an explicit staging-only operator policy")
    stage.add_argument("--glyph-dir", type=Path, required=True, help="Verified glyph ranges and provenance")
    stage.add_argument("--terrain-dir", type=Path, help="Optional validated regional terrain package")
    stage.add_argument("--imagery-dir", type=Path, help="Optional validated regional imagery package")
    for name in ("activate", "rollback"):
        p = commands.add_parser(name)
        p.add_argument("release_id")
        p.add_argument("--scope", choices=("global", "regional"), default="global", help="Regional is an explicit staging-only operator policy")
        p.add_argument("--expect-current", required=True, help='Exact quoted current pointer ETag, or absent')
    args = parser.parse_args()
    bucket = env("MAPS_OBJECT_STORAGE_BUCKET")
    if args.command == "provision-policy":
        result = provision_policy(bucket)
    else:
        store = Store(client(), bucket)
        if args.command == "status":
            head = store.head(POINTER)
            result = {"current_etag": head["ETag"] if head else "absent"}
        elif args.command == "stage":
            dataset_version = version(env("MAP_DATA_VERSION"))
            filename = env("BASEMAP_PMTILES_FILENAME")
            require(Path(filename).name == filename and filename.endswith(".pmtiles"), "Invalid PMTiles filename")
            root = Path(__file__).resolve().parents[3]
            archive = root / "maps" / "basemap" / dataset_version / filename
            if args.scope == "global":
                from maps_vector import inspect_global_coverage
                coverage = inspect_global_coverage(archive)
                require(coverage["passed"], "Global tile coverage sample failed: " + "; ".join(coverage["failures"]))
            doc = publish(store, archive, dataset_version, env("MAPS_PUBLIC_BASE_URL"), args.glyph_dir, args.terrain_dir, args.imagery_dir, global_required=args.scope == "global")
            result = {"staged": doc["release_id"], "activated": False}
            if args.scope == "global":
                result["coverage"] = coverage
                result["vector_sha256"] = doc["datasets"]["vector"]["sha256"]
        else:
            origin = PublicOrigin(env("MAPS_PUBLIC_BASE_URL"), env("MAPS_WEB_ORIGIN"), global_required=args.scope == "global")
            doc = activate_release(store, args.release_id, args.expect_current, origin.verify, global_required=args.scope == "global")
            result = {"active": doc["release_id"], "operation": args.command, "public_pointer_verification_required": True}
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except ReleaseError as exc:
        raise SystemExit(f"Maps release HOLD: {exc}") from None
    except Exception as exc:
        # Do not print storage URLs, credentials or provider response bodies.
        raise SystemExit(f"Maps release HOLD: {type(exc).__name__}; inspect operator-side evidence before retrying") from None
