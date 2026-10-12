from __future__ import annotations

import importlib
from dataclasses import replace

import pytest

storage_config = importlib.import_module("app.config")
worker = importlib.import_module("app.worker")


def test_s3_configuration_is_provider_neutral(monkeypatch):
    monkeypatch.setenv("AOS_OBJECT_STORAGE_ENDPOINT", "fsn1.your-objectstorage.com")
    monkeypatch.setenv("AOS_OBJECT_STORAGE_ACCESS_KEY", "test-key")  # pragma: allowlist secret
    monkeypatch.setenv("AOS_OBJECT_STORAGE_SECRET_KEY", "test-secret")  # pragma: allowlist secret
    monkeypatch.setenv("AOS_OBJECT_STORAGE_SECURE", "true")
    monkeypatch.setenv("AOS_OBJECT_STORAGE_REGION", "fsn1")
    monkeypatch.setenv("AOS_OBJECT_STORAGE_PATH_STYLE", "false")
    config = storage_config.get_settings()
    assert config.object_storage_endpoint == "fsn1.your-objectstorage.com"
    assert config.object_storage_secure
    assert config.object_storage_region == "fsn1"
    assert not config.object_storage_path_style
    assert config.object_storage_access_key == "test-key"
    assert config.object_storage_secret_key == "test-secret"  # pragma: allowlist secret


@pytest.mark.parametrize("path_style", [True, False])
def test_s3_client_addressing_modes_without_network(monkeypatch, path_style):
    config = replace(
        storage_config.get_settings(),
        object_storage_endpoint="minio:9000" if path_style else "fsn1.your-objectstorage.com",
        object_storage_access_key="key",  # pragma: allowlist secret
        object_storage_secret_key="secret",  # pragma: allowlist secret
        object_storage_secure=not path_style,
        object_storage_region="" if path_style else "fsn1",
        object_storage_path_style=path_style,
    )
    monkeypatch.setattr(worker, "get_settings", lambda: config)
    client = worker._object_storage_client()
    assert client._base_url.virtual_style_flag is (not path_style)


def test_s3_client_requires_credentials(monkeypatch):
    config = replace(storage_config.get_settings(), object_storage_access_key="", object_storage_secret_key="")
    monkeypatch.setattr(worker, "get_settings", lambda: config)
    with pytest.raises(worker.VideoProcessingError, match="Object storage credentials"):
        worker._object_storage_client()
