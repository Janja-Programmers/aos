"""S3 contract tests; no network or production credentials."""

import io
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from app import worker
from app.storage_client import StorageConfigurationError, build_storage_client
from boto3.s3.transfer import TransferConfig
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber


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


BUCKET = "fixture-bucket"
KEY = "shorts/playback/fixture.mp4"
MIB = 1024 * 1024


@pytest.fixture
def s3():
    client = build_storage_client(settings())
    try:
        yield client
    finally:
        client.close()


def test_virtual_host_sigv4_signing_scope(s3):
    url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": KEY}, ExpiresIn=60)
    parsed = urlsplit(url)
    assert parsed.hostname == BUCKET + ".objects.example.test"
    assert parsed.scheme == "https"
    assert parse_qs(parsed.query)["X-Amz-Credential"][0].endswith("/fsn1/s3/aws4_request")


@pytest.mark.parametrize("limit,accepted", [(3, True), (2, False)])
def test_download_stream_closes_and_enforces_limit(s3, tmp_path, limit, accepted):
    raw = io.BytesIO(b"abc")
    with Stubber(s3) as stub:
        stub.add_response("get_object", {"Body": StreamingBody(raw, 3), "ContentLength": 3}, {"Bucket": BUCKET, "Key": KEY})
        args = dict(bucket=BUCKET, object_key=KEY, destination=str(tmp_path / "input"), max_bytes=limit)
        if accepted:
            worker._download_object(s3, **args)
            assert (tmp_path / "input").read_bytes() == b"abc"
        else:
            with pytest.raises(worker.VideoProcessingError, match="size limit"):
                worker._download_object(s3, **args)
        assert raw.closed
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("size", [3, 17 * MIB])
def test_single_and_multipart_upload_with_head(s3, tmp_path, monkeypatch, size):
    path = tmp_path / "fixture"
    with path.open("wb") as stream:
        stream.truncate(size)
    # Serialize SDK transfer tasks only for deterministic stub ordering.
    monkeypatch.setattr(worker, "TransferConfig", lambda **kw: TransferConfig(**kw, use_threads=False))
    loc = {"Bucket": BUCKET, "Key": KEY}
    with Stubber(s3) as stub:
        if size < 16 * MIB:
            stub.add_response("put_object", {"ETag": '"etag"'}, {**loc, "Body": ANY, "ContentType": "video/mp4"})
        else:
            stub.add_response("create_multipart_upload", {"UploadId": "fixture-upload"}, {**loc, "ContentType": "video/mp4"})
            for number in (1, 2):
                stub.add_response("upload_part", {"ETag": f'"part-{number}"'}, {**loc, "UploadId": "fixture-upload", "PartNumber": number, "Body": ANY})
            stub.add_response("complete_multipart_upload", {"ETag": '"etag"'}, {**loc, "UploadId": "fixture-upload", "MultipartUpload": {"Parts": [{"ETag": '"part-1"', "PartNumber": 1}, {"ETag": '"part-2"', "PartNumber": 2}]}})
        stub.add_response("head_object", {"ContentLength": size, "ETag": '"etag"'}, loc)
        result = worker._upload_file(s3, bucket=BUCKET, object_key=KEY, file_path=str(path), content_type="video/mp4")
        assert result["size_bytes"] == size
        assert result["etag"] == "etag"
        assert result["stored_object_key"] == KEY
        stub.assert_no_pending_responses()


def test_upload_metadata_mismatch_fails_closed(s3, tmp_path, monkeypatch):
    path = tmp_path / "fixture"
    path.write_bytes(b"abc")
    monkeypatch.setattr(worker, "TransferConfig", lambda **kw: TransferConfig(**kw, use_threads=False))
    loc = {"Bucket": BUCKET, "Key": KEY}
    with Stubber(s3) as stub:
        stub.add_response("put_object", {"ETag": '"etag"'}, {**loc, "Body": ANY, "ContentType": "video/mp4"})
        stub.add_response("head_object", {"ContentLength": 2, "ETag": '"etag"'}, loc)
        with pytest.raises(worker.VideoProcessingError, match="Stored object size mismatch"):
            worker._upload_file(s3, bucket=BUCKET, object_key=KEY, file_path=str(path), content_type="video/mp4")
        stub.assert_no_pending_responses()


def test_failed_multipart_aborts_without_head_or_success(s3, tmp_path, monkeypatch):
    path = tmp_path / "fixture"
    with path.open("wb") as stream:
        stream.truncate(17 * MIB)
    monkeypatch.setattr(worker, "TransferConfig", lambda **kw: TransferConfig(**kw, use_threads=False))
    from boto3.exceptions import S3UploadFailedError
    loc = {"Bucket": BUCKET, "Key": KEY}
    with Stubber(s3) as stub:
        stub.add_response("create_multipart_upload", {"UploadId": "fixture-upload"}, {**loc, "ContentType": "video/mp4"})
        stub.add_client_error("upload_part", "AccessDenied", "denied", http_status_code=403,
                              expected_params={**loc, "UploadId": "fixture-upload", "PartNumber": 1, "Body": ANY})
        stub.add_response("abort_multipart_upload", {}, {**loc, "UploadId": "fixture-upload"})
        with pytest.raises(S3UploadFailedError):
            worker._upload_file(s3, bucket=BUCKET, object_key=KEY, file_path=str(path), content_type="video/mp4")
        stub.assert_no_pending_responses()
