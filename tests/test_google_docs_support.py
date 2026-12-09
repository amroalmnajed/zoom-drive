import io
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docx

import docx_updater


GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _sample_index_docx() -> io.BytesIO:
    """Build a tiny exported-Docs fixture with the expected session table."""
    document = docx.Document()
    table = document.add_table(rows=1, cols=5)
    for cell, heading in zip(
        table.rows[0].cells,
        ["Session #", "Date", "Day", "Content", "Link"],
    ):
        cell.text = heading

    cells = table.add_row().cells
    cells[0].text = "43"
    cells[1].text = "10/10/2026"
    cells[2].text = "Saturday"
    cells[3].text = "Example lesson"
    cells[4].text = "Link"

    output = io.BytesIO()
    document.save(output)
    output.seek(0)
    return output


def test_update_discovers_native_google_doc_without_docx_extension(monkeypatch):
    """A native Google Doc is discovered by MIME type, even without '.docx'."""
    drive = MagicMock()
    files = drive.files.return_value
    files.list.return_value.execute.return_value = {
        "files": [
            {
                "id": "native-google-doc-id",
                "name": "G10 Course Index",
                "mimeType": GOOGLE_DOC_MIME,
            }
        ]
    }

    monkeypatch.setattr(
        docx_updater,
        "_download",
        lambda _drive, _file_id: _sample_index_docx(),
    )
    uploaded = []
    monkeypatch.setattr(
        docx_updater,
        "_upload",
        lambda _drive, file_id, document: uploaded.append((file_id, document)),
    )

    recording = SimpleNamespace(
        local_start=lambda: datetime(2026, 10, 10, 9, 0)
    )
    result = docx_updater.update_docx_in_drive(
        drive,
        "grade-folder-id",
        recording,
        "https://drive.google.com/file/d/recording-id/view",
        43,
    )

    query = files.list.call_args.kwargs["q"]
    assert f"mimeType = '{GOOGLE_DOC_MIME}'" in query
    assert "name contains '.docx'" in query  # Existing Word-file support remains.
    assert result["status"] == "updated"
    assert result["file_id"] == "native-google-doc-id"
    assert len(uploaded) == 1
    assert uploaded[0][0] == "native-google-doc-id"


def test_upload_keeps_native_google_doc_mime_type():
    """Uploading edited DOCX bytes converts the file back to a Google Doc."""
    drive = MagicMock()
    files = drive.files.return_value
    files.get.return_value.execute.return_value = {"mimeType": GOOGLE_DOC_MIME}

    document = docx.Document()
    document.add_paragraph("Updated course index")

    with patch(
        "googleapiclient.http.MediaIoBaseUpload",
        return_value=object(),
    ):
        docx_updater._upload(drive, "native-google-doc-id", document)

    update_kwargs = files.update.call_args.kwargs
    assert update_kwargs["fileId"] == "native-google-doc-id"
    assert update_kwargs["body"]["mimeType"] == GOOGLE_DOC_MIME
    assert update_kwargs["body"]["mimeType"] != DOCX_MIME
    assert update_kwargs["media_body"] is not None
    files.update.return_value.execute.assert_called_once()


def test_download_exports_native_google_doc_as_docx():
    """Native Google Docs are exported as DOCX bytes before python-docx parses them."""
    drive = MagicMock()
    files = drive.files.return_value
    files.get.return_value.execute.return_value = {"mimeType": GOOGLE_DOC_MIME}
    downloader = MagicMock()
    downloader.next_chunk.return_value = (None, True)

    with patch(
        "googleapiclient.http.MediaIoBaseDownload",
        return_value=downloader,
    ):
        output = docx_updater._download(drive, "native-google-doc-id")

    files.export.assert_called_once_with(
        fileId="native-google-doc-id",
        mimeType=DOCX_MIME,
    )
    assert isinstance(output, io.BytesIO)


def test_upload_keeps_existing_word_docx_as_word_file():
    """The native Google Docs fix does not change the existing binary DOCX path."""
    drive = MagicMock()
    files = drive.files.return_value
    files.get.return_value.execute.return_value = {"mimeType": DOCX_MIME}

    document = docx.Document()
    document.add_paragraph("Updated Word index")

    with patch(
        "googleapiclient.http.MediaIoBaseUpload",
        return_value=object(),
    ):
        docx_updater._upload(drive, "word-docx-id", document)

    update_kwargs = files.update.call_args.kwargs
    assert update_kwargs["fileId"] == "word-docx-id"
    assert "body" not in update_kwargs
    files.update.return_value.execute.assert_called_once()
