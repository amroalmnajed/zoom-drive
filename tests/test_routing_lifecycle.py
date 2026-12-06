"""Offline regression tests for Grade/Part routing, destination state, and Undo safety."""
from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from models import ZoomError
from routing import (
    RoutingConfigurationError,
    part_for_session,
    resolve_destination,
    next_session_for_grade,
    retry_session_for_grade,
)
from state import StateStore
from undo_ownership import build_drive_app_properties, create_ownership_proof
from undo_store import UndoStore
import upload_lifecycle
import undo_admin
import standard_upload


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))
        return len(self.sent)


class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self, **_kwargs):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class ListingDrive:
    def __init__(self, pages=None, error=None):
        self.pages = pages or {}
        self.error = error
        self.calls = []

    def files(self):
        return self

    def list(self, **kwargs):
        self.calls.append(kwargs)
        folder_id = kwargs["q"].split("'")[1]
        token = kwargs.get("pageToken")
        key = (folder_id, token)

        def result():
            if self.error:
                raise self.error
            return self.pages.get(key, {"files": []})

        return FakeRequest(result())


class FakeDrive:
    def __init__(self, metadata=None):
        self.metadata = metadata or {}
        self.update_calls = []
        self.delete_calls = []

    def files(self):
        return self

    def get(self, fileId, **_kwargs):
        return FakeRequest(self.metadata.get(fileId, {
            "id": fileId,
            "name": "GMT20261205_G10_S1.mp4",
            "size": 100,
            "webViewLink": "https://drive.google.com/file/d/NEW/view",
            "trashed": False,
            "parents": ["g10-p1"],
        }))

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return FakeRequest({})

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        return FakeRequest({})

class TestUndoStoreIdempotency(unittest.TestCase):
    def test_retry_reuses_active_entry_but_new_cycle_gets_new_id(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UndoStore(Path(directory) / "undo.json")
            first = store.add({"idempotency_key": "rec:G9:P1:FILE1", "video_id": "FILE1"})
            retry = store.add({"idempotency_key": "rec:G9:P1:FILE1", "video_id": "FILE1", "docx_updated": True})
            self.assertEqual(first, retry)
            self.assertEqual(len(store.recent()), 1)
            store.mark_undone(first)
            next_cycle = store.add({"idempotency_key": "rec:G9:P1:FILE1", "video_id": "FILE1"})
            self.assertNotEqual(first, next_cycle)


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.original = config.PART_ROUTING
        config.PART_ROUTING = {
            "G9": {
                "1": {"folder_id": "g9-p1", "index_file_id": "g9-i1"},
                "2": {"folder_id": "g9-p2", "index_file_id": "g9-i2"},
                "3": {"folder_id": "g9-p3", "index_file_id": "g9-i3"},
                "4": {"folder_id": "g9-p4", "index_file_id": "g9-i4"},
            },
            "G10": {
                "1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"},
                "2": {"folder_id": "g10-p2", "index_file_id": "g10-i2"},
                "3": {"folder_id": "g10-p3", "index_file_id": "g10-i3"},
            },
        }

    def tearDown(self):
        config.PART_ROUTING = self.original

    def test_grade_session_part_formula_and_boundaries(self):
        self.assertEqual(part_for_session("G9", 14), (4, 2))
        self.assertEqual(part_for_session("G10", 27), (3, 7))
        self.assertEqual(part_for_session("G9", 12), (3, 4))
        self.assertEqual(part_for_session("G9", 13), (4, 1))
        self.assertEqual(part_for_session("G10", 20), (2, 10))
        self.assertEqual(part_for_session("G10", 21), (3, 1))
        self.assertEqual(part_for_session("G10", 30), (3, 10))

    def test_resolver_returns_verified_folder_and_index(self):
        result = resolve_destination("G9", 14)
        self.assertEqual(result["part_number"], 4)
        self.assertEqual(result["within_part_session"], 2)
        self.assertEqual(result["folder_id"], "g9-p4")
        self.assertEqual(result["index_file_id"], "g9-i4")
        self.assertEqual(result["destination_key"], "G9:P4")

    def test_missing_part_mapping_fails_closed(self):
        config.PART_ROUTING["G10"].pop("3")
        with self.assertRaisesRegex(RoutingConfigurationError, "Part 3 is not configured"):
            resolve_destination("G10", 27)

    def test_invalid_manual_session_is_rejected(self):
        for value in (0, -1, 1000, True, "14"):
            with self.subTest(value=value):
                with self.assertRaises(RoutingConfigurationError):
                    part_for_session("G9", value)

    def test_drive_listing_paginates_across_parts(self):
        drive = ListingDrive(pages={
            ("g9-p1", None): {
                "files": [{"id": "a", "name": "GMT20260101_G9_S2.mp4"}],
                "nextPageToken": "page-2",
            },
            ("g9-p1", "page-2"): {
                "files": [{"id": "b", "name": "GMT20260102_G9_S4.mp4"}],
            },
        })
        self.assertEqual(next_session_for_grade(drive, "G9"), 5)
        self.assertEqual(len(drive.calls), 5)  # all four configured Part folders plus page 2

    def test_drive_listing_failure_does_not_return_session_one(self):
        with self.assertRaisesRegex(RoutingConfigurationError, "refusing to guess Session"):
            next_session_for_grade(ListingDrive(error=OSError("offline")), "G9")

    def test_duplicate_session_across_parts_is_rejected(self):
        config.PART_ROUTING["G9"] = {
            "1": {"folder_id": "part-one", "index_file_id": "idx-one"},
            "2": {"folder_id": "part-two", "index_file_id": "idx-two"},
        }
        drive = ListingDrive(pages={
            ("part-one", None): {"files": []},
            ("part-two", None): {"files": [
                {"id": "a", "name": "GMT_G9_S5.mp4"},
                {"id": "b", "name": "GMT_G9_S5.mp4"},
            ]},
        })
        with self.assertRaisesRegex(RoutingConfigurationError, "Duplicate destination"):
            next_session_for_grade(drive, "G9")

    def test_recording_in_wrong_part_is_rejected(self):
        config.PART_ROUTING["G9"] = {
            "1": {"folder_id": "part-one", "index_file_id": "idx-one"},
            "2": {"folder_id": "part-two", "index_file_id": "idx-two"},
        }
        drive = ListingDrive(pages={
            ("part-one", None): {"files": [{"id": "a", "name": "GMT_G9_S5.mp4"}]},
            ("part-two", None): {"files": []},
        })
        with self.assertRaisesRegex(RoutingConfigurationError, "cumulative numbering assigns it to Part 2"):
            next_session_for_grade(drive, "G9")


class TestDestinationState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "processed.json"

    def test_multi_destination_statuses_are_independent(self):
        state = StateStore(self.state_path)
        state.mark_destination("rec", "G9:P1", "verified", drive_file_id="G9FILE")
        state.mark_destination("rec", "G10:P1", "failed", drive_file_id="G10FILE")
        self.assertEqual(state.get_destination("rec", "G9:P1")["status"], "verified")
        self.assertEqual(state.get_destination("rec", "G10:P1")["status"], "failed")
        self.assertEqual(state.get("rec")["status"], "partial")
        self.assertFalse(state.should_hide("rec"))
        state.mark_destination("rec", "G10:P1", "verified", drive_file_id="G10FILE")
        self.assertTrue(state.should_hide("rec"))

    def test_expected_grades_prevent_premature_completion(self):
        state = StateStore(self.state_path)
        state.set_expected_grades("multi-rec", ["G9", "G10"])
        state.mark_destination("multi-rec", "G9:P1", "verified")
        self.assertFalse(state.should_hide("multi-rec"))
        state.mark_destination("multi-rec", "G10:P1", "failed")
        self.assertFalse(state.should_hide("multi-rec"))
        state.mark_destination("multi-rec", "G10:P1", "verified")
        self.assertTrue(state.should_hide("multi-rec"))

    def test_incomplete_destination_resumes_stored_session_number(self):
        state = StateStore(self.state_path)
        state.set_expected_grades("rec", ["G10"])
        state.mark_destination(
            "rec", "G10:P2", "failed", session_number=17,
            drive_file_id=None, error="interrupted after starting upload",
        )
        self.assertEqual(retry_session_for_grade(state, "rec", "G10"), 17)

    def test_incomplete_state_with_wrong_part_key_fails_closed(self):
        state = StateStore(self.state_path)
        state.mark_destination("rec", "G9:P1", "failed", session_number=5)
        with self.assertRaisesRegex(RoutingConfigurationError, "does not match destination"):
            retry_session_for_grade(state, "rec", "G9")
    def test_multiple_incomplete_sessions_fail_closed(self):
        state = StateStore(self.state_path)
        state.mark_destination("rec", "G9:P2", "failed", session_number=5)
        state.mark_destination("rec", "G9:P3", "failed", session_number=9)
        with self.assertRaisesRegex(RoutingConfigurationError, "Multiple incomplete G9 destinations"):
            retry_session_for_grade(state, "rec", "G9")

    def test_legacy_forget_does_not_erase_other_part_destinations(self):
        state = StateStore(self.state_path)
        state.set_expected_grades("rec", ["G9", "G10"])
        state.mark_destination("rec", "G9:P1", "verified", drive_file_id="G9FILE")
        state.mark_destination("rec", "G10:P1", "failed", drive_file_id="G10FILE")
        state.forget("rec")
        self.assertEqual(state.get_destination("rec", "G9:P1")["drive_file_id"], "G9FILE")
        self.assertEqual(state.get_destination("rec", "G10:P1")["status"], "failed")
        self.assertFalse(state.should_hide("rec"))
    def test_legacy_processed_entries_remain_readable(self):
        self.state_path.write_text(json.dumps({"old-rec": {"status": "uploaded", "folder": "IGCSE"}}))
        state = StateStore(self.state_path)
        self.assertTrue(state.should_hide("old-rec"))
        state.mark("old-rec", "failed", error="test")
        self.assertEqual(state.get("old-rec")["folder"], "IGCSE")


class TestUploadLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = StateStore(Path(self.tmp.name) / "processed.json")
        self.undo = UndoStore(Path(self.tmp.name) / "undo.json")
        self.bot = FakeBot()
        self.rec = types.SimpleNamespace(key="REC1", topic="G10 Chemistry", file_id="REC1")
        self.grade_folder = {"name": "IGCSE", "code": "G10", "token_file": Path(self.tmp.name) / "token.json"}
        self.folder = {
            "name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1",
            "index_file_id": "g10-i1", "token_file": self.grade_folder["token_file"],
        }
        self.original_secret = config.UNDO_OWNERSHIP_HMAC_SECRET
        config.UNDO_OWNERSHIP_HMAC_SECRET = "2a9c4e7180f36d5b19c7e4a208f53d6b47a1c9e2058f63d1b7e4a9280c5f31d6"
        self.addCleanup(setattr, config, "UNDO_OWNERSHIP_HMAC_SECRET", self.original_secret)
        self.destination = {
            "grade": "G10", "part_number": 1, "session_number": 1,
            "within_part_session": 1, "folder_id": "g10-p1",
            "index_file_id": "g10-i1", "destination_key": "G10:P1",
        }

    def test_existing_file_does_not_create_video_undo_action(self):
        with patch.object(upload_lifecycle, "upload_recording", return_value={
            "id": "PREEXISTING", "existing": True, "created": False,
            "webViewLink": "https://drive.google.com/file/d/PREEXISTING/view",
        }) as upload, patch.object(upload_lifecycle, "update_docx_in_drive", return_value={
            "status": "already_linked", "file_id": "g10-i1",
        }):
            success = upload_lifecycle.complete_destination(
                bot=self.bot, drive=FakeDrive(), zoom=object(), rec=self.rec,
                grade_folder=self.grade_folder, folder=self.folder, destination=self.destination,
                session_num=1, filename="GMT20261205_G10_S1.mp4",
                state_store=self.state, undo=self.undo,
            )
        self.assertTrue(success)
        upload.assert_called_once()
        self.assertEqual(self.undo.recent(), [])
        self.assertFalse(self.state.get_destination("REC1", "G10:P1")["video_owned"])

    def test_index_failure_retry_does_not_upload_second_video(self):
        op_id = "op-retry-1"
        proof = create_ownership_proof(
            file_id="NEW",
            operation_id=op_id,
            destination_folder_id="g10-p1",
            created_at="2026-12-05T10:00:00+00:00",
        )
        drive = FakeDrive(metadata={
            "NEW": {
                "id": "NEW",
                "name": "GMT20261205_G10_S1.mp4",
                "size": 100,
                "webViewLink": "https://drive.google.com/file/d/NEW/view",
                "trashed": False,
                "parents": ["g10-p1"],
                "appProperties": build_drive_app_properties(op_id, "g10-p1"),
            }
        })
        with patch.object(upload_lifecycle, "upload_recording", return_value={
            "id": "NEW", "created": True, "existing": False,
            "ownership_verified": True, "ownership_proof": proof,
            "webViewLink": "https://drive.google.com/file/d/NEW/view",
        }) as upload, patch.object(upload_lifecycle, "update_docx_in_drive", return_value={
            "status": "failed", "detail": "mock index failure",
        }):
            first = upload_lifecycle.complete_destination(
                bot=self.bot, drive=drive, zoom=object(), rec=self.rec,
                grade_folder=self.grade_folder, folder=self.folder, destination=self.destination,
                session_num=1, filename="GMT20261205_G10_S1.mp4",
                state_store=self.state, undo=self.undo,
            )
        self.assertFalse(first)
        self.assertEqual(self.state.get_destination("REC1", "G10:P1")["drive_file_id"], "NEW")

        def index_retry(_drive, _folder_id, _rec, _link, _session, index_file_id=None, before_write=None, **_kwargs):
            before_write({
                "file_id": index_file_id,
                "file_name": "G10_Part1.docx",
                "original_cell_xml": ["original-cell-xml"],
                "row_label": "table 1, row 2",
                "session_number": 1,
            })
            return {
                "status": "updated",
                "file_id": index_file_id,
                "file_name": "G10_Part1.docx",
                "row_label": "table 1, row 2",
                "session_number": 1,
                "post_cell_xml": ["<w:p><w:r><w:t>Link</w:t></w:r></w:p>"],
            }

        with patch.object(upload_lifecycle, "upload_recording", return_value=None) as upload_again, \
             patch.object(upload_lifecycle, "update_docx_in_drive", side_effect=index_retry):
            second = upload_lifecycle.complete_destination(
                bot=self.bot, drive=drive, zoom=object(), rec=self.rec,
                grade_folder=self.grade_folder, folder=self.folder, destination=self.destination,
                session_num=1, filename="GMT20261205_G10_S1.mp4",
                state_store=self.state, undo=self.undo,
            )
        self.assertTrue(second)
        upload_again.assert_not_called()
        self.assertEqual(self.state.get_destination("REC1", "G10:P1")["status"], "verified")
        entry = self.undo.recent()[0]
        self.assertTrue(entry["video_owned"])
        self.assertTrue(entry["docx_updated"])
        self.assertEqual(entry["original_cell_xml"], ["original-cell-xml"])
        self.assertIsInstance(entry.get("docx_undo_proof"), dict)
        self.assertIsInstance(entry.get("docx_completion_receipt"), dict)


class TestUndoSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old_state, old_undo, old_data = config.STATE_FILE, config.UNDO_FILE, config.DATA_DIR
        config.STATE_FILE = Path(self.tmp.name) / "processed.json"
        config.UNDO_FILE = Path(self.tmp.name) / "undo.json"
        config.DATA_DIR = Path(self.tmp.name)
        self.addCleanup(setattr, config, "STATE_FILE", old_state)
        self.addCleanup(setattr, config, "UNDO_FILE", old_undo)
        self.addCleanup(setattr, config, "DATA_DIR", old_data)

        self.original_secret = config.UNDO_OWNERSHIP_HMAC_SECRET
        config.UNDO_OWNERSHIP_HMAC_SECRET = "84d20f6b19a7c3e528f04d6a17b9c5e342a80f6d19c7b3e580f42d6a91c7b5e2"
        self.addCleanup(setattr, config, "UNDO_OWNERSHIP_HMAC_SECRET", self.original_secret)

    def _entry(self, **extra):
        return {
            "rec_key": "rec",
            "topic": "G10 Chemistry",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "session": 1,
            "video_name": "preexisting.mp4",
            "video_id": "VID",
            "video_uploaded": True,
            **extra,
        }

    def test_legacy_undo_without_ownership_never_mutates_video(self):
        store = UndoStore(config.UNDO_FILE)
        entry_id = store.add(self._entry())
        drive, bot = FakeDrive(), FakeBot()
        StateStore(config.STATE_FILE).mark("rec", "uploaded")
        with patch.object(undo_admin, "get_drive_service", return_value=drive):
            undo_admin._handle_undo_yes(bot, entry_id)
        self.assertEqual(drive.update_calls, [])
        self.assertEqual(drive.delete_calls, [])

    def test_default_undo_moves_only_owned_video_to_bin(self):
        op_id = "op-trash-1"
        proof = create_ownership_proof(
            file_id="VID",
            operation_id=op_id,
            destination_folder_id="g10-p1",
            created_at="2026-12-05T10:00:00+00:00",
        )
        store = UndoStore(config.UNDO_FILE)
        entry_id = store.add(self._entry(
            destination_folder_id="g10-p1",
            operation_id=op_id,
            ownership_proof=proof,
            video_owned=True,
            ownership="created_by_this_operation",
        ))
        drive = FakeDrive(metadata={
            "VID": {
                "id": "VID",
                "name": "preexisting.mp4",
                "trashed": False,
                "parents": ["g10-p1"],
                "appProperties": build_drive_app_properties(op_id, "g10-p1"),
            }
        })
        bot = FakeBot()
        with patch.object(config, "UNDO_DELETE_PERMANENTLY", False), \
             patch.object(undo_admin, "get_drive_service", return_value=drive):
            undo_admin._handle_undo_yes(bot, entry_id)
        self.assertEqual(len(drive.update_calls), 1)
        self.assertEqual(drive.update_calls[0]["body"], {"trashed": True})
        self.assertEqual(drive.delete_calls, [])

    def test_explicit_permanent_mode_uses_delete_api(self):
        op_id = "op-delete-1"
        proof = create_ownership_proof(
            file_id="VID",
            operation_id=op_id,
            destination_folder_id="g10-p1",
            created_at="2026-12-05T10:00:00+00:00",
        )
        store = UndoStore(config.UNDO_FILE)
        entry_id = store.add(self._entry(
            destination_folder_id="g10-p1",
            operation_id=op_id,
            ownership_proof=proof,
            video_owned=True,
            ownership="created_by_this_operation",
        ))
        drive = FakeDrive(metadata={
            "VID": {
                "id": "VID",
                "name": "preexisting.mp4",
                "trashed": False,
                "parents": ["g10-p1"],
                "appProperties": build_drive_app_properties(op_id, "g10-p1"),
            }
        })
        bot = FakeBot()
        with patch.object(config, "UNDO_DELETE_PERMANENTLY", True), \
             patch.object(undo_admin, "get_drive_service", return_value=drive):
            undo_admin._handle_undo_yes(bot, entry_id)
        self.assertEqual(drive.update_calls, [])
        self.assertEqual(len(drive.delete_calls), 1)

    def test_reset_requires_confirmation_and_keeps_backup_and_undo_history(self):
        config.STATE_FILE.write_text('{"rec":{"status":"uploaded"}}', encoding="utf-8")
        config.UNDO_FILE.write_text('[{"id":"keep-me"}]', encoding="utf-8")
        bot = FakeBot()
        undo_admin._handle_reset(bot)
        self.assertIn("Confirm reset", bot.sent[-1][0])
        self.assertIn("uploaded", config.STATE_FILE.read_text(encoding="utf-8"))
        undo_admin._handle_reset_yes(bot)
        self.assertEqual(json.loads(config.STATE_FILE.read_text(encoding="utf-8")), {})
        self.assertIn("keep-me", config.UNDO_FILE.read_text(encoding="utf-8"))
        backups = list(Path(self.tmp.name).glob("processed_pre_reset_*.json"))
        self.assertEqual(len(backups), 1)


class TestClassificationAndZoomError(unittest.TestCase):
    def test_explicit_grade_beats_generic_pre_keyword(self):
        self.assertEqual(standard_upload.categorize("G10 Pre-exam revision")[0], "1")
        self.assertEqual(standard_upload.categorize("G9 Chemistry revision")[0], "2")
        self.assertEqual(standard_upload.categorize("Pre-IGCSE Chemistry")[0], "2")
        self.assertIsNone(standard_upload.categorize("Unclassified topic")[1])

    def test_standard_pipeline_catches_zoom_error(self):
        class BrokenZoom:
            def __init__(self):
                pass

            def iter_recordings(self, *_args, **_kwargs):
                raise ZoomError("mock Zoom failure")

        bot = FakeBot()
        with patch.object(standard_upload, "ZoomClient", BrokenZoom):
            counts = standard_upload.run_pipeline(bot, 7, dry_run=True)
        self.assertEqual(counts, (0, 0, 0))
        self.assertTrue(any("Zoom error" in text for text, _ in bot.sent))


if __name__ == "__main__":
    unittest.main()
