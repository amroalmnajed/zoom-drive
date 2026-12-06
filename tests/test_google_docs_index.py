"""Offline unit & integration tests for native Google Docs index support and coexistence with binary DOCX."""
from __future__ import annotations

import copy
import io
import json
import re
import sys
import types
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import docx
import pytest
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backup_restore
import config
import docx_updater
import drive_api
import gdocs_updater
import health_check
import standard_upload
import undo_admin
import upload_lifecycle
from models import ApprovalDecision, Recording
from state import StateStore
from undo_ownership import (
    DOCX_MIME,
    GOOGLE_DOC_MIME,
    DocxRevertOutcome,
    build_drive_app_properties,
    create_backup_manifest,
    create_gdoc_completion_receipt,
    create_gdoc_undo_proof,
    create_index_action_receipt,
    create_ownership_proof,
    verify_and_revert_docx_in_drive,
    verify_entry_gdoc_undo_authorization,
    verify_entry_index_action_receipt,
    verify_entry_index_undo_authorization,
)
from undo_store import UndoStore
from utils import build_drive_filename


def _http_error(status: int, message: str = "error") -> HttpError:
    resp = types.SimpleNamespace(status=status, reason=message)
    return HttpError(resp, json.dumps({"error": {"message": message}}).encode("utf-8"))


class _FakeReq:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, **_kwargs):
        return self._fn()


class _FakeBot:
    def __init__(self, decisions=None, session_choices=None):
        self.sent: list[tuple[str, object]] = []
        self._decisions = list(decisions or [])
        self._sessions = list(session_choices or [])

    def send_message(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))
        return len(self.sent)

    def edit_message(self, _mid, text):
        self.sent.append((text, None))

    def get_user_decision(self, _req):
        return self._decisions.pop(0)

    def get_session_number(self, _rec, _folder, auto_s):
        return self._sessions.pop(0) if self._sessions else auto_s


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _make_cell(paragraphs_spec: list[tuple[str, dict] | dict]) -> dict:
    """Build one tableCell from [(text_without_nl, style)] or {'runs': [...], 'paragraphStyle': {...}}."""
    content = []
    for item in paragraphs_spec:
        if isinstance(item, dict):
            para_style = dict(item.get("paragraphStyle") or {})
            runs = [
                {"textRun": {"content": r["text"], "textStyle": dict(r.get("textStyle") or {})}}
                for r in item["runs"]
            ]
        else:
            text, style = item
            para_style = {}
            runs = [{"textRun": {"content": text + "\n", "textStyle": dict(style)}}]
        content.append({"paragraph": {"paragraphStyle": para_style, "elements": runs}})
    return {"content": content}


def build_synthetic_gdoc(
    *,
    doc_id: str = "gdoc-i1",
    revision_id: str = "rev-1",
    title: str = "Course Records Index",
    tables_spec: list[dict] | None = None,
    trailing_note: str = "Teacher Note: keep formatting intact.",
) -> dict:
    """Create a realistic Google Docs v1 Document JSON with body paragraphs + tables + reindexed spans."""
    body_content: list[dict] = [
        {"paragraph": {"paragraphStyle": {"namedStyleType": "HEADING_1"}, "elements": [{"textRun": {"content": title + "\n", "textStyle": {}}}]}}
    ]
    if tables_spec is None:
        tables_spec = [{
            "header": ["Session #", "Date", "Day", "Content", "Link"],
            "rows": [
                ("1", "10/10/2026", "Saturday", "Intro Lesson", "Link"),
                ("2", "11/10/2026", "Sunday", "Topic 2", "Link"),
                ("", "18/10/2026", "Sunday", "Special Review", "Link"),
            ],
        }]
    for tbl in tables_spec:
        table_rows = []
        if tbl.get("header"):
            table_rows.append({
                "tableCells": [_make_cell([(h, {"bold": True})]) for h in tbl["header"]]
            })
        for row_vals in tbl["rows"]:
            row_cells = []
            for ci, val in enumerate(row_vals):
                if isinstance(val, dict):
                    row_cells.append(val)
                elif ci == len(row_vals) - 1:
                    row_cells.append(_make_cell([(val, tbl.get("link_style", {}))]))
                else:
                    row_cells.append(_make_cell([(val, {})]))
            table_rows.append({"tableCells": row_cells})
        body_content.append({"table": {"tableRows": table_rows}})
    if trailing_note:
        body_content.append({
            "paragraph": {"paragraphStyle": {}, "elements": [{"textRun": {"content": trailing_note + "\n", "textStyle": {"italic": True}}}]}
        })
    doc = {"documentId": doc_id, "revisionId": revision_id, "title": title, "body": {"content": body_content}}
    return _reindex_gdoc(doc)


def _reindex_gdoc(doc: dict) -> dict:
    """Recompute authentic Google Docs UTF-16 startIndex/endIndex across body, tables, rows, cells, paragraphs."""
    cursor = 1

    def _walk_para(para: dict) -> tuple[int, int]:
        nonlocal cursor
        p_start = cursor
        for elem in para["elements"]:
            tr = elem["textRun"]
            elen = _utf16_len(tr["content"])
            elem["startIndex"] = cursor
            elem["endIndex"] = cursor + elen
            cursor += elen
        return p_start, cursor

    for block in doc["body"]["content"]:
        if "paragraph" in block:
            s, e = _walk_para(block["paragraph"])
            block["startIndex"] = s
            block["endIndex"] = e
        elif "table" in block:
            t_start = cursor
            for row in block["table"]["tableRows"]:
                r_start = cursor
                for cell in row["tableCells"]:
                    c_start = cursor
                    for c_block in cell["content"]:
                        ps, pe = _walk_para(c_block["paragraph"])
                        c_block["startIndex"] = ps
                        c_block["endIndex"] = pe
                    cell["startIndex"] = c_start
                    cell["endIndex"] = cursor
                    cursor += 1
                row["startIndex"] = r_start
                row["endIndex"] = cursor
                cursor += 1
            block["startIndex"] = t_start
            block["endIndex"] = cursor
            cursor += 1
    return doc


def _flat_cell_boundary_indices(doc: dict) -> set[int]:
    """Identify mandatory terminal newline indices of every tableCell (Docs forbids deleting them)."""
    protected: set[int] = set()
    for block in doc["body"]["content"]:
        if "table" not in block:
            continue
        for row in block["table"]["tableRows"]:
            for cell in row["tableCells"]:
                last_para = cell["content"][-1]
                protected.add(last_para["endIndex"] - 1)
    return protected


class FakeGoogleDocsService:
    """High-fidelity in-memory Google Docs v1 simulator implementing revision control & UTF-16 edits."""

    def __init__(self, docs_by_id: dict[str, dict] | None = None):
        self.docs_by_id = {k: _reindex_gdoc(copy.deepcopy(v)) for k, v in (docs_by_id or {}).items()}
        self.get_calls: list[str] = []
        self.batch_calls: list[dict] = []
        self.rev_counter = 100
        self.on_before_batch: object = None
        self.get_error: Exception | None = None
        self.batch_error_once: Exception | None = None
        self.apply_then_raise_once: Exception | None = None

    def documents(self):
        return self

    def get(self, documentId: str, **_kwargs):
        self.get_calls.append(documentId)

        def _exec():
            if self.get_error is not None:
                raise self.get_error
            if documentId not in self.docs_by_id:
                raise _http_error(404, f"Document {documentId} not found")
            return copy.deepcopy(self.docs_by_id[documentId])

        return _FakeReq(_exec)

    def batchUpdate(self, documentId: str, body: dict):
        def _exec():
            if callable(self.on_before_batch):
                self.on_before_batch(self, documentId, body)
            if self.batch_error_once is not None:
                err = self.batch_error_once
                self.batch_error_once = None
                raise err
            if documentId not in self.docs_by_id:
                raise _http_error(404, "notFound")
            doc = self.docs_by_id[documentId]
            wc = body.get("writeControl") or {}
            req_rev = wc.get("requiredRevisionId")
            if not req_rev or req_rev != doc.get("revisionId"):
                raise _http_error(
                    400,
                    f"FAILED_PRECONDITION: requiredRevisionId {req_rev!r} does not match current revision {doc.get('revisionId')!r}",
                )
            self.batch_calls.append({"documentId": documentId, "body": copy.deepcopy(body)})
            for req in body.get("requests", []):
                self._apply_one(doc, req)
            self.rev_counter += 1
            doc["revisionId"] = f"rev-{self.rev_counter}"
            _reindex_gdoc(doc)
            if self.apply_then_raise_once is not None:
                err = self.apply_then_raise_once
                self.apply_then_raise_once = None
                raise err
            return {"documentId": documentId, "writeControl": {"requiredRevisionId": doc["revisionId"]}}

        return _FakeReq(_exec)

    def _iter_cell_paras(self, doc: dict):
        for block in doc["body"]["content"]:
            if "paragraph" in block:
                yield block["paragraph"], set()
            elif "table" in block:
                for row in block["table"]["tableRows"]:
                    for cell in row["tableCells"]:
                        last_p = cell["content"][-1]["paragraph"]
                        for c_block in cell["content"]:
                            p = c_block["paragraph"]
                            yield p, ({p["elements"][-1]["endIndex"] - 1} if p is last_p else set())

    def _apply_one(self, doc: dict, req: dict) -> None:
        if "deleteContentRange" in req:
            r = req["deleteContentRange"]["range"]
            s, e = r["startIndex"], r["endIndex"]
            protected = _flat_cell_boundary_indices(doc)
            for idx in range(s, e):
                if idx in protected:
                    raise _http_error(400, f"Cannot delete mandatory newline inside table cell at {idx}")
            self._delete_range(doc, s, e)
        elif "insertText" in req:
            loc = req["insertText"]["location"]["index"]
            text = req["insertText"]["text"]
            self._insert_text(doc, loc, text)
        elif "updateTextStyle" in req:
            r = req["updateTextStyle"]["range"]
            self._update_style(doc, r["startIndex"], r["endIndex"], req["updateTextStyle"]["textStyle"], req["updateTextStyle"]["fields"])
        elif "updateParagraphStyle" in req:
            pass
        _reindex_gdoc(doc)

    def _delete_range(self, doc: dict, s: int, e: int) -> None:
        for block in doc["body"]["content"]:
            if "table" not in block:
                continue
            for row in block["table"]["tableRows"]:
                for cell in row["tableCells"]:
                    c_blocks = cell["content"]
                    for cb in c_blocks:
                        new_elems = []
                        for elem in cb["paragraph"]["elements"]:
                            es, ee = elem["startIndex"], elem["endIndex"]
                            txt = elem["textRun"]["content"]
                            if ee <= s or es >= e:
                                new_elems.append(elem)
                                continue
                            keep_left = _utf16_slice(txt, 0, max(0, s - es))
                            keep_right = _utf16_slice(txt, max(0, e - es), _utf16_len(txt))
                            rem = keep_left + keep_right
                            if rem:
                                ne = copy.deepcopy(elem)
                                ne["textRun"]["content"] = rem
                                new_elems.append(ne)
                        cb["paragraph"]["elements"] = new_elems
                    # Collapse merged paragraphs if internal paragraph newline was deleted.
                    merged_paras = []
                    buf_elems = []
                    for cb in c_blocks:
                        elems = cb["paragraph"]["elements"]
                        buf_elems.extend(elems)
                        joined = "".join(el["textRun"]["content"] for el in elems)
                        if joined.endswith("\n"):
                            merged_paras.append({"paragraph": {"paragraphStyle": cb["paragraph"]["paragraphStyle"], "elements": buf_elems}})
                            buf_elems = []
                    if buf_elems:
                        merged_paras.append({"paragraph": {"paragraphStyle": {}, "elements": buf_elems}})
                    cell["content"] = merged_paras

    def _insert_text(self, doc: dict, loc: int, text: str) -> None:
        # Handle embedded '\n' inside inserted text by splitting paragraphs cleanly when needed.
        for para, _ in self._iter_cell_paras(doc):
            for i, elem in enumerate(para["elements"]):
                es, ee = elem["startIndex"], elem["endIndex"]
                if es <= loc < ee or (loc == ee and i == len(para["elements"]) - 1):
                    rel = loc - es
                    content = elem["textRun"]["content"]
                    new_content = _utf16_slice(content, 0, rel) + text + _utf16_slice(content, rel, _utf16_len(content))
                    elem["textRun"]["content"] = new_content
                    self._split_newlines_in_cells(doc)
                    return
        raise _http_error(400, f"Invalid insertText index {loc}")

    def _split_newlines_in_cells(self, doc: dict) -> None:
        for block in doc["body"]["content"]:
            if "table" not in block:
                continue
            for row in block["table"]["tableRows"]:
                for cell in row["tableCells"]:
                    rebuilt: list[dict] = []
                    for cb in cell["content"]:
                        style = dict(cb["paragraph"]["paragraphStyle"])
                        cur_elems: list[dict] = []
                        for elem in cb["paragraph"]["elements"]:
                            txt = elem["textRun"]["content"]
                            tstyle = elem["textRun"]["textStyle"]
                            while "\n" in txt:
                                before, txt = txt.split("\n", 1)
                                cur_elems.append({"textRun": {"content": before + "\n", "textStyle": dict(tstyle)}})
                                rebuilt.append({"paragraph": {"paragraphStyle": dict(style), "elements": cur_elems}})
                                cur_elems = []
                            if txt:
                                cur_elems.append({"textRun": {"content": txt, "textStyle": dict(tstyle)}})
                        if cur_elems:
                            rebuilt.append({"paragraph": {"paragraphStyle": dict(style), "elements": cur_elems}})
                    cell["content"] = rebuilt

    def _update_style(self, doc: dict, s: int, e: int, new_style: dict, fields_csv: str) -> None:
        fields = [f.strip() for f in fields_csv.split(",") if f.strip()]
        for para, _ in self._iter_cell_paras(doc):
            rebuilt = []
            for elem in para["elements"]:
                es, ee = elem["startIndex"], elem["endIndex"]
                txt = elem["textRun"]["content"]
                old_style = elem["textRun"].get("textStyle") or {}
                if ee <= s or es >= e:
                    rebuilt.append(elem)
                    continue
                if s > es:
                    rebuilt.append({"textRun": {"content": _utf16_slice(txt, 0, s - es), "textStyle": copy.deepcopy(old_style)}})
                mid = _utf16_slice(txt, max(0, s - es), min(_utf16_len(txt), e - es))
                merged = copy.deepcopy(old_style)
                for fk in fields:
                    if fk in new_style:
                        merged[fk] = copy.deepcopy(new_style[fk])
                    else:
                        merged.pop(fk, None)
                rebuilt.append({"textRun": {"content": mid, "textStyle": merged}})
                if e < ee:
                    rebuilt.append({"textRun": {"content": _utf16_slice(txt, e - es, _utf16_len(txt)), "textStyle": copy.deepcopy(old_style)}})
            para["elements"] = [el for el in rebuilt if el["textRun"]["content"]]


def _utf16_slice(s: str, start_u16: int, end_u16: int) -> str:
    raw = s.encode("utf-16-le")
    return raw[start_u16 * 2 : end_u16 * 2].decode("utf-16-le")


class FakeDriveService:
    def __init__(self, metadata_by_id: dict[str, dict] | None = None, media_by_id: dict[str, bytes] | None = None):
        self.metadata_by_id = metadata_by_id or {}
        self.media_by_id = media_by_id or {}
        self.export_calls = 0
        self.get_media_calls: list[str] = []
        self.update_calls: list[dict] = []
        self.delete_calls: list[dict] = []

    def files(self):
        return self

    def list(self, **kwargs):
        query = str(kwargs.get("q") or "")
        parent_ids = re.findall(r"'([^']+)' in parents", query)

        def _exec():
            files = []
            for value in self.metadata_by_id.values():
                if value.get("trashed"):
                    continue
                parents = value.get("parents") or []
                if parent_ids and not any(parent_id in parents for parent_id in parent_ids):
                    continue
                files.append(dict(value))
            return {"files": files}

        return _FakeReq(_exec)

    def get(self, fileId: str, **_kwargs):
        def _exec():
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            return copy.deepcopy(self.metadata_by_id[fileId])

        return _FakeReq(_exec)

    def get_media(self, fileId: str, **_kwargs):
        self.get_media_calls.append(fileId)
        return types.SimpleNamespace(data=self.media_by_id.get(fileId, b""))

    def export(self, **_kwargs):
        self.export_calls += 1
        raise AssertionError("Drive export() must never be used on native Google Docs indexes")

    def update(self, fileId: str, body=None, media_body=None, **_kwargs):
        def _exec():
            if media_body is not None:
                data = getattr(media_body, "data", None)
                if data is None and getattr(media_body, "_fd", None) is not None:
                    media_body._fd.seek(0)
                    data = media_body._fd.read()
                self.media_by_id[fileId] = data
            if isinstance(body, dict) and body.get("trashed") is True and fileId in self.metadata_by_id:
                self.metadata_by_id[fileId]["trashed"] = True
            self.update_calls.append({"fileId": fileId, "body": copy.deepcopy(body), "media_body": bool(media_body)})
            return dict(self.metadata_by_id.get(fileId, {"id": fileId}))

        return _FakeReq(_exec)

    def delete(self, fileId: str, **_kwargs):
        self.delete_calls.append({"fileId": fileId})
        self.metadata_by_id.pop(fileId, None)
        return _FakeReq(lambda: None)


@pytest.fixture
def gdoc_env(tmp_path, monkeypatch):
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", False)
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "9e4a1c7f20b58d3e6149a0c2f7e83d5b1048c9a2f6e3d17059b2c4e8a6f1d307")
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}},
            "G9": {"1": {"folder_id": "g9-p1", "index_file_id": "g9-i1"}},
        },
    )
    return state_path, undo_path


# --------------------------------------------------------------------------- #
# 1. Metadata validation & MIME dispatch (Google Docs + DOCX + wrong MIME)
# --------------------------------------------------------------------------- #
def test_metadata_validation_accepts_gdoc_and_docx_rejects_invalid(gdoc_env, monkeypatch):
    import googleapiclient.http as ghttp

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", lambda fh, req: types.SimpleNamespace(next_chunk=lambda: (fh.write(req.data), True)))

    buf = io.BytesIO()
    d = docx.Document()
    tbl = d.add_table(rows=1, cols=5)
    for c, h in zip(tbl.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r = tbl.add_row().cells
    r[0].text, r[1].text, r[4].text = "1", "10/10/2026", "Link"
    d.save(buf)

    fake_docs = FakeGoogleDocsService({"g10-i1": build_synthetic_gdoc(doc_id="g10-i1")})
    fake_drive = FakeDriveService(
        metadata_by_id={
            "g10-i1": {"id": "g10-i1", "name": "G10 Index", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False},
            "g9-i1": {"id": "g9-i1", "name": "G9.docx", "mimeType": DOCX_MIME, "parents": ["g9-p1"], "trashed": False},
            "bad-pdf": {"id": "bad-pdf", "name": "Index.pdf", "mimeType": "application/pdf", "parents": ["g10-p1"], "trashed": False},
            "wrong-parent": {"id": "wrong-parent", "name": "Other Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["other"], "trashed": False},
            "in-trash": {"id": "in-trash", "name": "Trashed Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": True},
        },
        media_by_id={"g9-i1": buf.getvalue()},
    )
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 10, 10, 9, 0), key="r1")

    gdoc_res = docx_updater.update_docx_in_drive(
        fake_drive, "g10-p1", rec, "https://drive.google.com/file/d/V1/view", 1,
        index_file_id="g10-i1", docs=fake_docs, operation_id="op1",
    )
    assert gdoc_res["status"] == "updated" and gdoc_res["index_kind"] == "google_doc"
    assert fake_drive.export_calls == 0 and fake_drive.get_media_calls == []

    docx_res = docx_updater.update_docx_in_drive(
        fake_drive, "g9-p1", rec, "https://drive.google.com/file/d/V2/view", 1,
        index_file_id="g9-i1", operation_id="op2",
    )
    assert docx_res["status"] == "updated" and docx_res["index_kind"] == "docx"

    for bad_id in ("bad-pdf", "wrong-parent", "in-trash", "missing-404"):
        with pytest.raises((ValueError, HttpError)):
            docx_updater.update_docx_in_drive(
                fake_drive, "g10-p1", rec, "https://drive.google.com/file/d/V3/view", 1,
                index_file_id=bad_id, docs=fake_docs,
            )


def test_get_docs_service_reuses_google_drive_credentials(tmp_path, monkeypatch):
    built: list[tuple] = []
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "service_account")
    sa = tmp_path / "sa.json"
    sa.write_text('{"type":"service_account"}', encoding="utf-8")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", sa)

    with patch("drive_api.service_account.Credentials.from_service_account_file", return_value=types.SimpleNamespace(valid=True)) as cred_fn, \
         patch("drive_api.AuthorizedHttp", side_effect=lambda c, h: ("auth_http", c)), \
         patch("drive_api.build", side_effect=lambda api, ver, **kw: built.append((api, ver, kw)) or "DOCS_SVC"):
        svc = drive_api.get_docs_service({"code": "G10"})

    assert svc == "DOCS_SVC"
    assert built == [("docs", "v1", {"http": ("auth_http", cred_fn.return_value), "cache_discovery": False})]
    assert cred_fn.call_args.kwargs["scopes"] == config.GOOGLE_SCOPES


# --------------------------------------------------------------------------- #
# 2. Reading, duplicate rejection, hyperlink styling, readback, formatting preservation
# --------------------------------------------------------------------------- #
def test_gdoc_hyperlink_insert_preserves_formatting_and_supports_unicode_and_continuation_table(gdoc_env):
    doc = build_synthetic_gdoc(
        doc_id="g10-i1",
        revision_id="rev-50",
        title="📹 Chemistry Sessions 🚀",
        tables_spec=[
            {
                "header": ["Session #", "Date", "Day", "Content", "Link"],
                "link_style": {"weightedFontFamily": {"fontFamily": "Arial"}, "fontSize": {"magnitude": 11, "unit": "PT"}},
                "rows": [
                    ("1", "1/10/2026", "Thursday", "Topic 🧪 1", "Link"),
                ],
            },
            {
                "header": None,  # Headerless continuation table!
                "link_style": {"weightedFontFamily": {"fontFamily": "Arial"}, "fontSize": {"magnitude": 11, "unit": "PT"}},
                "rows": [
                    ("26", "10-10", "Saturday", "Part 2 Note ✨", _make_cell([("", {})])),  # Empty link cell!
                    ("27", "10-11", "Sunday", "Unrelated Row", "Pending"),
                ],
            },
        ],
        trailing_note="Unrelated footer note MUST remain untouched!",
    )
    docs_svc = FakeGoogleDocsService({"g10-i1": doc})
    drive_svc = FakeDriveService({
        "g10-i1": {"id": "g10-i1", "name": "Records", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False}
    })
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 10, 10, 9, 0), key="rec-26")
    url = "https://drive.google.com/file/d/VID26/view"

    # Insert into row 26 inside table 2 (originally empty cell with preceding UTF-16 emojis!)
    res = docx_updater.update_docx_in_drive(
        drive_svc, "g10-p1", rec, url, 26, index_file_id="g10-i1", docs=docs_svc, operation_id="op-26",
    )
    assert res["status"] == "updated"
    assert res["row_label"] == "table 2, row 1"
    assert res["pre_revision_id"] == "rev-50"
    assert res["post_revision_id"] != "rev-50"

    # Verify unrelated rows and footer note preserved 100%, and target cell has exact #1155CC + underline + link
    live_doc = docs_svc.docs_by_id["g10-i1"]
    assert "Unrelated footer note MUST remain untouched!" in live_doc["body"]["content"][-1]["paragraph"]["elements"][0]["textRun"]["content"]
    t2_rows = live_doc["body"]["content"][2]["table"]["tableRows"]
    assert gdocs_updater._cell_raw_text(t2_rows[1]["tableCells"][4]) == "Pending"
    assert gdocs_updater._cell_links(t2_rows[1]["tableCells"][4]) == []
    target_cell = t2_rows[0]["tableCells"][4]
    assert gdocs_updater._cell_raw_text(target_cell) == "Link"
    assert gdocs_updater._cell_links(target_cell) == [url]
    link_run_style = target_cell["content"][0]["paragraph"]["elements"][0]["textRun"]["textStyle"]
    assert link_run_style["link"] == {"url": url}
    assert link_run_style["underline"] is True
    assert link_run_style["foregroundColor"]["color"]["rgbColor"]["blue"] > 0.7

    # Also test Session 1 preserves Arial 11pt
    res_s1 = docx_updater.update_docx_in_drive(
        drive_svc, "g10-p1", rec, "https://drive.google.com/file/d/VID1/view", 1,
        index_file_id="g10-i1", docs=docs_svc, operation_id="op-1",
    )
    assert res_s1["status"] == "updated"
    s1_cell = docs_svc.docs_by_id["g10-i1"]["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][4]
    s1_style = s1_cell["content"][0]["paragraph"]["elements"][0]["textRun"]["textStyle"]
    assert s1_style["weightedFontFamily"] == {"fontFamily": "Arial"}
    assert s1_style["fontSize"] == {"magnitude": 11, "unit": "PT"}

    # Already linked -> idempotent status; different URL -> conflict without mutating!
    batch_before = len(docs_svc.batch_calls)
    assert docx_updater.update_docx_in_drive(drive_svc, "g10-p1", rec, url, 26, index_file_id="g10-i1", docs=docs_svc)["status"] == "already_linked"
    assert docx_updater.update_docx_in_drive(drive_svc, "g10-p1", rec, url + "X", 26, index_file_id="g10-i1", docs=docs_svc)["status"] == "conflict"
    assert len(docs_svc.batch_calls) == batch_before


def test_duplicate_sessions_and_readback_failure_are_rejected(gdoc_env):
    dup_doc = build_synthetic_gdoc(
        doc_id="g10-i1",
        tables_spec=[{
            "header": ["Session #", "Date", "Day", "Content", "Link"],
            "rows": [
                ("5", "1/10/2026", "Thu", "A", "Link"),
                ("5", "2/10/2026", "Fri", "B", "Link"),
            ],
        }],
    )
    docs_svc = FakeGoogleDocsService({"g10-i1": dup_doc})
    drive_svc = FakeDriveService({"g10-i1": {"id": "g10-i1", "name": "Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False}})
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 10, 1, 9, 0), key="r5")

    res = docx_updater.update_docx_in_drive(drive_svc, "g10-p1", rec, "https://drive.google.com/file/d/V5/view", 5, index_file_id="g10-i1", docs=docs_svc)
    assert res["status"] == "ambiguous"
    assert docs_svc.batch_calls == []

    # Simulate readback verification failing (link silently dropped on readback)
    one_doc = build_synthetic_gdoc(doc_id="g10-i1")
    docs_bad_rb = FakeGoogleDocsService({"g10-i1": one_doc})
    with patch.object(gdocs_updater, "verify_google_doc_index_link", return_value=(False, "", [], "", "", "")):
        with pytest.raises(RuntimeError, match="could not be verified after write"):
            docx_updater.update_docx_in_drive(
                drive_svc, "g10-p1", rec, "https://drive.google.com/file/d/V1/view", 1,
                index_file_id="g10-i1", docs=docs_bad_rb,
            )


# --------------------------------------------------------------------------- #
# 3. Concurrency protection (writeControl.requiredRevisionId) & timeouts
# --------------------------------------------------------------------------- #
def test_concurrent_edit_rejects_stale_write_and_rereads_never_retries(gdoc_env):
    doc = build_synthetic_gdoc(doc_id="g10-i1", revision_id="rev-10")
    docs_svc = FakeGoogleDocsService({"g10-i1": doc})
    drive_svc = FakeDriveService({"g10-i1": {"id": "g10-i1", "name": "Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False}})
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 10, 10, 9, 0), key="r1")

    def _race_editor(svc, _doc_id, _body):
        # Concurrent editor alters paragraph above table & advances revision before batchUpdate executes!
        svc.docs_by_id["g10-i1"]["revisionId"] = "rev-11"
        svc.docs_by_id["g10-i1"]["body"]["content"][0]["paragraph"]["elements"][0]["textRun"]["content"] = "Edited title by human!\n"
        _reindex_gdoc(svc.docs_by_id["g10-i1"])

    docs_svc.on_before_batch = _race_editor

    get_before = len(docs_svc.get_calls)
    with pytest.raises(gdocs_updater.ConcurrentDocumentEditError, match="stale write rejected"):
        docx_updater.update_docx_in_drive(
            drive_svc, "g10-p1", rec, "https://drive.google.com/file/d/V1/view", 1,
            index_file_id="g10-i1", docs=docs_svc,
        )
    # Must read before write AND reread after revision rejection, while applying zero writes!
    assert len(docs_svc.get_calls) == get_before + 2
    assert docs_svc.batch_calls == []


def test_write_timeout_after_apply_reconciles_via_reread_and_before_apply_fails_closed(gdoc_env):
    doc1 = build_synthetic_gdoc(doc_id="g10-i1", revision_id="rev-20")
    docs_applied = FakeGoogleDocsService({"g10-i1": doc1})
    docs_applied.apply_then_raise_once = TimeoutError("read timed out after commit")
    drive_svc = FakeDriveService({"g10-i1": {"id": "g10-i1", "name": "Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False}})
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 10, 10, 9, 0), key="r1")
    url = "https://drive.google.com/file/d/V1/view"

    res = docx_updater.update_docx_in_drive(drive_svc, "g10-p1", rec, url, 1, index_file_id="g10-i1", docs=docs_applied, operation_id="op-to")
    assert res["status"] == "updated" and len(docs_applied.batch_calls) == 1

    # Timeout BEFORE commit did not write anything -> must fail closed, never blindly retry!
    doc2 = build_synthetic_gdoc(doc_id="g10-i1", revision_id="rev-30")
    docs_unapplied = FakeGoogleDocsService({"g10-i1": doc2})
    docs_unapplied.batch_error_once = TimeoutError("connect timed out")
    with pytest.raises(RuntimeError, match="refusing blind retry"):
        docx_updater.update_docx_in_drive(drive_svc, "g10-p1", rec, url, 1, index_file_id="g10-i1", docs=docs_unapplied)
    assert docs_unapplied.batch_calls == []


# --------------------------------------------------------------------------- #
# 4. Authenticated Undo, row tampering/moved/blank, human edit protection, safe failures & retries
# --------------------------------------------------------------------------- #
def _setup_completed_gdoc_lifecycle(state_path: Path, undo_path: Path, *, empty_link_cell: bool = False):
    doc = build_synthetic_gdoc(
        doc_id="g10-i1",
        revision_id="rev-1",
        tables_spec=[{
            "header": ["Session #", "Date", "Day", "Content", "Link"],
            "rows": [
                ("1", "10/10/2026", "Saturday", "Lesson 1", _make_cell([("", {})]) if empty_link_cell else "Link"),
                ("", "18/10/2026", "Sunday", "Date Only Row", "Link"),
            ],
        }],
    )
    docs_svc = FakeGoogleDocsService({"g10-i1": doc})
    op_id = "op-gdoc-1"
    vid_id = "VID_GDOC_1"
    url = f"https://drive.google.com/file/d/{vid_id}/view"
    rec = Recording(
        meeting_id="m1", meeting_uuid="u1", topic="G10 Organic", host_email="t@example.com",
        start_time=datetime(2026, 10, 10, 9, 0, tzinfo=timezone.utc),
        duration_min=60, file_id="REC_GDOC", file_size=1234,
        download_url="https://zoom.invalid/1", recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)
    vid_proof = create_ownership_proof(
        file_id=vid_id, operation_id=op_id, destination_folder_id="g10-p1", created_at="2026-10-10T09:00:00+00:00",
    )
    drive_svc = FakeDriveService({
        "g10-i1": {"id": "g10-i1", "name": "G10 Course Doc", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False},
        vid_id: {
            "id": vid_id, "name": fname, "size": "1234", "mimeType": "video/mp4",
            "webViewLink": url, "parents": ["g10-p1"], "trashed": False,
            "appProperties": build_drive_app_properties(op_id, "g10-p1"),
        },
    })
    state = StateStore(state_path)
    undo = UndoStore(undo_path)
    bot = _FakeBot()
    grade_folder = {"name": "IGCSE", "code": "G10"}
    folder = {"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"}
    dest = {"grade": "G10", "part_number": 1, "session_number": 1, "within_part_session": 1, "folder_id": "g10-p1", "index_file_id": "g10-i1", "destination_key": "G10:P1"}

    with patch.object(upload_lifecycle, "upload_recording", return_value={
        "id": vid_id, "created": True, "existing": False,
        "ownership_verified": True, "ownership_proof": vid_proof,
        "webViewLink": url,
    }):
        ok = upload_lifecycle.complete_destination(
            bot=bot, drive=drive_svc, zoom=object(), rec=rec, grade_folder=grade_folder,
            folder=folder, destination=dest, session_num=1, filename=fname,
            state_store=state, undo=undo, docs=docs_svc,
        )
    assert ok is True
    return drive_svc, docs_svc, state, undo, bot, rec, fname, vid_id, url


@pytest.mark.parametrize("empty_link_cell", [False, True])
def test_legitimate_gdoc_undo_restores_only_intended_cell_and_trashes_owned_video(gdoc_env, empty_link_cell):
    state_path, undo_path = gdoc_env
    drive_svc, docs_svc, state, undo, bot, rec, _, vid_id, url = _setup_completed_gdoc_lifecycle(
        state_path, undo_path, empty_link_cell=empty_link_cell,
    )
    entry = undo.recent()[0]
    assert entry["index_kind"] == "google_doc"
    assert verify_entry_index_undo_authorization(entry).ok is True

    docs_svc.batch_calls.clear()
    with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
         patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
        undo_admin._handle_undo_yes(bot, entry["id"])

    assert len(docs_svc.batch_calls) == 1
    assert docs_svc.batch_calls[0]["body"]["writeControl"]["requiredRevisionId"] == entry["gdoc_post_revision_id"]
    target_cell = docs_svc.docs_by_id["g10-i1"]["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][4]
    assert gdocs_updater._cell_links(target_cell) == []
    assert gdocs_updater._cell_raw_text(target_cell) == ("" if empty_link_cell else "Link")
    assert "Unrelated" not in gdocs_updater._cell_raw_text(target_cell)
    assert docs_svc.docs_by_id["g10-i1"]["body"]["content"][-1]["paragraph"]["elements"][0]["textRun"]["content"].startswith("Teacher Note")
    assert drive_svc.metadata_by_id[vid_id]["trashed"] is True
    assert UndoStore(undo_path).get(entry["id"])["undone"] is True
    assert StateStore(state_path).get_destination("REC_GDOC", "G10:P1") is None


def test_gdoc_undo_rejects_manual_edits_moved_blank_or_ambiguous_rows_without_trashing_video(gdoc_env):
    state_path, undo_path = gdoc_env
    drive_svc, docs_svc, state, undo, bot, _, _, vid_id, _ = _setup_completed_gdoc_lifecycle(state_path, undo_path)
    entry = undo.recent()[0]
    snapshot_doc = copy.deepcopy(docs_svc.docs_by_id["g10-i1"])

    def _run_undo_and_assert_blocked():
        docs_svc.batch_calls.clear()
        drive_svc.update_calls.clear()
        with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
             patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
            undo_admin._handle_undo_yes(bot, entry["id"])
        assert docs_svc.batch_calls == []
        assert drive_svc.update_calls == []
        assert drive_svc.metadata_by_id[vid_id]["trashed"] is False
        assert UndoStore(undo_path).get(entry["id"])["undone"] is False

    # 1. Human manually adds text/note inside the target Link cell -> MUST NOT overwrite or trash video
    doc1 = copy.deepcopy(snapshot_doc)
    doc1["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][4]["content"][0]["paragraph"]["elements"].append(
        {"textRun": {"content": " (edited by teacher)", "textStyle": {}}}
    )
    docs_svc.docs_by_id["g10-i1"] = _reindex_gdoc(doc1)
    _run_undo_and_assert_blocked()

    # 2. Session cell blanked out after upload -> rejected
    doc2 = copy.deepcopy(snapshot_doc)
    doc2["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][0] = _make_cell([("", {})])
    docs_svc.docs_by_id["g10-i1"] = _reindex_gdoc(doc2)
    _run_undo_and_assert_blocked()

    # 3. Session cell changed (1 -> 99) -> rejected
    doc3 = copy.deepcopy(snapshot_doc)
    doc3["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][0] = _make_cell([("99", {})])
    docs_svc.docs_by_id["g10-i1"] = _reindex_gdoc(doc3)
    _run_undo_and_assert_blocked()

    # 4. Row moved (inserted blank row before row 1) -> rejected
    doc4 = copy.deepcopy(snapshot_doc)
    doc4["body"]["content"][1]["table"]["tableRows"].insert(1, {
        "tableCells": [_make_cell([("0", {})]), _make_cell([("9/10", {})]), _make_cell([("", {})]), _make_cell([("", {})]), _make_cell([("Link", {})])]
    })
    docs_svc.docs_by_id["g10-i1"] = _reindex_gdoc(doc4)
    _run_undo_and_assert_blocked()

    # 5. Duplicate session 1 row added later -> rejected
    doc5 = copy.deepcopy(snapshot_doc)
    doc5["body"]["content"][1]["table"]["tableRows"].append({
        "tableCells": [_make_cell([("1", {})]), _make_cell([("12/10", {})]), _make_cell([("", {})]), _make_cell([("", {})]), _make_cell([("Link", {})])]
    })
    docs_svc.docs_by_id["g10-i1"] = _reindex_gdoc(doc5)
    _run_undo_and_assert_blocked()


def test_failed_gdoc_undo_never_trashes_video_and_retry_is_idempotent(gdoc_env):
    state_path, undo_path = gdoc_env
    drive_svc, docs_svc, state, undo, bot, _, _, vid_id, _ = _setup_completed_gdoc_lifecycle(state_path, undo_path)
    entry = undo.recent()[0]

    # Failure 1: Google Docs batchUpdate returns 500 -> video MUST stay untouched!
    docs_svc.batch_error_once = _http_error(500, "internal")
    with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
         patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
        undo_admin._handle_undo_yes(bot, entry["id"])
    assert drive_svc.metadata_by_id[vid_id]["trashed"] is False
    assert UndoStore(undo_path).get(entry["id"])["undone"] is False

    # Failure 2: Google Docs Undo succeeds, THEN Drive trash raises 500 -> entry records index reverted, retry finishes cleanly without re-calling batchUpdate!
    docs_svc.batch_calls.clear()
    orig_drive_update = drive_svc.update
    fail_once = {"flag": True}

    def _flaky_drive_update(fileId, **kw):
        if fail_once["flag"] and fileId == vid_id:
            fail_once["flag"] = False
            raise _http_error(503, "transient")
        return orig_drive_update(fileId, **kw)

    drive_svc.update = _flaky_drive_update
    with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
         patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
        undo_admin._handle_undo_yes(bot, entry["id"])
    assert len(docs_svc.batch_calls) == 1
    assert drive_svc.metadata_by_id[vid_id]["trashed"] is False
    mid_entry = UndoStore(undo_path).get(entry["id"])
    assert mid_entry["undone"] is False and mid_entry["index_action_status"] == "reverted"
    assert verify_entry_index_action_receipt(mid_entry).ok is True

    # Retry Undo -> skips duplicate Docs batchUpdate and safely completes video trash!
    docs_svc.batch_calls.clear()
    with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
         patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
        undo_admin._handle_undo_yes(bot, entry["id"])
    assert docs_svc.batch_calls == []
    assert drive_svc.metadata_by_id[vid_id]["trashed"] is True
    assert UndoStore(undo_path).get(entry["id"])["undone"] is True


def test_gdoc_undo_timeout_after_revert_reconciles_idempotently_on_retry(gdoc_env):
    state_path, undo_path = gdoc_env
    drive_svc, docs_svc, _, undo, bot, _, _, vid_id, _ = _setup_completed_gdoc_lifecycle(state_path, undo_path)
    entry = undo.recent()[0]

    # Timeout raised AFTER Google Docs actually applied revert!
    docs_svc.apply_then_raise_once = TimeoutError("timed out after revert commit")
    docs_svc.batch_calls.clear()
    with patch.object(undo_admin, "get_drive_service", return_value=drive_svc), \
         patch.object(undo_admin, "get_docs_service", return_value=docs_svc):
        undo_admin._handle_undo_yes(bot, entry["id"])

    # Reread confirmed already_reverted -> safely proceeded without second batchUpdate!
    assert len(docs_svc.batch_calls) == 1
    assert drive_svc.metadata_by_id[vid_id]["trashed"] is True
    assert UndoStore(undo_path).get(entry["id"])["undone"] is True


def test_proof_cross_kind_mismatch_and_backup_restore_sanitization(gdoc_env):
    state_path, undo_path = gdoc_env
    drive_svc, docs_svc, state, undo, _, _, _, _, _ = _setup_completed_gdoc_lifecycle(state_path, undo_path)
    entry = undo.recent()[0]

    # Live metadata switched from Google Doc to binary DOCX must fail closed for a Google Docs Undo entry!
    drive_svc.metadata_by_id["g10-i1"]["mimeType"] = DOCX_MIME
    res_mismatch = verify_and_revert_docx_in_drive(drive_svc, entry, docs=docs_svc)
    assert res_mismatch.ok is False and res_mismatch.outcome == DocxRevertOutcome.VERIFICATION_FAILED

    # Tampered restored Undo entry with forged gdoc_undo_proof or index_action_status is sanitized & non-destructive
    drive_svc.metadata_by_id["g10-i1"]["mimeType"] = GOOGLE_DOC_MIME
    tampered_undo = copy.deepcopy(entry)
    tampered_undo["gdoc_undo_proof"]["link"] = "https://evil.example/vid"
    tampered_undo["index_action_status"] = "reverted"
    tampered_undo["index_action_receipt"] = {"schema_version": 1, "purpose": "zoom_drive_index_action_receipt_v1", "hmac": "0" * 64}
    state_bytes = json.dumps({"REC_GDOC": state.get("REC_GDOC")}).encode("utf-8")
    undo_bytes = json.dumps([tampered_undo]).encode("utf-8")
    import hashlib
    manifest = create_backup_manifest(
        state_sha256=hashlib.sha256(state_bytes).hexdigest(),
        undo_sha256=hashlib.sha256(undo_bytes).hexdigest(),
        created_at="2026-10-10T10:00:00+00:00",
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("processed.json", state_bytes)
        zf.writestr("undo_history.json", undo_bytes)
        zf.writestr("backup_manifest.json", json.dumps(manifest))

    restore_res = backup_restore.restore_backup_archive(buf.getvalue(), state_path, undo_path, filename="b.zip")
    assert restore_res.outcome == backup_restore.RestoreOutcome.SUCCESS
    restored = UndoStore(undo_path).get(tampered_undo["id"])
    assert "gdoc_undo_proof" not in restored
    assert "index_action_status" not in restored and "index_action_receipt" not in restored
    assert verify_entry_gdoc_undo_authorization(restored).ok is False


# --------------------------------------------------------------------------- #
# 5. /run & /multi full lifecycle with native Google Docs + health check
# --------------------------------------------------------------------------- #
def test_run_pipeline_and_multi_upload_work_with_native_google_docs(gdoc_env, monkeypatch):
    state_path, undo_path = gdoc_env
    rec = Recording(
        meeting_id="m-run", meeting_uuid="u-run", topic="G10 Lesson 1", host_email="t@example.com",
        start_time=datetime(2026, 10, 10, 9, 0, tzinfo=timezone.utc),
        duration_min=30, file_id="REC_RUN", file_size=4096,
        download_url="https://zoom.invalid/run", recording_type="shared_screen_with_speaker_view",
    )
    docs_svc = FakeGoogleDocsService({
        "g10-i1": build_synthetic_gdoc(doc_id="g10-i1"),
        "g9-i1": build_synthetic_gdoc(doc_id="g9-i1"),
    })
    drive_svc = FakeDriveService({
        "g10-p1": {"id": "g10-p1", "mimeType": "application/vnd.google-apps.folder", "trashed": False},
        "g9-p1": {"id": "g9-p1", "mimeType": "application/vnd.google-apps.folder", "trashed": False},
        "g10-i1": {"id": "g10-i1", "name": "G10 Index", "mimeType": GOOGLE_DOC_MIME, "parents": ["g10-p1"], "trashed": False},
        "g9-i1": {"id": "g9-i1", "name": "G9 Index", "mimeType": GOOGLE_DOC_MIME, "parents": ["g9-p1"], "trashed": False},
    })

    def _fake_upload(drive, zoom, recording, folder, session_num, **_kw):
        vid = f"VID_{folder['code']}_{session_num}"
        url = f"https://drive.google.com/file/d/{vid}/view"
        op_id = f"op-{folder['code']}-{session_num}"
        proof = create_ownership_proof(file_id=vid, operation_id=op_id, destination_folder_id=folder["id"], created_at="2026-10-10T09:00:00+00:00")
        drive.metadata_by_id[vid] = {
            "id": vid, "name": build_drive_filename(recording, folder["code"], session_num),
            "size": str(recording.file_size), "mimeType": "video/mp4", "webViewLink": url,
            "parents": [folder["id"]], "trashed": False, "appProperties": build_drive_app_properties(op_id, folder["id"]),
        }
        return {**drive.metadata_by_id[vid], "created": True, "existing": False, "ownership_verified": True, "ownership_proof": proof}

    monkeypatch.setattr(config, "ENABLE_VIDEO_METADATA", False)
    monkeypatch.setattr(config, "ENABLE_THUMBNAILS", False)
    bot = _FakeBot(decisions=[ApprovalDecision("upload", "1")], session_choices=[1])

    with patch.object(standard_upload, "ZoomClient") as zcls, \
         patch.object(standard_upload, "get_drive_service", return_value=drive_svc), \
         patch.object(drive_api, "get_docs_service", return_value=docs_svc), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=_fake_upload):
        zcls.return_value.iter_recordings.return_value = [rec]
        up, sk, fl = standard_upload.run_pipeline(bot, 7)

    assert (up, sk, fl) == (1, 0, 0)
    assert gdocs_updater._cell_links(docs_svc.docs_by_id["g10-i1"]["body"]["content"][1]["table"]["tableRows"][1]["tableCells"][4]) == [
        "https://drive.google.com/file/d/VID_G10_1/view"
    ]

    # Verify /multi upload updates the second Grade native Google Doc too!
    import multi_upload
    rec2 = Recording(
        meeting_id="m-multi", meeting_uuid="u-multi", topic="Combined Session", host_email="t@example.com",
        start_time=datetime(2026, 10, 11, 9, 0, tzinfo=timezone.utc),
        duration_min=30, file_id="REC_MULTI", file_size=4096,
        download_url="https://zoom.invalid/multi", recording_type="shared_screen_with_speaker_view",
    )
    bot._sessions = [2]
    state_store = StateStore(state_path)
    undo_store = UndoStore(undo_path)
    with patch.object(multi_upload, "get_drive_service", return_value=drive_svc), \
         patch.object(drive_api, "get_docs_service", return_value=docs_svc), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=_fake_upload):
        assert multi_upload._multi_upload_one_folder(bot, rec2, "2", False, state_store, undo_store, object()) is True
    assert gdocs_updater._cell_links(docs_svc.docs_by_id["g9-i1"]["body"]["content"][1]["table"]["tableRows"][2]["tableCells"][4]) == [
        "https://drive.google.com/file/d/VID_G9_2/view"
    ]

    # Health & readiness explicitly validate Google Docs + DOCX index support
    ok_idx, msg_idx = health_check.check_index_support()
    assert ok_idx is True and "google docs" in msg_idx.lower()
    with patch.object(drive_api, "get_drive_service", return_value=drive_svc), \
         patch.object(drive_api, "get_docs_service", return_value=docs_svc):
        ok_api, msg_api = health_check.check_google_api()
    assert ok_api is True and "2 google_doc" in msg_api
