"""S3 contract tests; no network or production credentials."""

from types import SimpleNamespace

import pytest
from app.storage_client import StorageConfigurationError, build_storage_client
from botocore.stub import Stubber


def settings(**overrides):
    values = dict(
        environment="development",
        object_storage_endpoint="objects.example.test",
        object_storage_region="fsn1",
        object_storage_secure=True,
        object_storage_path_style=False,
        object_storage_access_key="fixture-key",
        object_storage_secret_key="fixture-secret",  # pragma: allowlist secret
        object_storage_access_key_file="",
        object_storage_secret_key_file="",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("path_style", [False, True])
def test_explicit_region_tls_signing_addressing(path_style):
    client = build_storage_client(settings(object_storage_path_style=path_style))
    try:
        assert client.meta.endpoint_url == "https://objects.example.test"
        assert client.meta.region_name == "fsn1"
        assert client.meta.config.signature_version == "s3v4"
        assert client.meta.config.s3["addressing_style"] == ("path" if path_style else "virtual")
        assert client.meta.config.request_checksum_calculation == "when_required"
        assert client.meta.config.retries["total_max_attempts"] == 1
        with Stubber(client) as stub:
            stub.add_response("head_object", {"ContentLength": 3, "ETag": '"abc"'}, {"Bucket": "fixture-bucket", "Key": "fixture"})
            assert client.head_object(Bucket="fixture-bucket", Key="fixture")["ContentLength"] == 3
            stub.assert_no_pending_responses()
    finally:
        client.close()


def test_production_credentials_from_protected_files(tmp_path):
    access = tmp_path / "access"
    secret = tmp_path / "secret"
    for path, value in ((access, "fixture-key"), (secret, "fixture-secret")):  # pragma: allowlist secret
        path.write_text(value + "\n")
        path.chmod(0o400)
    cfg = settings(
        environment="production",
        object_storage_access_key="",
        object_storage_secret_key="",
        object_storage_access_key_file=str(access),
        object_storage_secret_key_file=str(secret),
    )
    client = build_storage_client(cfg)
    client.close()
    secret.chmod(0o644)
    with pytest.raises(StorageConfigurationError, match="credential file"):
        build_storage_client(cfg)
    secret.chmod(0o400)
    link = tmp_path / "link"
    link.symlink_to(secret)
    cfg.object_storage_secret_key_file = str(link)
    with pytest.raises(StorageConfigurationError, match="credential file"):
        build_storage_client(cfg)


@pytest.mark.parametrize("changes", [
    {"environment": "production"},
    {"environment": "production", "object_storage_secure": False},
    {"environment": "production", "object_storage_region": ""},
    {"object_storage_endpoint": "https://objects.example.test"},
    {"object_storage_endpoint": "objects.example.test/bucket"},
    {"object_storage_endpoint": "user@objects.example.test"},
    {"object_storage_endpoint": "objects.example.test:99999"},
    {"object_storage_endpoint": ""},
    {"object_storage_access_key": ""},
    {"object_storage_access_key_file": "/unused"},
])
def test_invalid_configuration_fails_closed(changes):
    with pytest.raises(StorageConfigurationError):
        build_storage_client(settings(**changes))


def test_permission_denial_is_not_retried_or_converted_to_success():
    from botocore.exceptions import ClientError
    client = build_storage_client(settings())
    try:
        with Stubber(client) as stub:
            stub.add_client_error("get_object", "AccessDenied", "denied", http_status_code=403,
                                  expected_params={"Bucket": "fixture-bucket", "Key": "forbidden"})
            with pytest.raises(ClientError) as exc:
                client.get_object(Bucket="fixture-bucket", Key="forbidden")
            assert exc.value.response["Error"]["Code"] == "AccessDenied"
            stub.assert_no_pending_responses()
    finally:
        client.close()
