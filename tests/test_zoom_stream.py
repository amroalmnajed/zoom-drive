"""Mocked tests for Zoom range downloads and one-time token refresh."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from models import ZoomError
from zoom_api import ZoomClient


class FakeResponse:
    def __init__(self, status_code, headers=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.closed = False

    def close(self):
        self.closed = True


class TestZoomRangeDownloads(unittest.TestCase):
    def _client(self):
        client = ZoomClient.__new__(ZoomClient)
        client._token = "stale-token"
        client._expires_at = 0
        return client

    def test_401_refreshes_once_and_reopens_range_at_requested_offset(self):
        client = self._client()
        denied = FakeResponse(401, text="expired")
        accepted = FakeResponse(206, headers={"Content-Range": "bytes 4-7/8"})
        calls = []
        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return [denied, accepted][len(calls) - 1]

        with patch.object(client, "_get_token", side_effect=["old-token", "new-token"]), \
             patch("zoom_api.requests.get", side_effect=fake_get):
            response = client.open_download("https://zoom.invalid/file", start=4)

        self.assertIs(response, accepted)
        self.assertTrue(denied.closed)
        self.assertIn("access_token=old-token", calls[0][0])
        self.assertIn("access_token=new-token", calls[1][0])
        self.assertEqual(calls[1][1]["headers"]["Range"], "bytes=4-")

    def test_wrong_content_range_is_rejected(self):
        client = self._client()
        response = FakeResponse(206, headers={"Content-Range": "bytes 0-3/8"})
        with patch.object(client, "_get_token", return_value="token"), \
             patch("zoom_api.requests.get", return_value=response):
            with self.assertRaisesRegex(ZoomError, "invalid Content-Range"):
                client.open_download("https://zoom.invalid/file", start=4)
        self.assertTrue(response.closed)

    def test_start_zero_accepts_normal_full_response(self):
        client = self._client()
        response = FakeResponse(200, headers={"Content-Length": "8"})
        with patch.object(client, "_get_token", return_value="token"), \
             patch("zoom_api.requests.get", return_value=response):
            self.assertIs(client.open_download("https://zoom.invalid/file", start=0), response)


if __name__ == "__main__":
    unittest.main()
