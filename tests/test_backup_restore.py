"""Offline regression tests for validated, crash-safe transactional backup restore."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
import struct
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backup_restore
import bot_runtime
import config
import health_check
import undo_admin
from backup_restore import (
    EXPECTED_MANIFEST_FILENAME,
    EXPECTED_STATE_FILENAME,
    EXPECTED_UNDO_FILENAME,
    RestoreOutcome,
    create_backup_archive_bytes,
    recover_incomplete_restore,
    restore_backup_archive,
)
from state import StateStore
from undo_ownership import create_backup_manifest
from undo_store import UndoStore

_TEST_HMAC_SECRET = "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef"


@pytest.fixture(autouse=True)
def _default_backup_hmac(monkeypatch):
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", _TEST_HMAC_SECRET)


def _make_signed_zip(
    state_bytes: bytes,
    undo_bytes: bytes,
    *,
    secret: str = _TEST_HMAC_SECRET,
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    manifest = create_backup_manifest(
        state_sha256=hashlib.sha256(state_bytes).hexdigest(),
        undo_sha256=hashlib.sha256(undo_bytes).hexdigest(),
        created_at=datetime.now(timezone.utc).isoformat(),
        secret=secret,
    )
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    return _make_zip(
        [
            (EXPECTED_STATE_FILENAME, state_bytes),
            (EXPECTED_UNDO_FILENAME, undo_bytes),
            (EXPECTED_MANIFEST_FILENAME, manifest_bytes),
        ],
        compress_type=compress_type,
    )


class _SimulatedCrash(BaseException):
    """Simulates abrupt process termination without running normal exception rollback."""


def _make_zip(entries: list[tuple[str, bytes]], *, compress_type: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compress_type) as zipf:
        for name, data in entries:
            zipf.writestr(name, data)
    return buf.getvalue()


def _valid_state_bytes() -> bytes:
    return json.dumps({
        "rec-new": {
            "status": "uploaded",
            "at": "2026-12-05T10:00:00+00:00",
            "topic": "G10 Algebra",
            "_expected_grades": ["G10"],
            "_destinations": {
                "G10:P1": {
                    "status": "verified",
                    "at": "2026-12-05T10:00:00+00:00",
                    "session_number": 4,
                    "part_number": 1,
                    "drive_file_id": "DRV_NEW",
                    "video_owned": True,
                }
            },
        }
    }).encode("utf-8")


def _valid_undo_bytes() -> bytes:
    return json.dumps([
        {
            "id": "u-new-1",
            "at": "2026-12-05T10:00:00+00:00",
            "undone": False,
            "rec_key": "rec-new",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "grade": "G10",
            "part_number": 1,
            "session": 4,
            "video_name": "GMT20261205_G10_S4.mp4",
            "video_id": "DRV_NEW",
            "video_uploaded": True,
            "video_owned": True,
            "docx_id": None,
            "docx_name": None,
            "docx_updated": False,
            "original_cell_xml": [],
        }
    ]).encode("utf-8")


def _seed_live_state(tmp_path: Path) -> tuple[Path, Path, bytes, bytes]:
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    orig_state = json.dumps({
        "rec-orig": {"status": "uploaded", "at": "2026-12-01T08:00:00+00:00", "topic": "Original"}
    }).encode("utf-8")
    orig_undo = json.dumps([
        {
            "id": "u-orig-1",
            "at": "2026-12-01T08:00:00+00:00",
            "undone": False,
            "rec_key": "rec-orig",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "session": 1,
            "video_name": "GMT20261201_G10_S1.mp4",
            "video_id": "DRV_ORIG",
        }
    ]).encode("utf-8")
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)
    return state_path, undo_path, orig_state, orig_undo


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.docs: list[tuple[bytes, str]] = []
        self.downloads: dict[str, bytes | None] = {}

    def send_message(self, text: str, reply_markup=None) -> int:
        self.sent.append((text, reply_markup))
        return len(self.sent)

    def send_document(self, data: bytes, filename: str) -> int:
        self.docs.append((data, filename))
        return len(self.docs)

    def get_document_file(self, file_id: str) -> bytes | None:
        return self.downloads.get(file_id)


def test_valid_complete_archive_restores_both_files(tmp_path: Path):
    state_path, undo_path, _, _ = _seed_live_state(tmp_path)
    new_state = _valid_state_bytes()
    new_undo = _valid_undo_bytes()
    archive = _make_signed_zip(new_state, new_undo)

    res = restore_backup_archive(archive, state_path, undo_path, filename="valid.zip")
    assert res.ok is True
    assert res.outcome == RestoreOutcome.SUCCESS
    assert res.restored_files == (EXPECTED_STATE_FILENAME, EXPECTED_UNDO_FILENAME)
    assert undo_path.read_bytes() == new_undo
    restored_store = StateStore(state_path)
    assert restored_store.get("rec-new")["status"] == "needs_revalidation"
    assert restored_store.get_destination("rec-new", "G10:P1")["status"] == "needs_revalidation"
    assert restored_store.get_destination("rec-new", "G10:P1")["drive_file_id"] == "DRV_NEW"
    assert restored_store.should_hide("rec-new") is False
    assert UndoStore(undo_path).get("u-new-1")["video_id"] == "DRV_NEW"
    assert not (tmp_path / ".restore_tx_journal.json").exists()
    assert not (tmp_path / ".restore_tx").exists()


def test_empty_zip_is_rejected_and_live_files_unchanged(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    empty_zip = _make_zip([])
    for payload in (b"", empty_zip):
        res = restore_backup_archive(payload, state_path, undo_path, filename="empty.zip")
        assert res.ok is False
        assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo

    bot = _FakeBot()
    with patch.object(config, "STATE_FILE", state_path), patch.object(config, "UNDO_FILE", undo_path):
        bot.downloads["empty-doc"] = empty_zip
        undo_admin._handle_restore_from_telegram(bot, "empty-doc", "empty.zip")
    assert len(bot.sent) == 1
    assert "Restore rejected" in bot.sent[0][0]
    assert "Restore complete" not in bot.sent[0][0]
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_missing_processed_json_is_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_zip([(EXPECTED_UNDO_FILENAME, _valid_undo_bytes())])
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert "processed.json" in res.detail
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_missing_undo_history_json_is_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_zip([(EXPECTED_STATE_FILENAME, _valid_state_bytes())])
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert "undo_history.json" in res.detail
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_unexpected_directory_and_encrypted_entries_are_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)

    # Unexpected extra file
    extra = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
        ("extra.txt", b"unexpected"),
    ])
    assert restore_backup_archive(extra, state_path, undo_path).outcome == RestoreOutcome.INVALID_ARCHIVE

    # Directory entry where state file is expected
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("processed.json/", b"")
        zf.writestr(EXPECTED_UNDO_FILENAME, _valid_undo_bytes())
    assert restore_backup_archive(buf.getvalue(), state_path, undo_path).outcome == RestoreOutcome.INVALID_ARCHIVE

    # Encrypted flag set in ZIP central/local headers
    plain_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])
    # Set general purpose bit 0 (encrypted) in local file header (offset 6) and central directory header
    enc_bytes = bytearray(plain_zip)
    enc_bytes[6] |= 0x1
    cd_offset = enc_bytes.index(b"PK\x01\x02")
    enc_bytes[cd_offset + 8] |= 0x1
    with zipfile.ZipFile(io.BytesIO(bytes(enc_bytes)), "r") as check_zf:
        assert check_zf.getinfo(EXPECTED_STATE_FILENAME).flag_bits & 0x1
    assert restore_backup_archive(bytes(enc_bytes), state_path, undo_path).outcome == RestoreOutcome.INVALID_ARCHIVE

    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_invalid_json_in_either_file_is_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)

    bad_state_json = _make_zip([
        (EXPECTED_STATE_FILENAME, b"{not valid json"),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])
    bad_undo_json = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, b"[not valid json"),
    ])
    non_utf8 = _make_zip([
        (EXPECTED_STATE_FILENAME, b"\xff\xfe\x00"),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])
    nan_json = _make_zip([
        (EXPECTED_STATE_FILENAME, b'{"rec1": {"status": "uploaded", "x": NaN}}'),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])

    for archive in (bad_state_json, bad_undo_json, non_utf8, nan_json):
        res = restore_backup_archive(archive, state_path, undo_path)
        assert res.ok is False
        assert res.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo


@pytest.mark.parametrize(
    ("state_obj", "undo_obj"),
    [
        ([], []),  # processed.json must be dict
        ({"": {"status": "uploaded"}}, []),  # empty key
        ({"rec": "not-a-dict"}, []),  # non-dict record
        ({"rec": {}}, []),  # missing status/_destinations/_expected_grades
        ({"rec": {"status": "bogus_status"}}, []),  # unknown status
        ({"rec": {"status": "uploaded", "at": "not-iso-time"}}, []),  # invalid timestamp
        ({"rec": {"status": "uploaded", "_expected_grades": [123]}}, []),  # bad grade list
        ({"rec": {"_destinations": {"G10:P1": {"status": "verified", "session_number": "1"}}}}, []),
        ({}, {"not": "a list"}),  # undo_history.json must be list
        ({}, ["not-a-dict"]),  # non-dict undo entry
        ({}, [{"rec_key": "r1"}]),  # missing id
        ({}, [{"id": "only-id"}]),  # missing required undo metadata
        ({}, [{"id": "dup", "rec_key": "a"}, {"id": "dup", "rec_key": "b"}]),  # duplicate id
        ({}, [{"id": "u1", "rec_key": "a", "undone": "false"}]),  # bad bool type
        ({}, [{"id": "u1", "rec_key": "a", "session": "5"}]),  # bad session type
        ({}, [{"id": "u1", "rec_key": "a", "video_owned": "yes"}]),  # bad bool type
        ({}, [{"id": "u1", "rec_key": "a", "original_cell_xml": [123]}]),  # bad xml list
    ],
)
def test_valid_json_with_invalid_schema_is_rejected(tmp_path: Path, state_obj, undo_obj):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps(state_obj).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, json.dumps(undo_obj).encode("utf-8")),
    ])
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_unsupported_backup_version_returns_distinct_outcome(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)

    wrapped_state = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps({"backup_version": 2, "records": {}}).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    record_v2 = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps({"r1": {"status": "uploaded", "schema_version": 2}}).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    wrapped_undo = _make_zip([
        (EXPECTED_STATE_FILENAME, b"{}"),
        (EXPECTED_UNDO_FILENAME, json.dumps({"version": 2, "entries": []}).encode("utf-8")),
    ])

    for archive in (wrapped_state, record_v2, wrapped_undo):
        res = restore_backup_archive(archive, state_path, undo_path)
        assert res.ok is False
        assert res.outcome == RestoreOutcome.UNSUPPORTED_BACKUP_VERSION
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo


def test_duplicate_zip_entries_are_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    dup_archive = _make_zip([
        (EXPECTED_STATE_FILENAME, b"{}"),
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])
    res = restore_backup_archive(dup_archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert "duplicate" in res.detail.lower()
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_path_traversal_and_absolute_path_entries_are_rejected(tmp_path: Path):
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(live_dir)
    outside_target = tmp_path / "escaped.json"

    traversal_names = [
        "../escaped.json",
        "../../processed.json",
        "sub/../processed.json",
        "..\\escaped.json",
        "subdir/processed.json",
    ]
    absolute_names = [
        "/processed.json",
        "/etc/passwd",
        "\\processed.json",
        "C:\\processed.json",
    ]
    for bad_name in traversal_names + absolute_names:
        archive = _make_zip([
            (bad_name, b'{"pwned": {"status": "uploaded"}}'),
            (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
            (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
        ])
        res = restore_backup_archive(archive, state_path, undo_path)
        assert res.ok is False
        assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
        assert not outside_target.exists()
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo


def test_oversized_compressed_and_expanded_content_are_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)

    # 1. Compressed size limit exceeded
    normal_archive = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])
    res = restore_backup_archive(
        normal_archive,
        state_path,
        undo_path,
        max_archive_bytes=len(normal_archive) - 1,
    )
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE

    # 2. Expanded entry size exceeded (highly compressible zip-bomb-like payload)
    huge_payload = json.dumps({"big": {"status": "uploaded", "topic": "A" * 50000}}).encode("utf-8")
    bomb_archive = _make_zip([
        (EXPECTED_STATE_FILENAME, huge_payload),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    assert len(bomb_archive) < 2000
    res = restore_backup_archive(
        bomb_archive,
        state_path,
        undo_path,
        max_archive_bytes=1024 * 1024,
        max_entry_bytes=4096,
        max_total_bytes=8192,
    )
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE

    # 3. Spoofed ZipInfo header file_size (header claims 10 bytes, stream yields > max_entry_bytes)
    spoofed = bytearray(bomb_archive)
    # Replace exact header file_size occurrences (50000 -> 10) for local & central headers
    old_size = struct.pack("<I", len(huge_payload))
    new_size = struct.pack("<I", 10)
    assert old_size in spoofed
    spoofed = bytes(spoofed).replace(old_size, new_size)
    res = restore_backup_archive(
        spoofed,
        state_path,
        undo_path,
        max_archive_bytes=1024 * 1024,
        max_entry_bytes=4096,
        max_total_bytes=8192,
    )
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_corrupt_zip_and_crc_failure_are_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    valid = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])

    # Truncated / corrupt zip
    for bad in (b"PK\x03\x04corrupt", valid[:-12]):
        res = restore_backup_archive(bad, state_path, undo_path)
        assert res.ok is False
        assert res.outcome == RestoreOutcome.INVALID_ARCHIVE

    # CRC mismatch on stored entry
    stored = _make_zip(
        [(EXPECTED_STATE_FILENAME, _valid_state_bytes()), (EXPECTED_UNDO_FILENAME, _valid_undo_bytes())],
        compress_type=zipfile.ZIP_STORED,
    )
    with zipfile.ZipFile(io.BytesIO(stored), "r") as zf:
        crc_bytes = struct.pack("<I", zf.getinfo(EXPECTED_STATE_FILENAME).CRC)
    bad_crc_bytes = struct.pack("<I", zf.getinfo(EXPECTED_STATE_FILENAME).CRC ^ 0x1)
    tampered = stored.replace(crc_bytes, bad_crc_bytes)
    res = restore_backup_archive(tampered, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_failure_during_first_replacement_rolls_back_cleanly(tmp_path: Path, monkeypatch):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_signed_zip(_valid_state_bytes(), _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file
    failed_once = False

    def fail_on_state_replace(src: Path, dst: Path) -> None:
        nonlocal failed_once
        if dst == state_path and not failed_once:
            failed_once = True
            raise OSError("disk full during first replacement")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", fail_on_state_replace)
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.ROLLED_BACK
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo
    assert not (tmp_path / ".restore_tx_journal.json").exists()
    assert not (tmp_path / ".restore_tx").exists()


def test_failure_during_second_replacement_rolls_back_both_files(tmp_path: Path, monkeypatch):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_signed_zip(_valid_state_bytes(), _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file
    failed_once = False

    def fail_first_undo_replace(src: Path, dst: Path) -> None:
        nonlocal failed_once
        if dst == undo_path and not failed_once:
            failed_once = True
            raise OSError("I/O error during second replacement")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", fail_first_undo_replace)
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.ROLLED_BACK
    # Crucially, state_path (which was replaced first) must be rolled back to orig_state!
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo
    assert not (tmp_path / ".restore_tx_journal.json").exists()
    assert not (tmp_path / ".restore_tx").exists()


def test_rollback_deletes_new_file_when_original_did_not_exist(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    archive = _make_signed_zip(_valid_state_bytes(), _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file

    def fail_undo_replace(src: Path, dst: Path) -> None:
        if dst == undo_path:
            raise OSError("failed on second file")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", fail_undo_replace)
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is False
    assert res.outcome == RestoreOutcome.ROLLED_BACK
    assert not state_path.exists()
    assert not undo_path.exists()


def test_simulated_interruption_after_first_replacement_recovers_on_startup(tmp_path: Path, monkeypatch):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    new_state = _valid_state_bytes()
    archive = _make_signed_zip(new_state, _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file

    def crash_on_second_replace(src: Path, dst: Path) -> None:
        if dst == undo_path:
            raise _SimulatedCrash("process killed between replacements")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", crash_on_second_replace)
    with pytest.raises(_SimulatedCrash):
        restore_backup_archive(archive, state_path, undo_path)

    # Mid-transaction state on disk: state_path was mutated (with revalidation status), undo_path is old, journal exists.
    assert StateStore(state_path).get("rec-new")["status"] == "needs_revalidation"
    assert undo_path.read_bytes() == orig_undo
    assert (tmp_path / ".restore_tx_journal.json").exists()

    # Health check must detect unrecovered journal before recovery.
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    healthy, msg = health_check.check_state_files()
    assert healthy is False
    assert "recovery" in msg.lower()

    # Subsequent restore before recovery must refuse rather than clobber rollback data.
    blocked = restore_backup_archive(archive, state_path, undo_path)
    assert blocked.ok is False
    assert blocked.outcome == RestoreOutcome.RECOVERY_REQUIRED

    # Restore normal replace and run startup recovery.
    monkeypatch.setattr(backup_restore, "_atomic_replace_file", real_replace)
    recovery = recover_incomplete_restore(state_path, undo_path)
    assert recovery.ok is True
    assert recovery.outcome == RestoreOutcome.RECOVERY_REQUIRED
    assert recovery.recovered_action == "rolled_back"
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo
    assert not (tmp_path / ".restore_tx_journal.json").exists()
    assert not (tmp_path / ".restore_tx").exists()

    healthy_after, _ = health_check.check_state_files()
    assert healthy_after is True


def test_bot_mode_startup_runs_recovery_before_accepting_commands(tmp_path: Path, monkeypatch):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_signed_zip(_valid_state_bytes(), _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file

    def crash_on_second_replace(src: Path, dst: Path) -> None:
        if dst == undo_path:
            raise _SimulatedCrash("simulated crash")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", crash_on_second_replace)
    with pytest.raises(_SimulatedCrash):
        restore_backup_archive(archive, state_path, undo_path)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", real_replace)
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "dummy")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "42")
    monkeypatch.setattr(config, "TELEGRAM_USE_WEBHOOK", False)
    monkeypatch.setattr(config, "SCHEDULED_RUN_TIME", "")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("ENABLE_HEALTH_CHECK", raising=False)

    fake_bot = _FakeBot()
    fake_bot.has_valid_authorization = lambda: True

    def stop_on_listen():
        # Verify recovery already completed before accepting any command!
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo
        assert not (tmp_path / ".restore_tx_journal.json").exists()
        raise KeyboardInterrupt()

    fake_bot.listen_for_command = stop_on_listen

    with patch.object(bot_runtime, "TelegramBot", return_value=fake_bot), \
         patch.object(bot_runtime.signal, "signal"):
        bot_runtime.bot_mode(dry_run=True)

    assert any("Startup recovery completed" in text for text, _ in fake_bot.sent)


def test_backup_and_restore_round_trip_via_handlers(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    bot = _FakeBot()

    with patch.object(config, "STATE_FILE", state_path), patch.object(config, "UNDO_FILE", undo_path):
        undo_admin._handle_backup(bot)
        assert len(bot.docs) == 1
        backup_bytes, backup_name = bot.docs[0]

        # Mutate live files, then restore from the generated backup archive.
        state_path.write_text("{}", encoding="utf-8")
        undo_path.write_text("[]", encoding="utf-8")

        result = undo_admin._handle_restore(bot, backup_bytes, backup_name)
        assert result.ok is True
        assert result.outcome == RestoreOutcome.SUCCESS
        assert StateStore(state_path).get("rec-orig")["status"] == "manual_reconciliation"
        assert StateStore(state_path).should_hide("rec-orig") is False
        assert undo_path.read_bytes() == orig_undo
        assert "Restore complete" in bot.sent[-1][0]


def test_create_backup_archive_includes_both_files_when_missing(tmp_path: Path):
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    archive = create_backup_archive_bytes(state_path, undo_path)
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is True
    assert res.outcome == RestoreOutcome.SUCCESS
    assert json.loads(state_path.read_text(encoding="utf-8")) == {}
    assert json.loads(undo_path.read_text(encoding="utf-8")) == []


def test_post_commit_interruption_finalizes_cleanup_without_rolling_back(tmp_path: Path, monkeypatch):
    state_path, undo_path, _, _ = _seed_live_state(tmp_path)
    new_state = _valid_state_bytes()
    new_undo = _valid_undo_bytes()
    archive = _make_signed_zip(new_state, new_undo)

    def crash_on_cleanup(_state_path, _undo_path, _tx_dir=None):
        raise _SimulatedCrash("process killed after commit before cleanup")

    monkeypatch.setattr(backup_restore, "_cleanup_temp_artifacts", crash_on_cleanup)
    with pytest.raises(_SimulatedCrash):
        restore_backup_archive(archive, state_path, undo_path)

    # Restore real cleanup and verify startup recovery finalizes without rolling back committed data.
    monkeypatch.undo()
    recovery = recover_incomplete_restore(state_path, undo_path)
    assert recovery.ok is True
    assert recovery.outcome == RestoreOutcome.RECOVERY_REQUIRED
    assert recovery.recovered_action == "finalized_commit"
    assert StateStore(state_path).get("rec-new")["status"] == "needs_revalidation"
    assert StateStore(state_path).should_hide("rec-new") is False
    assert undo_path.read_bytes() == new_undo
    assert not (tmp_path / ".restore_tx_journal.json").exists()
    assert not (tmp_path / ".restore_tx").exists()


def test_unsupported_compression_and_symlink_entries_are_rejected(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)

    # Unsupported compression method (BZIP2)
    bzip_archive = _make_zip(
        [(EXPECTED_STATE_FILENAME, _valid_state_bytes()), (EXPECTED_UNDO_FILENAME, _valid_undo_bytes())],
        compress_type=zipfile.ZIP_BZIP2,
    )
    res_bzip = restore_backup_archive(bzip_archive, state_path, undo_path)
    assert res_bzip.ok is False
    assert res_bzip.outcome == RestoreOutcome.INVALID_ARCHIVE

    # Unix symlink external_attr
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo(EXPECTED_STATE_FILENAME)
        zi.create_system = 3
        zi.external_attr = (0o120777) << 16
        zf.writestr(zi, b"/etc/passwd")
        zf.writestr(EXPECTED_UNDO_FILENAME, _valid_undo_bytes())
    res_sym = restore_backup_archive(buf.getvalue(), state_path, undo_path)
    assert res_sym.ok is False
    assert res_sym.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_cli_main_runs_startup_recovery_before_pipeline(tmp_path: Path, monkeypatch):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    archive = _make_signed_zip(_valid_state_bytes(), _valid_undo_bytes())

    real_replace = backup_restore._atomic_replace_file

    def crash_on_second(src: Path, dst: Path) -> None:
        if dst == undo_path:
            raise _SimulatedCrash("cli simulated crash")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", crash_on_second)
    with pytest.raises(_SimulatedCrash):
        restore_backup_archive(archive, state_path, undo_path)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", real_replace)
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    monkeypatch.setattr(config, "validate_config", lambda need_google=True: None)

    def fake_run_pipeline(*_args, **_kwargs):
        # State must already be recovered before pipeline executes.
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo
        assert not (tmp_path / ".restore_tx_journal.json").exists()
        return (0, 0, 0)

    with patch.object(bot_runtime, "TelegramBot", return_value=_FakeBot()), \
         patch.object(bot_runtime, "run_pipeline", side_effect=fake_run_pipeline), \
         patch.object(bot_runtime.signal, "signal"):
        rc = bot_runtime.main(["--days", "1", "--dry-run"])
    assert rc == 0


def test_restore_strips_unauthenticated_drive_action_status_and_invalid_docx_proof(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        config,
        "UNDO_OWNERSHIP_HMAC_SECRET",
        "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef",
    )
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"

    craft_undo = [
        {
            "id": "forged-status-entry",
            "at": "2026-12-06T01:00:00+00:00",
            "undone": False,
            "rec_key": "rec-forged",
            "video_id": "VID_1",
            "destination_folder_id": "g10-p1",
            "operation_id": "op-1",
            "drive_action_status": "permanently_deleted",
            "drive_action_at": "2026-12-06T01:05:00+00:00",
            "docx_updated": True,
            "docx_id": "ARBITRARY_DOCX",
            "docx_name": "Forged.docx",
            "link": "https://example.invalid/vid",
            "original_cell_xml": ["<w:p/>"],
            "docx_undo_proof": {"schema_version": 1, "purpose": "zoom_drive_docx_undo_v1", "hmac": "0" * 64},
        }
    ]
    archive = _make_signed_zip(
        json.dumps({"rec-forged": {"status": "uploaded"}}).encode("utf-8"),
        json.dumps(craft_undo).encode("utf-8"),
    )
    res = restore_backup_archive(archive, state_path, undo_path)
    assert res.ok is True

    restored = json.loads(undo_path.read_text(encoding="utf-8"))
    assert len(restored) == 1
    entry = restored[0]
    # Unauthenticated action state must be wiped during restoration.
    assert "drive_action_status" not in entry
    assert "drive_action_at" not in entry
    assert "drive_action_receipt" not in entry
    # Invalid docx proof is stripped while historical display fields stay readable.
    assert "docx_undo_proof" not in entry
    assert entry["docx_name"] == "Forged.docx"
    assert entry["docx_updated"] is True

    # Unsupported arbitrary drive_action_status string must be rejected by schema validation.
    bad_status_archive = _make_zip([
        (EXPECTED_STATE_FILENAME, _valid_state_bytes()),
        (EXPECTED_UNDO_FILENAME, json.dumps([{
            "id": "bad-status",
            "rec_key": "rec-bad",
            "drive_action_status": "not_a_real_status",
        }]).encode("utf-8")),
    ])
    bad_res = restore_backup_archive(bad_status_archive, tmp_path / "p2.json", tmp_path / "u2.json")
    assert bad_res.ok is False
    assert bad_res.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE


def test_signed_backup_manifest_verification_and_tamper_rejection(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    valid_state = _valid_state_bytes()
    valid_undo = _valid_undo_bytes()
    valid_zip = _make_signed_zip(valid_state, valid_undo)

    # 1. Valid signed backup accepted (and terminal processing statuses forced into needs_revalidation)
    res_ok = restore_backup_archive(valid_zip, state_path, undo_path)
    assert res_ok.ok is True
    restored = StateStore(state_path)
    assert restored.get("rec-new")["status"] == "needs_revalidation"
    assert restored.get_destination("rec-new", "G10:P1")["status"] == "needs_revalidation"
    assert restored.should_hide("rec-new") is False
    assert undo_path.read_bytes() == valid_undo

    # Re-seed live state to detect any mutation from rejected archives
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)

    with zipfile.ZipFile(io.BytesIO(valid_zip), "r") as zf:
        valid_manifest_bytes = zf.read(EXPECTED_MANIFEST_FILENAME)

    # 2. Modified processed.json after signing -> Rejected
    mod_state = json.dumps({"rec-tampered": {"status": "uploaded"}}).encode("utf-8")
    tampered_state_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, mod_state),
        (EXPECTED_UNDO_FILENAME, valid_undo),
        (EXPECTED_MANIFEST_FILENAME, valid_manifest_bytes),
    ])
    res_mod_state = restore_backup_archive(tampered_state_zip, state_path, undo_path)
    assert res_mod_state.ok is False
    assert res_mod_state.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE
    assert "processed.json" in res_mod_state.detail

    # 3. Modified undo_history.json after signing -> Rejected
    mod_undo = json.dumps([{"id": "u-tampered", "rec_key": "rec-new", "undone": False}]).encode("utf-8")
    tampered_undo_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, valid_state),
        (EXPECTED_UNDO_FILENAME, mod_undo),
        (EXPECTED_MANIFEST_FILENAME, valid_manifest_bytes),
    ])
    res_mod_undo = restore_backup_archive(tampered_undo_zip, state_path, undo_path)
    assert res_mod_undo.ok is False
    assert res_mod_undo.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE
    assert "undo_history.json" in res_mod_undo.detail

    # 4. Tampered manifest signature / unsupported format version -> Rejected
    manifest_obj = json.loads(valid_manifest_bytes.decode("utf-8"))
    bad_sig_manifest = json.dumps({**manifest_obj, "hmac": "0" * 64}).encode("utf-8")
    bad_sig_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, valid_state),
        (EXPECTED_UNDO_FILENAME, valid_undo),
        (EXPECTED_MANIFEST_FILENAME, bad_sig_manifest),
    ])
    assert restore_backup_archive(bad_sig_zip, state_path, undo_path).ok is False

    bad_ver_manifest = json.dumps({**manifest_obj, "backup_format_version": 99}).encode("utf-8")
    bad_ver_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, valid_state),
        (EXPECTED_UNDO_FILENAME, valid_undo),
        (EXPECTED_MANIFEST_FILENAME, bad_ver_manifest),
    ])
    assert restore_backup_archive(bad_ver_zip, state_path, undo_path).outcome == RestoreOutcome.UNSUPPORTED_BACKUP_VERSION

    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo


def test_missing_manifest_rejected_by_default_and_legacy_downgrades_terminal_states(tmp_path: Path):
    state_path, undo_path, orig_state, orig_undo = _seed_live_state(tmp_path)
    unsigned_state = {
        "rec-hide-attempt": {
            "status": "uploaded",
            "_expected_grades": ["G10"],
            "_destinations": {
                "G10:P1": {
                    "status": "verified",
                    "session_number": 1,
                    "part_number": 1,
                    "drive_file_id": "DRV_LEGACY",
                }
            },
        },
        "rec-skip-attempt": {"status": "skipped"},
    }
    unsigned_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps(unsigned_state).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, _valid_undo_bytes()),
    ])

    # Missing manifest must be rejected under default policy
    res_default = restore_backup_archive(unsigned_zip, state_path, undo_path)
    assert res_default.ok is False
    assert res_default.outcome == RestoreOutcome.INVALID_ARCHIVE
    assert "backup_manifest.json" in res_default.detail
    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo

    # Legacy unsigned handling downgrades all terminal/hiding statuses to 'needs_revalidation'
    res_legacy = restore_backup_archive(unsigned_zip, state_path, undo_path, allow_legacy_unsigned=True)
    assert res_legacy.ok is True
    store = StateStore(state_path)
    assert store.get("rec-hide-attempt")["status"] == "needs_revalidation"
    assert store.get_destination("rec-hide-attempt", "G10:P1")["status"] == "needs_revalidation"
    assert store.get("rec-skip-attempt")["status"] == "needs_revalidation"
    assert store.should_hide("rec-hide-attempt") is False
    assert store.should_hide("rec-skip-attempt") is False
