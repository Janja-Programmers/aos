from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from infra.backup.tests.test_local_encrypted_retention import _layout, _write_executable, ROOT


MOCK_COMPOSE = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
path = Path(os.environ["FAKE_SERVICE_STATE"])
state = json.loads(path.read_text())
cmd, *services = sys.argv[1:]
if cmd == "ps":
    assert services[0] == "-q"
    print("mock-" + services[1])
elif cmd == "stop":
    # Emulate a partial Compose stop: Qdrant stops before MinIO fails.
    state["qdrant"] = False
    path.write_text(json.dumps(state))
    raise SystemExit(12)
elif cmd == "start":
    service = services[0]
    if service == os.environ.get("FAIL_RECOVERY_SERVICE"):
        raise SystemExit(13)
    state[service] = True
    path.write_text(json.dumps(state))
else:
    raise AssertionError((cmd, services))
"""

MOCK_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["inspect", "--format"]:
    service = args[-1].removeprefix("mock-")
    state = json.loads(Path(os.environ["FAKE_SERVICE_STATE"]).read_text())
    print(str(state[service]).lower())
else:
    raise AssertionError(args)
"""


def _run_partial_stop(tmp_path: Path, *, fail_restart: str = ""):
    backup_root, env = _layout(tmp_path)
    bin_dir = tmp_path / "bin"
    state_path = tmp_path / "service-state.json"
    state_path.write_text(json.dumps({"qdrant": True, "minio": True}))
    compose_path = bin_dir / "fake-compose"
    _write_executable(compose_path, MOCK_COMPOSE)
    _write_executable(bin_dir / "docker", MOCK_DOCKER)
    env_file = tmp_path / "backup.env"
    with env_file.open("a") as handle:
        handle.write("\n".join([
            "QUIESCE_DOCKER_VOLUMES=true",
            "INCLUDE_QDRANT_DATA=true",
            "INCLUDE_MINIO_DATA=true",
            f"DOCKER_COMPOSE_COMMAND={compose_path}",
        ]) + "\n")
    env.update(
        FAKE_SERVICE_STATE=str(state_path),
        FAIL_RECOVERY_SERVICE=fail_restart,
    )
    result = subprocess.run(
        ["bash", str(ROOT / "infra/backup/backup.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, json.loads(state_path.read_text()), backup_root


def test_partial_stop_restores_originally_running_services(tmp_path: Path):
    result, state, backup_root = _run_partial_stop(tmp_path)
    assert result.returncode != 0  # Backup must not proceed after failed stop.
    assert state == {"qdrant": True, "minio": True}
    assert "Restoring originally running service" in result.stdout
    assert not list(backup_root.glob("*.tar.gz.age"))
    root = backup_root / ".plaintext-work"
    assert not root.exists() or not list(root.iterdir())


def test_restart_failure_is_reported_and_fails_closed(tmp_path: Path):
    result, state, _ = _run_partial_stop(tmp_path, fail_restart="qdrant")
    assert result.returncode != 0
    assert state["qdrant"] is False
    assert state["minio"] is True  # Recovery of the other service still attempted.
    assert "Failed to restart qdrant" in result.stderr
    assert "not running after recovery" in result.stderr
