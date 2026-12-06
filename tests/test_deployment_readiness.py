"""Offline deployment readiness, durable storage, secret hygiene, and health-check tests."""
from __future__ import annotations

import json
import sys
import types
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot_runtime
import config
import health_check


def test_render_blueprint_configures_persistent_disk_and_required_secrets():
    render_cfg = yaml.safe_load((ROOT / "render.yaml").read_text(encoding="utf-8"))
    services = render_cfg["services"]
    assert len(services) == 1
    svc = services[0]
    assert svc["runtime"] == "docker"
    assert svc["plan"] != "free"
    assert svc["healthCheckPath"] == "/readyz"

    disk = svc["disk"]
    assert disk["mountPath"] == "/app/data"
    assert disk["sizeGB"] >= 1

    env_map = {item["key"]: item for item in svc["envVars"]}
    assert env_map["DATA_DIR"]["value"] == "/app/data"
    assert env_map["REQUIRE_PERSISTENT_STORAGE"]["value"] == "true"

    required_secrets = {
        "ZOOM_ACCOUNT_ID",
        "ZOOM_CLIENT_ID",
        "ZOOM_CLIENT_SECRET",
        "ZOOM_USER_ID",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_AUTHORIZED_USER_IDS",
        "PART_ROUTING_JSON",
        "GOOGLE_TOKEN_G10_JSON",
        "GOOGLE_TOKEN_G9_JSON",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "UNDO_OWNERSHIP_HMAC_SECRET",
    }
    for key in required_secrets:
        assert key in env_map, f"{key} missing from render.yaml"
        assert env_map[key].get("sync") is False
        assert "value" not in env_map[key]


def test_docker_and_compose_and_deploy_artifacts_are_consistent():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.11-slim" in dockerfile
    assert "COPY *.py ./" in dockerfile
    assert "mkdir -p /app/data" in dockerfile
    assert not any(
        line.strip().upper().startswith("VOLUME")
        for line in dockerfile.splitlines()
        if not line.strip().startswith("#")
    )
    assert "/livez" in dockerfile
    assert "ENV DATA_DIR=/app/data" in dockerfile
    assert "CMD [\"python\", \"bot_runtime.py\", \"--bot\"]" in dockerfile

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["zoom-drive"]
    assert "/readyz" in " ".join(svc["healthcheck"]["test"])
    env_list = svc["environment"]
    assert "DATA_DIR=/app/data" in env_list
    assert "REQUIRE_PERSISTENT_STORAGE=true" in env_list
    volumes = svc["volumes"]
    assert "./data:/app/data" in volumes
    # Single-file bind mounts for state files break atomic os.replace and must not exist
    assert not any(v.endswith(":/app/processed.json") or v.endswith(":/app/undo_history.json") for v in volumes)

    prepare_src = (ROOT / "prepare_botkeep_deploy.py").read_text(encoding="utf-8")
    assert '"backup_restore.py"' in prepare_src
    assert '"undo_ownership.py"' in prepare_src

    deploy_zip = ROOT / "botkeep_deploy.zip"
    if deploy_zip.exists():
        with zipfile.ZipFile(deploy_zip, "r") as zf:
            names = set(zf.namelist())
        forbidden = {".env", "processed.json", "undo_history.json", "credentials.json", "token.json", "service_account.json"}
        assert not (names & forbidden)
        assert not any(n.startswith("token_") and n.endswith(".json") for n in names)


def test_verify_persistent_storage_checks_writability_and_mount_requirement(tmp_path: Path, monkeypatch):
    # Writable directory without mount requirement succeeds and cleans up probes
    ok, msg = config.verify_persistent_storage(tmp_path, require_mount=False)
    assert ok is True
    assert "OK" in msg
    assert list(tmp_path.iterdir()) == []

    # Ephemeral directory (ismount=False) with require_mount=True must fail
    monkeypatch.setattr(config.os.path, "ismount", lambda _p: False)
    ok_unmounted, msg_unmounted = config.verify_persistent_storage(tmp_path, require_mount=True)
    assert ok_unmounted is False
    assert "not a mounted" in msg_unmounted

    # Mounted directory (ismount=True) passes
    monkeypatch.setattr(config.os.path, "ismount", lambda _p: True)
    ok_mounted, _ = config.verify_persistent_storage(tmp_path, require_mount=True)
    assert ok_mounted is True

    # Atomic replace failure reports error and leaves no probe residue
    with patch.object(config.os, "replace", side_effect=OSError("read-only filesystem")):
        ok_err, msg_err = config.verify_persistent_storage(tmp_path, require_mount=False)
    assert ok_err is False
    assert "not writable/atomic" in msg_err
    assert list(tmp_path.iterdir()) == []

    # File instead of directory fails
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    ok_file, _ = config.verify_persistent_storage(not_a_dir, require_mount=False)
    assert ok_file is False


def test_write_env_json_normalizes_and_handles_fallback(tmp_path: Path, monkeypatch):
    target = tmp_path / "service_account.json"
    monkeypatch.setenv("TEST_SA_JSON", ' "{\n\t"type": "service_account",\r\n "project_id": "demo"\n}" ')
    config._write_env_json("TEST_SA_JSON", target)
    assert json.loads(target.read_text(encoding="utf-8")) == {"type": "service_account", "project_id": "demo"}

    # Fallback writes raw cleaned text when JSON is malformed
    bad_target = tmp_path / "bad.json"
    monkeypatch.setenv("TEST_BAD_JSON", "{not-json\n")
    config._write_env_json("TEST_BAD_JSON", bad_target)
    assert bad_target.read_text(encoding="utf-8") == "{not-json"


def test_validate_config_covers_all_required_failure_modes(tmp_path: Path, monkeypatch):
    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type":"service_account"}', encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "za")
    monkeypatch.setattr(config, "ZOOM_CLIENT_ID", "zc")
    monkeypatch.setattr(config, "ZOOM_CLIENT_SECRET", "zs")
    monkeypatch.setattr(config, "ZOOM_USER_ID", "zu")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "tb")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-100123")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "42")
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "5c1e8b3a70d94f261a5c8e3b70d92f4681c5e3a790d4b2f618a5c3e970b4d2f8")
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "service_account")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", sa_file)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G9": {"1": {"folder_id": "g9f1", "index_file_id": "g9i1"}},
            "G10": {"1": {"folder_id": "g10f1", "index_file_id": "g10i1"}},
        },
    )
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", False)
    monkeypatch.setenv("PORT", "8080")

    # Baseline valid config passes
    config.validate_config(need_google=True)

    # Missing HMAC secret fails when need_google=True
    with monkeypatch.context() as m:
        m.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "")
        with pytest.raises(ValueError, match="UNDO_OWNERSHIP_HMAC_SECRET"):
            config.validate_config(need_google=True)

    # Unmounted storage fails when REQUIRE_PERSISTENT_STORAGE=True
    with monkeypatch.context() as m:
        m.setattr(config, "REQUIRE_PERSISTENT_STORAGE", True)
        m.setattr(config.os.path, "ismount", lambda _p: False)
        with pytest.raises(ValueError, match="Persistent storage verification failed"):
            config.validate_config(need_google=True)

    # Invalid tuning, routing, timezone, webhook, and Google settings
    with monkeypatch.context() as m:
        m.setattr(config, "ZOOM_ACCOUNT_ID", "")
        m.setattr(config, "LOOKBACK_DAYS", 0)
        m.setattr(config, "UPLOAD_CHUNK_SIZE", 100)
        m.setattr(config, "DEFAULT_FOLDER_KEY", "99")
        m.setattr(config, "LOCAL_TIMEZONE", "Invalid/Zone")
        m.setattr(config, "MIN_RECORDING_SIZE_MB", 50)
        m.setattr(config, "MAX_RECORDING_SIZE_MB", 10)
        m.setattr(config, "MAX_RETRIES", -1)
        m.setattr(config, "BACKOFF_BASE_SECONDS", -1)
        m.setattr(config, "BACKOFF_MAX_SECONDS", -1)
        m.setattr(config, "HTTP_TIMEOUT_SECONDS", 0)
        m.setattr(config, "ZOOM_RATE_LIMIT", 0)
        m.setattr(config, "TELEGRAM_USE_WEBHOOK", True)
        m.setattr(config, "TELEGRAM_WEBHOOK_URL", "")
        m.setattr(config, "THUMBNAIL_TIME_OFFSET", -1)
        m.setattr(config, "GOOGLE_AUTH_MODE", "bad_mode")
        m.setattr(
            config,
            "PART_ROUTING",
            {
                "G9": {"bad": {}, "1": {"folder_id": "dup", "index_file_id": "dup_idx"}, "3": {"folder_id": "dup", "index_file_id": "dup_idx"}},
                "G10": {},
            },
        )
        m.delenv("PORT", raising=False)
        m.delenv("RENDER", raising=False)
        m.delenv("RAILWAY_ENVIRONMENT", raising=False)
        m.setattr(config, "WEBHOOK_PORT", 9999)
        with pytest.raises(ValueError) as exc_info:
            config.validate_config(need_google=True)
        msg = str(exc_info.value)
        assert "ZOOM_ACCOUNT_ID" in msg
        assert "LOOKBACK_DAYS" in msg
        assert "UPLOAD_CHUNK_MB" in msg
        assert "DEFAULT_FOLDER_KEY" in msg
        assert "LOCAL_TIMEZONE" in msg
        assert "MIN_RECORDING_SIZE_MB" in msg
        assert "WEBHOOK_PORT" in msg
        assert "GOOGLE_AUTH_MODE" in msg


def test_health_endpoint_and_checks_with_isolated_storage(tmp_path: Path, monkeypatch):
    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type":"service_account"}', encoding="utf-8")
    state_file = tmp_path / "processed.json"
    undo_file = tmp_path / "undo_history.json"
    state_file.write_text("{}", encoding="utf-8")
    undo_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_file)
    monkeypatch.setattr(config, "UNDO_FILE", undo_file)
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "za")
    monkeypatch.setattr(config, "ZOOM_CLIENT_ID", "zc")
    monkeypatch.setattr(config, "ZOOM_CLIENT_SECRET", "zs")
    monkeypatch.setattr(config, "ZOOM_USER_ID", "zu")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "tb")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-100123")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "42")
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "5c1e8b3a70d94f261a5c8e3b70d92f4681c5e3a790d4b2f618a5c3e970b4d2f8")
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G9": {"1": {"folder_id": "g9f1", "index_file_id": "g9i1"}},
            "G10": {"1": {"folder_id": "g10f1", "index_file_id": "g10i1"}},
        },
    )
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "service_account")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", sa_file)
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", False)
    monkeypatch.setattr(health_check, "_last_health_check_time", 0)
    monkeypatch.setattr(health_check, "_cached_health_checks", {})

    client = health_check.app.test_client()
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert root_resp.get_json()["service"] == "zoom-drive health check"
    assert root_resp.get_json()["livez_endpoint"] == "/livez"
    assert root_resp.get_json()["readyz_endpoint"] == "/readyz"

    # /livez and /readyz do NOT touch Zoom, Drive, or Telegram external APIs
    with patch.object(health_check, "check_zoom_api", side_effect=AssertionError("must not call live Zoom")), \
         patch.object(health_check, "check_google_api", side_effect=AssertionError("must not call live Drive")), \
         patch.object(health_check, "check_telegram_api", side_effect=AssertionError("must not call live Telegram")):
        live_resp = client.get("/livez")
        assert live_resp.status_code == 200
        assert live_resp.get_json()["status"] == "alive"

        ready_resp = client.get("/readyz")
        assert ready_resp.status_code == 200
        ready_json = ready_resp.get_json()
        assert ready_json["status"] == "ready"
        assert ready_json["checks"]["routing"]["status"] is True
        assert ready_json["checks"]["state"]["status"] is True

        # Webhook Flask app exposes /livez and /readyz too
        fake_bot = MagicMock()
        fake_bot.token = "tb"
        wh_client = bot_runtime._create_webhook_app(fake_bot).test_client()
        assert wh_client.get("/livez").status_code == 200
        assert wh_client.get("/readyz").status_code == 200

        # /readyz returns 503 while /livez stays 200 when mount missing, routing broken, or journal present
        with monkeypatch.context() as m:
            m.setattr(config, "REQUIRE_PERSISTENT_STORAGE", True)
            m.setattr(config.os.path, "ismount", lambda _p: False)
            m.setattr(config, "_read_linux_nonroot_mounts", lambda: {"/tmp": "tmpfs"})
            assert client.get("/livez").status_code == 200
            r_unmounted = client.get("/readyz")
            assert r_unmounted.status_code == 503
            assert r_unmounted.get_json()["status"] == "not_ready"
            assert wh_client.get("/readyz").status_code == 503

        with monkeypatch.context() as m:
            m.setattr(config, "PART_ROUTING", {"G9": {}, "G10": {}})
            assert client.get("/readyz").status_code == 503

        journal_file = state_file.parent / ".restore_tx_journal.json"
        journal_file.write_text('{"phase":"started"}', encoding="utf-8")
        assert client.get("/readyz").status_code == 503
        journal_file.unlink()

    # Healthy (200) when all checks pass
    with patch.object(health_check, "check_zoom_api", return_value=(True, "OK")), \
         patch.object(health_check, "check_google_api", return_value=(True, "OK")), \
         patch.object(health_check, "check_telegram_api", return_value=(True, "OK")):
        resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["checks"]["state"]["status"] is True
    assert data["checks"]["undo_ownership"]["status"] is True

    # Cached response stays 200 within 30s
    resp_cached = client.get("/health")
    assert resp_cached.status_code == 200

    # Degraded (503) when storage is unmounted with REQUIRE_PERSISTENT_STORAGE=True
    monkeypatch.setattr(health_check, "_last_health_check_time", 0)
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", True)
    monkeypatch.setattr(config.os.path, "ismount", lambda _p: False)
    with patch.object(health_check, "check_zoom_api", return_value=(True, "OK")), \
         patch.object(health_check, "check_google_api", return_value=(True, "OK")), \
         patch.object(health_check, "check_telegram_api", return_value=(True, "OK")):
        resp_deg = client.get("/health")
    assert resp_deg.status_code == 503
    deg_data = resp_deg.get_json()
    assert deg_data["status"] == "degraded"
    assert deg_data["checks"]["state"]["status"] is False


def test_health_check_api_and_credential_helpers(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "")
    assert health_check.check_zoom_credentials()[0] is False

    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "oauth")
    monkeypatch.setattr(config, "GOOGLE_OAUTH_CLIENT_FILE", tmp_path / "missing_client.json")
    monkeypatch.setattr(config, "GOOGLE_OAUTH_TOKEN_FILE", tmp_path / "missing_tok.json")
    monkeypatch.setattr(config, "FOLDERS", {"1": {"name": "G10", "code": "G10", "token_file": tmp_path / "missing_g10.json"}})
    assert health_check.check_google_credentials()[0] is False

    (tmp_path / "missing_g10.json").write_text("{}", encoding="utf-8")
    assert health_check.check_google_credentials()[0] is True

    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "invalid")
    assert health_check.check_google_credentials()[0] is False

    with patch("zoom_api.ZoomClient") as zoom_cls:
        zoom_cls.return_value._get_token.return_value = "tok"
        assert health_check.check_zoom_api() == (True, "OK")
        zoom_cls.return_value._get_token.side_effect = RuntimeError("no zoom")
        assert health_check.check_zoom_api()[0] is False

    with patch("drive_api.get_drive_service") as get_drv:
        get_drv.return_value.files.return_value.list.return_value.execute.return_value = {"files": []}
        assert health_check.check_google_api() == (True, "OK")
        get_drv.side_effect = RuntimeError("no drive")
        assert health_check.check_google_api()[0] is False

    with patch("requests.get", return_value=types.SimpleNamespace(status_code=200)):
        assert health_check.check_telegram_api() == (True, "OK")
    with patch("requests.get", return_value=types.SimpleNamespace(status_code=401)):
        assert health_check.check_telegram_api() == (False, "HTTP 401")
    with patch("requests.get", side_effect=OSError("down")):
        assert health_check.check_telegram_api()[0] is False


def test_bot_refuses_unsafe_startup_when_config_or_storage_invalid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "")
    assert bot_runtime.main(["--bot"]) == 1

    # Also test bot_mode refuses startup if storage check fails
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "processed.json")
    monkeypatch.setattr(config, "UNDO_FILE", tmp_path / "undo_history.json")
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", True)
    monkeypatch.setattr(config.os.path, "ismount", lambda _p: False)
    fake_bot = MagicMock()
    fake_bot.has_valid_authorization.return_value = True
    with patch.object(bot_runtime, "TelegramBot", return_value=fake_bot), \
         patch.object(bot_runtime.signal, "signal"):
        bot_runtime.bot_mode(dry_run=True)
    fake_bot.send_message.assert_called_once()
    assert "Storage verification failed" in fake_bot.send_message.call_args[0][0]
    fake_bot.listen_for_command.assert_not_called()


def test_hmac_secret_strength_enforcement(tmp_path: Path, monkeypatch):
    import secrets
    import undo_ownership

    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type":"service_account"}', encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "za")
    monkeypatch.setattr(config, "ZOOM_CLIENT_ID", "zc")
    monkeypatch.setattr(config, "ZOOM_CLIENT_SECRET", "zs")
    monkeypatch.setattr(config, "ZOOM_USER_ID", "zu")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "tb")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-100123")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "42")
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "service_account")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", sa_file)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G9": {"1": {"folder_id": "g9f1", "index_file_id": "g9i1"}},
            "G10": {"1": {"folder_id": "g10f1", "index_file_id": "g10i1"}},
        },
    )
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", False)
    monkeypatch.setenv("PORT", "8080")

    invalid_secrets = [
        "",                                          # Empty secret
        "   ",                                       # Whitespace-only secret
        "short",                                     # Very short secret
        "0123456789abcdef" * 2,                      # Too short (128 bits)
        "replace_with_a_long_random_secret",         # Known placeholder from env.example
        "replace_with_64_hex_char_random_secret",    # Known placeholder
        "0123456789abcdef" * 4,                      # Known sequential example
        bytes(range(32)).hex(),                      # Zero-based ascending byte sequence
        bytes(range(1, 33)).hex(),                   # Shifted ascending byte sequence (01..20)
        bytes((240 + i) % 256 for i in range(32)).hex(),  # Wrap-around ascending byte sequence
        bytes(range(250, 218, -1)).hex(),            # Shifted descending byte sequence
        bytes((10 + 3 * i) % 256 for i in range(32)).hex(),  # Constant-stride sequential bytes
        "00" * 32,                                   # Degenerate all-zero bytes
        "deadbeef" * 8,                              # Repetitive low-entropy hex pattern
        "g" * 64,                                    # Malformed encoding (non-hex)
        "a1b2c3d4" * 8 + "e",                        # Malformed encoding (odd hex length)
        f"example_{secrets.token_hex(28)}",          # Placeholder substring mixed into secret
        f" {secrets.token_hex(32)} ",                # Surrounding whitespace
    ]

    for bad_secret in invalid_secrets:
        monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", bad_secret)
        ok, key_bytes, _ = config.validate_undo_ownership_hmac_secret(bad_secret)
        assert ok is False, f"Weak/malformed secret unexpectedly accepted: {bad_secret!r}"
        assert key_bytes is None
        with pytest.raises(ValueError, match="UNDO_OWNERSHIP_HMAC_SECRET"):
            config.validate_config(need_google=True)
        assert health_check.check_undo_ownership_secret()[0] is False
        assert undo_ownership.create_ownership_proof(
            file_id="VID",
            operation_id="op1",
            destination_folder_id="f1",
            created_at="2026-12-06T00:00:00+00:00",
        ) is None

    valid_secret = secrets.token_hex(32)
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", valid_secret)
    ok, key_bytes, msg = config.validate_undo_ownership_hmac_secret(valid_secret)
    assert ok is True and msg == "OK"
    assert isinstance(key_bytes, bytes) and len(key_bytes) == 32
    config.validate_config(need_google=True)
    assert health_check.check_undo_ownership_secret() == (True, "OK")
    proof = undo_ownership.create_ownership_proof(
        file_id="VID",
        operation_id="op1",
        destination_folder_id="f1",
        created_at="2026-12-06T00:00:00+00:00",
    )
    assert proof is not None and isinstance(proof.get("hmac"), str)


def test_linux_mountinfo_detection_and_single_instance_lock(tmp_path: Path, monkeypatch):
    from utils import SingleInstanceError, single_instance_lock

    # Linux /proc/self/mountinfo handling: tmpfs rejected, real non-root mount accepted (including nested subdir)
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.setattr(config.os.path, "ismount", lambda _p: False)
    monkeypatch.setattr(config, "_read_linux_nonroot_mounts", lambda: {str(tmp_path.resolve()): "tmpfs"})
    ok_tmpfs, msg_tmpfs = config.verify_persistent_storage(nested, require_mount=True)
    assert ok_tmpfs is False
    assert "tmpfs" in msg_tmpfs

    monkeypatch.setattr(config, "_read_linux_nonroot_mounts", lambda: {str(tmp_path.resolve()): "ext4"})
    ok_ext4, _ = config.verify_persistent_storage(nested, require_mount=True)
    assert ok_ext4 is True

    # Single-process instance lock blocks second simultaneous owner on DATA_DIR and releases on exit
    with single_instance_lock(tmp_path):
        with pytest.raises(SingleInstanceError):
            with single_instance_lock(tmp_path):
                pass
    # After exit, lock can be acquired again cleanly
    with single_instance_lock(tmp_path):
        pass


def test_ci_workflow_enforces_blocking_release_gates_and_operator_docs():
    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "|| true" not in ci_text
    assert "--exit-zero" not in ci_text
    assert "exit 0" not in ci_text
    ci_cfg = yaml.safe_load(ci_text)
    jobs = ci_cfg["jobs"]
    assert {"test", "security-scan", "docker-verify"} <= set(jobs.keys())
    test_steps = "\n".join(str(s.get("run", "")) for s in jobs["test"]["steps"])
    sec_steps = "\n".join(str(s.get("run", "")) for s in jobs["security-scan"]["steps"])
    docker_steps = "\n".join(str(s.get("run", "")) for s in jobs["docker-verify"]["steps"])
    assert "compileall" in test_steps
    assert "pytest tests/" in test_steps
    assert "pylint" in test_steps
    assert "prepare_botkeep_deploy.py" in test_steps
    assert "bandit" in sec_steps
    assert "pip-audit -r requirements.txt" in sec_steps
    assert "docker build -t zoom-drive:ci" in docker_steps
    assert "docker run --rm -i" in docker_steps
    assert "docker exec -i" in docker_steps
    assert "own_pid = str(os.getpid())" in docker_steps
    assert "pid == own_pid" in docker_steps
    assert "p.read_text" not in docker_steps
    assert "/livez" in docker_steps
    assert "/readyz" in docker_steps
    assert "REQUIRE_PERSISTENT_STORAGE=true" in docker_steps

    guide = (ROOT / "OPERATOR_GUIDE.md").read_text(encoding="utf-8")
    for required_topic in (
        "UNDO_OWNERSHIP_HMAC_SECRET",
        "secrets.token_hex(32)",
        "TELEGRAM_AUTHORIZED_USER_IDS",
        "PART_ROUTING_JSON",
        "needs_revalidation",
        "zoom_drive_owner",
        "zoom_drive_op_id",
        "zoom_drive_dest_id",
        "/readyz",
        "/livez",
        "render.yaml",
        "botkeep_deploy.zip",
    ):
        assert required_topic in guide
