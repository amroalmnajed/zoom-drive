"""Mocked resumable-upload regression tests. No HTTP request leaves the process."""
from __future__ import annotations

import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

import config
import drive_api
from models import Recording
from undo_ownership import build_drive_app_properties
from utils import build_drive_filename


SOURCE = b"abcdefgh"


class FakeResponse:
    def __init__(self, status, headers=None, payload=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload

    def close(self):
        pass


class FakeDownload:
    def __init__(self, data, start):
        self.raw = io.BytesIO(data[start:])

    def close(self):
        pass


class FakeZoom:
    def __init__(self, data):
        self.data = data
        self.starts = []

    def open_download(self, _url, start=0):
        self.starts.append(start)
        return FakeDownload(self.data, start)


class FakeCreds:
    valid = True
    expired = False
    token = "mock-token"
    refresh_token = "mock-refresh-token"

    def __init__(self):
        self.refresh_count = 0

    def refresh(self, _request):
        self.refresh_count += 1
        self.token = "refreshed-token"

    def to_json(self):
        return "{}"


class FakeDrive:
    def __init__(self, name, size):
        self.metadata = {
            "id": "VID",
            "name": name,
            "size": str(size),
            "webViewLink": "https://drive.google.com/file/d/VID/view",
            "trashed": False,
            "parents": ["folder"],
        }

    def files(self):
        return self

    def get(self, **_kwargs):
        return type("Request", (), {"execute": lambda _self, **kw: dict(self.metadata)})()


class SimulatedResumableSession:
    """Stores accepted byte ranges and responds to Drive's session-query request."""
    def __init__(self, size, plan):
        self.size = size
        self.plan = list(plan)
        self.remote = bytearray()
        self.data_attempts = 0
        self.completed = False
        self.query_ranges = []
        self.query_auth = []
        self.query_401_once = False

    def put(self, _url, headers=None, data=None, **_kwargs):
        headers = headers or {}
        if headers.get("Content-Range", "").startswith("bytes */"):
            self.query_ranges.append(headers["Content-Range"])
            self.query_auth.append(headers.get("Authorization"))
            if self.query_401_once:
                self.query_401_once = False
                return FakeResponse(401)
            if self.completed:
                return FakeResponse(200, payload={"id": "VID"})
            if self.remote:
                return FakeResponse(308, headers={"Range": f"bytes=0-{len(self.remote) - 1}"})
            return FakeResponse(308)

        status, accepted = self.plan[self.data_attempts] if self.data_attempts < len(self.plan) else (200, True)
        self.data_attempts += 1
        payload = bytes(data or b"")
        start = int(headers["Content-Range"].split()[1].split("-")[0])
        if accepted:
            end = start + len(payload)
            if len(self.remote) < end:
                self.remote.extend(b"\x00" * (end - len(self.remote)))
            self.remote[start:end] = payload
        if status == "timeout":
            raise requests.Timeout("simulated timeout after request may have reached Drive")
        if status == 200:
            self.completed = True
            return FakeResponse(200, payload={"id": "VID"})
        if status == 308 and self.remote:
            return FakeResponse(308, headers={"Range": f"bytes=0-{len(self.remote) - 1}"})
        return FakeResponse(status)


class TestResumableUploadIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.original_chunk = config.UPLOAD_CHUNK_SIZE
        self.original_retries = config.MAX_RETRIES
        self.original_secret = config.UNDO_OWNERSHIP_HMAC_SECRET
        config.UPLOAD_CHUNK_SIZE = 4
        config.MAX_RETRIES = 2
        config.UNDO_OWNERSHIP_HMAC_SECRET = "73d91b5e28f40a6c3e91b7d420a85f16c3e79b2410d85a6f3c917e2d480a5b62"
        self.addCleanup(setattr, config, "UPLOAD_CHUNK_SIZE", self.original_chunk)
        self.addCleanup(setattr, config, "MAX_RETRIES", self.original_retries)
        self.addCleanup(setattr, config, "UNDO_OWNERSHIP_HMAC_SECRET", self.original_secret)
        self.rec = Recording(
            meeting_id="meeting-1",
            meeting_uuid="uuid-1",
            topic="G10 Chemistry",
            host_email="host@example.com",
            start_time=datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc),
            duration_min=45,
            file_id="recording-1",
            file_size=len(SOURCE),
            download_url="https://zoom.invalid/download",
            recording_type="shared_screen_with_speaker_view",
        )
        self.folder = {
            "id": "folder",
            "code": "G10",
            "token_file": Path(self.tmp.name) / "token.json",
        }
        self.drive = FakeDrive(
            build_drive_filename(self.rec, "G10", 1),
            len(SOURCE),
        )

    def _capture_init(self, _creds, _folder_id, _name, _size, _desc, _token_path, app_properties=None):
        self._captured_app_properties = dict(app_properties or {})
        self.drive.metadata["appProperties"] = dict(app_properties or {})
        return "https://upload.invalid/session"

    def _run(self, plan):
        zoom = FakeZoom(SOURCE)
        server = SimulatedResumableSession(len(SOURCE), plan)
        self._captured_app_properties = {}

        with patch.object(drive_api, "find_file", return_value=None), \
             patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
             patch.object(drive_api, "_initiate_resumable_upload", side_effect=self._capture_init), \
             patch.object(drive_api, "backoff_sleep", return_value=None), \
             patch.object(drive_api.requests, "put", side_effect=server.put):
            result = drive_api.upload_recording(
                self.drive, zoom, self.rec, self.folder, 1
            )
        self.assertTrue(self._captured_app_properties)
        return result, zoom, server

    def _assert_integrity(self, plan):
        result, zoom, server = self._run(plan)
        self.assertEqual(server.remote, SOURCE)
        self.assertEqual(result["id"], "VID")
        self.assertTrue(result["created"])
        self.assertTrue(result["ownership_verified"])
        self.assertIsNotNone(result["ownership_proof"])
        self.assertEqual(result["webViewLink"], "https://drive.google.com/file/d/VID/view")
        self.assertTrue(zoom.starts)
        return zoom, server

    def test_existing_file_is_reused_without_claiming_ownership(self):
        existing = {
            "id": "VID",
            "name": self.drive.metadata["name"],
            "webViewLink": self.drive.metadata["webViewLink"],
            "size": str(len(SOURCE)),
            "parents": ["folder"],
        }
        with patch.object(drive_api, "find_file", return_value=existing), patch.object(
            drive_api, "_load_google_credentials", side_effect=AssertionError("must not upload")
        ):
            result = drive_api.upload_recording(
                self.drive, FakeZoom(SOURCE), self.rec, self.folder, 1
            )
        self.assertTrue(result["existing"])
        self.assertFalse(result["created"])
        self.assertFalse(result["ownership_verified"])
        self.assertIsNone(result["ownership_proof"])
        self.assertEqual(result["id"], "VID")

    def test_existing_file_in_wrong_folder_is_rejected(self):
        wrong = {
            "id": "VID",
            "name": self.drive.metadata["name"],
        }
        wrong_drive = FakeDrive(self.drive.metadata["name"], len(SOURCE))
        wrong_drive.metadata["parents"] = ["another-folder"]
        with patch.object(drive_api, "find_file", return_value=wrong):
            with self.assertRaisesRegex(RuntimeError, "not verified in destination"):
                drive_api.upload_recording(
                    wrong_drive, FakeZoom(SOURCE), self.rec, self.folder, 1
                )
    def test_429_when_previous_chunk_was_not_accepted(self):
        self._assert_integrity([(429, False), (308, True), (200, True)])

    def test_429_when_server_already_accepted_previous_chunk(self):
        zoom, _server = self._assert_integrity([(429, True), (200, True)])
        self.assertIn(4, zoom.starts)  # stream reopened at Drive's confirmed offset

    def test_5xx_when_previous_chunk_was_not_accepted(self):
        self._assert_integrity([(503, False), (308, True), (200, True)])

    def test_5xx_when_server_already_accepted_previous_chunk(self):
        zoom, _server = self._assert_integrity([(500, True), (200, True)])
        self.assertIn(4, zoom.starts)

    def test_network_timeout_with_unknown_completion_status(self):
        zoom, _server = self._assert_integrity([("timeout", True), (200, True)])
        self.assertIn(4, zoom.starts)

    def test_401_refreshes_drive_credentials_and_resumes(self):
        zoom = FakeZoom(SOURCE)
        server = SimulatedResumableSession(len(SOURCE), [(401, False), (308, True), (200, True)])
        creds = FakeCreds()
        with patch.object(drive_api, "find_file", return_value=None), patch.object(drive_api, "_load_google_credentials", return_value=creds), patch.object(drive_api, "_initiate_resumable_upload", side_effect=self._capture_init), patch.object(drive_api, "backoff_sleep", return_value=None), patch.object(drive_api.requests, "put", side_effect=server.put):
            result = drive_api.upload_recording(self.drive, zoom, self.rec, self.folder, 1)
        self.assertEqual(server.remote, SOURCE)
        self.assertEqual(creds.refresh_count, 1)
        self.assertTrue(result["created"])
        self.assertTrue(result["ownership_verified"])
        self.assertIsNotNone(result["ownership_proof"])
        self.assertIn("bytes */8", server.query_ranges)
        self.assertIn("Bearer refreshed-token", server.query_auth)
    def test_status_query_401_refreshes_before_retrying_offset_check(self):
        zoom = FakeZoom(SOURCE)
        server = SimulatedResumableSession(len(SOURCE), [(503, False), (308, True), (200, True)])
        server.query_401_once = True
        creds = FakeCreds()
        with patch.object(drive_api, "find_file", return_value=None), patch.object(drive_api, "_load_google_credentials", return_value=creds), patch.object(drive_api, "_initiate_resumable_upload", side_effect=self._capture_init), patch.object(drive_api, "backoff_sleep", return_value=None), patch.object(drive_api.requests, "put", side_effect=server.put):
            result = drive_api.upload_recording(self.drive, zoom, self.rec, self.folder, 1)
        self.assertEqual(server.remote, SOURCE)
        self.assertEqual(creds.refresh_count, 1)
        self.assertTrue(result["created"])
        self.assertTrue(result["ownership_verified"])
        self.assertIsNotNone(result["ownership_proof"])
        self.assertIn("Bearer refreshed-token", server.query_auth)
    def test_final_308_reconciles_offset_with_size_and_token(self):
        """A terminal 308 is queried with auth and must not be treated as complete."""
        zoom = FakeZoom(SOURCE)
        server = SimulatedResumableSession(len(SOURCE), [(308, True), (308, True)])
        server.query_401_once = True
        creds = FakeCreds()
        with patch.object(drive_api, "find_file", return_value=None), \
             patch.object(drive_api, "_load_google_credentials", return_value=creds), \
             patch.object(drive_api, "_initiate_resumable_upload", return_value="https://upload.invalid/session"), \
             patch.object(drive_api, "backoff_sleep", return_value=None), \
             patch.object(drive_api.requests, "put", side_effect=server.put):
            with self.assertRaisesRegex(RuntimeError, "server offset 8/8"):
                drive_api.upload_recording(self.drive, zoom, self.rec, self.folder, 1)
        self.assertEqual(bytes(server.remote), SOURCE)
        self.assertIn("bytes */8", server.query_ranges)
        self.assertIn("Bearer mock-token", server.query_auth)
        self.assertIn("Bearer refreshed-token", server.query_auth)
        self.assertEqual(creds.refresh_count, 1)
        self.assertEqual(zoom.starts, [0])  # no new Zoom Range request at EOF

    def test_retry_exhaustion_stops_without_claiming_success(self):
        zoom = FakeZoom(SOURCE)
        server = SimulatedResumableSession(len(SOURCE), [(429, False)] * 10)
        with patch.object(drive_api, "find_file", return_value=None), \
             patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
             patch.object(drive_api, "_initiate_resumable_upload", return_value="https://upload.invalid/session"), \
             patch.object(drive_api, "backoff_sleep", return_value=None), \
             patch.object(drive_api.requests, "put", side_effect=server.put):
            with self.assertRaisesRegex(RuntimeError, "retry limit"):
                drive_api.upload_recording(self.drive, zoom, self.rec, self.folder, 1)
        self.assertEqual(server.data_attempts, config.MAX_RETRIES + 1)
        self.assertEqual(bytes(server.remote), b"")

    def test_completed_session_metadata_recovery_requires_valid_file_id(self):
        self.drive.metadata["appProperties"] = build_drive_app_properties("op-1", "folder")
        result = drive_api._recover_completed_upload(
            self.drive, "folder", build_drive_filename(self.rec, "G10", 1),
            response_data={"id": "VID"}, expected_size=len(SOURCE),
            expected_operation_id="op-1",
        )
        self.assertEqual(result["id"], "VID")
        self.assertTrue(result["created"])
        self.assertTrue(result["ownership_verified"])

        # Recovery without matching appProperties must never grant newly-created ownership.
        self.drive.metadata["appProperties"] = {}
        unowned = drive_api._recover_completed_upload(
            self.drive, "folder", build_drive_filename(self.rec, "G10", 1),
            response_data={"id": "VID"}, expected_size=len(SOURCE),
            expected_operation_id="op-1",
        )
        self.assertFalse(unowned["created"])
        self.assertTrue(unowned["existing"])
        self.assertFalse(unowned["ownership_verified"])

        class MissingDrive:
            def files(self):
                return self
            def get(self, **_kwargs):
                return type("Request", (), {"execute": lambda _self, **kw: {}})()
        with patch.object(drive_api, "find_file", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "completion remains unknown"):
                drive_api._recover_completed_upload(
                    MissingDrive(), "folder", "missing.mp4", expected_size=len(SOURCE)
                )

    def test_initiate_resumable_upload_writes_app_properties_to_drive(self):
        posted = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            posted["url"] = url
            posted["json"] = json
            return FakeResponse(200, headers={"Location": "https://upload.invalid/resumable-1"})

        app_props = build_drive_app_properties("op-init-1", "folder-xyz")
        with patch.object(drive_api.requests, "post", side_effect=fake_post):
            uri = drive_api._initiate_resumable_upload(
                FakeCreds(),
                "folder-xyz",
                "GMT20261205_G10_S1.mp4",
                len(SOURCE),
                "desc",
                Path(self.tmp.name) / "token.json",
                app_properties=app_props,
            )
        self.assertEqual(uri, "https://upload.invalid/resumable-1")
        self.assertEqual(posted["json"]["appProperties"], app_props)
        self.assertIn("appProperties", posted["url"])

    def test_malformed_308_range_header_raises_clear_error(self):
        with patch.object(
            drive_api.requests,
            "put",
            return_value=FakeResponse(308, headers={"Range": "malformed"}),
        ):
            with self.assertRaisesRegex(RuntimeError, "malformed Range header"):
                drive_api._query_resume_offset("https://upload.invalid/session", 100, "tok")


if __name__ == "__main__":
    unittest.main()
