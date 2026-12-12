"""Explicit S3 client configuration for isolated media workers."""
from __future__ import annotations

import os
import re
import stat
from urllib.parse import urlsplit

import boto3
from botocore.config import Config


class StorageConfigurationError(RuntimeError):
    pass


def _credential(inline: str, path: str, *, production: bool) -> str:
    if inline and path:
        raise StorageConfigurationError("Conflicting object storage credential sources")
    if production and (inline or not path):
        raise StorageConfigurationError("Production object storage requires credential files")
    if path:
        if not os.path.isabs(path):
            raise StorageConfigurationError("Object storage credential path must be absolute")
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, os.geteuid())
                    or stat.S_IMODE(info.st_mode) & 0o077
                    or not 0 < info.st_size <= 4096
                ):
                    raise ValueError("credential metadata")
                raw = stream.read(4097)
                if len(raw) != info.st_size:
                    raise ValueError("credential size")
                value = raw.decode("ascii").removesuffix("\n")
        except (OSError, UnicodeError, ValueError):
            raise StorageConfigurationError("Object storage credential file unavailable or invalid") from None
    else:
        value = inline
    if not value or len(value) > 4096 or not re.fullmatch(r"[!-~]+", value):
        raise StorageConfigurationError("Object storage credentials are missing or invalid")
    return value


def build_storage_client(settings, *, read_timeout: int = 60):
    """No bucket discovery, ambient credential chain, proxy or SDK private API."""
    production = settings.environment.strip().lower() in {"production", "prod"}
    endpoint = settings.object_storage_endpoint
    if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", endpoint):
        raise StorageConfigurationError("Object storage endpoint must be host[:port]")
    parsed = urlsplit("//" + endpoint)
    try:
        port = parsed.port
    except ValueError:
        raise StorageConfigurationError("Invalid object storage endpoint port") from None
    if not parsed.hostname or port == 0:
        raise StorageConfigurationError("Invalid object storage endpoint")
    secure = settings.object_storage_secure
    region = settings.object_storage_region
    if production and (
        not secure or not region or parsed.hostname in {"minio", "localhost", "127.0.0.1"}
    ):
        raise StorageConfigurationError("Production object storage requires explicit region and HTTPS")
    access = _credential(
        settings.object_storage_access_key, settings.object_storage_access_key_file, production=production
    )
    secret = _credential(
        settings.object_storage_secret_key, settings.object_storage_secret_key_file, production=production
    )
    return boto3.session.Session(
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name=region or "us-east-1",
    ).client(
        "s3",
        endpoint_url=("https://" if secure else "http://") + endpoint,
        verify=True,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path" if settings.object_storage_path_style else "virtual"},
            connect_timeout=5,
            read_timeout=read_timeout,
            retries={"total_max_attempts": 1, "mode": "standard"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            proxies={},
        ),
    )
