"""
docx_updater.py - update and safely revert course-records indexes in Google Drive.

Supports both:
- Native Google Docs (`application/vnd.google-apps.document`) via Google Docs API v1
  (`gdocs_updater.py`) without converting or recreating the document IDs.
- Binary Word `.docx` files (`DOCX_MIME`) via `python-docx`.
"""
from __future__ import annotations

import copy
import io
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import docx
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import RGBColor
from docx.text.run import Run
from lxml import etree

import config
from gdocs_updater import (
    ConcurrentDocumentEditError,
    DOCX_MIME,
    GOOGLE_DOC_MIME,
    LinkResult,
    SUPPORTED_INDEX_MIMES,
    TableCols as _Cols,
    columns_from_header as _columns_from_header,
    count_identity_matches_in_tables,
    date_matches as _date_matches,
    document_layout_from_rows,
    find_matching_rows_in_tables,
    is_header_row as _is_header_row,
    is_session_header as _is_session_header,
    norm_text as _norm,
    revert_google_doc_in_drive,
    session_matches as _session_matches,
    table_columns_from_rows,
    update_google_doc_in_drive,
    verify_google_doc_index_link,
    verify_target_row_identity_texts,
)

log = logging.getLogger("zoom_to_drive")

# The exact colour Google Docs gives text when you press Ctrl+K and add a link.
GOOGLE_LINK_BLUE = RGBColor(0x11, 0x55, 0xCC)  # #1155CC

# Used for tables that have no header row (e.g. the Crash doc's second table).
DEFAULT_LAYOUT = {"session": 0, "date": 1, "day": 2, "link": None}  # link = last col


# --------------------------------------------------------------------------- #
# Table / row detection
# --------------------------------------------------------------------------- #
def _row_texts(row) -> list[str]:
    return [_norm(c.text) for c in row.cells]


def _docx_rows_grid(doc) -> list[list[list[str]]]:
    return [[[c.text for c in row.cells] for row in table.rows] for table in doc.tables]


def _document_layout(doc) -> _Cols:
    """Column layout taken from the first table that has a real header row."""
    return document_layout_from_rows(_docx_rows_grid(doc))


def _table_columns(table, layout: _Cols) -> tuple[Optional[_Cols], int]:
    """Return (columns, first_data_row_index) for a table, or (None, 0) if unusable."""
    return table_columns_from_rows([[c.text for c in row.cells] for row in table.rows], layout)


_HYPERLINK_XPATH = (
    ".//w:hyperlink | .//w:instrText[contains(., 'HYPERLINK')] "
    "| .//w:fldSimple[contains(@w:instr, 'HYPERLINK')]"
)


def _cell_has_link(cell) -> bool:
    return bool(cell._tc.xpath(_HYPERLINK_XPATH))


def _find_row_with_identity(
    doc,
    session_num: int,
    when: Optional[datetime],
) -> tuple[Optional[object], str, Optional[object], bool, str, str]:
    """Locate exactly one intended Link cell and record how that row was identified."""
    hits, layout = find_matching_rows_in_tables(_docx_rows_grid(doc), session_num, when)
    log.info("Document layout: session_col=%s, date_col=%s, link_col=%s", layout.session, layout.date, layout.link)
    if len(hits) > 1:
        return None, f"ambiguous: {len(hits)} rows match session {session_num}", None, True, "", ""
    if not hits:
        return None, "", None, False, "", ""
    ti, ri, link_col, label, mode, date_text = hits[0]
    cell = doc.tables[ti - 1].rows[ri].cells[link_col]
    if not _cell_has_link(cell):
        return cell, label, None, False, mode, date_text
    return None, label, cell, False, mode, date_text


def _find_row(doc, session_num: int, when: Optional[datetime]):
    """Locate exactly one intended Link cell; return explicit ambiguity when duplicates exist."""
    cell, label, linked_cell, ambiguous, _, _ = _find_row_with_identity(doc, session_num, when)
    return cell, label, linked_cell, ambiguous

# --------------------------------------------------------------------------- #
# Writing the hyperlink
# --------------------------------------------------------------------------- #
def _cell_blocks(cell) -> list:
    """Everything in the cell except its properties (tcPr)."""
    return [el for el in cell._tc if el.tag != qn("w:tcPr")]


def _serialize(el) -> str:
    return etree.tostring(el, encoding="unicode")


def _make_hyperlink(doc, paragraph, url: str, text: str, base_rpr):
    r_id = doc.part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    hyperlink.set(qn("w:history"), "1")

    r = OxmlElement("w:r")
    if base_rpr is not None:
        rpr = copy.deepcopy(base_rpr)
        for tag in ("w:rStyle", "w:color", "w:u"):
            for el in rpr.findall(qn(tag)):
                rpr.remove(el)
        r.append(rpr)
    hyperlink.append(r)
    paragraph._p.append(hyperlink)

    run = Run(r, paragraph)
    run.text = text
    # Google Docs link look: #1155CC + underline.  Set explicitly so it is blue
    # in Word / Docs / LibreOffice whether or not the doc defines "Hyperlink".
    run.font.color.rgb = GOOGLE_LINK_BLUE
    run.font.underline = True
    if any(s.style_id == "Hyperlink" for s in doc.styles):
        r.get_or_add_rPr().style = "Hyperlink"
    return hyperlink


def _write_link(doc, cell, url: str, text: str = "Link") -> list[str]:
    """Replace the cell's content with a blue hyperlink. Returns the old XML."""
    original = [_serialize(el) for el in _cell_blocks(cell)]

    paragraph = cell.paragraphs[0]
    # Keep the cell's own font (Arial 11 etc.) by borrowing the first run's props.
    base_rpr = None
    for r in paragraph._p.iter(qn("w:r")):
        rpr = r.find(qn("w:rPr"))
        if rpr is not None:
            base_rpr = rpr
            break

    # Clear: every block after the first paragraph, and everything in it but pPr.
    for el in _cell_blocks(cell)[1:]:
        cell._tc.remove(el)
    for el in list(paragraph._p):
        if el.tag != qn("w:pPr"):
            paragraph._p.remove(el)

    _make_hyperlink(doc, paragraph, url, text, base_rpr)
    return original


def link_session_in_document(doc, session_num: int, url: str, when: Optional[datetime]) -> LinkResult:
    cell, label, linked_cell, ambiguous, mode, date_text = _find_row_with_identity(doc, session_num, when)
    if ambiguous:
        return LinkResult("ambiguous", label)
    if cell is None and linked_cell is not None:
        targets = _link_targets(doc)
        linked_urls = [
            targets.get(h.get(qn("r:id")))
            for h in linked_cell._tc.xpath(".//w:hyperlink")
        ]
        if url in linked_urls:
            return LinkResult(
                "already_linked",
                f"session {session_num} ({label}) already links to this video",
                row_label=label,
                row_identity_mode=mode,
                row_date_text=date_text,
            )
        return LinkResult(
            "conflict",
            f"session {session_num} ({label}) already contains a different link",
            row_label=label,
            row_identity_mode=mode,
            row_date_text=date_text,
        )
    if cell is None:
        return LinkResult("not_found", f"no row for session {session_num}")
    original = _write_link(doc, cell, url)
    return LinkResult(
        "updated",
        f"session {session_num} ({label})",
        original,
        row_label=label,
        row_identity_mode=mode,
        row_date_text=date_text,
    )

# --------------------------------------------------------------------------- #
# Undo: put the Link cell back exactly as it was
# --------------------------------------------------------------------------- #
_ROW_LABEL_RE = re.compile(r"^table (\d+), row (\d+)$")


def _link_targets(doc) -> dict[str, str]:
    return {rid: rel.target_ref for rid, rel in doc.part.rels.items() if rel.is_external}


def _verify_target_row_identity(
    cols: _Cols,
    cells: list,
    *,
    session_num: Optional[int],
    row_mode: str,
    row_date_text: Optional[str],
) -> bool:
    """Fail-closed check that target row still satisfies the recorded session or date identity."""
    return verify_target_row_identity_texts(
        cols,
        [c.text for c in cells],
        session_num=session_num,
        row_mode=row_mode,
        row_date_text=row_date_text,
    )


def _locate_exact_cell_for_revert(
    doc,
    *,
    row_label: str,
    session_num: Optional[int],
    row_mode: str = "session",
    row_date_text: Optional[str] = None,
):
    """Locate exact target Link cell by saved coordinates and verify unique strict row identity."""
    match = _ROW_LABEL_RE.fullmatch(row_label or "")
    if not match:
        return None
    ti_target, ri_target = int(match.group(1)), int(match.group(2))
    if not (1 <= ti_target <= len(doc.tables)):
        return None
    table = doc.tables[ti_target - 1]
    if not (1 <= ri_target <= len(table.rows)):
        return None
    layout = _document_layout(doc)
    cols, start = _table_columns(table, layout)
    if not cols or (ri_target - 1) < start:
        return None
    cells = table.rows[ri_target - 1].cells
    if cols.link >= len(cells):
        return None
    if not _verify_target_row_identity(
        cols,
        cells,
        session_num=session_num,
        row_mode=row_mode,
        row_date_text=row_date_text,
    ):
        return None
    if count_identity_matches_in_tables(
        _docx_rows_grid(doc),
        session_num=session_num,
        row_mode=row_mode,
        row_date_text=row_date_text,
    ) != 1:
        return None
    return cells[cols.link]


def _restore_tc_from_xml(doc, tc, original_cell_xml: list[str], drop_rids: set[str]) -> None:
    for el in [e for e in tc if e.tag != qn("w:tcPr")]:
        tc.remove(el)
    for xml in original_cell_xml:
        tc.append(parse_xml(xml))
    if not any(e.tag == qn("w:p") for e in tc):
        tc.append(OxmlElement("w:p"))
    for rid in drop_rids:
        try:
            doc.part.drop_rel(rid)
        except Exception:  # pragma: no cover - harmless leftovers
            pass


def revert_link_in_document(
    doc,
    url: str,
    original_cell_xml: list[str],
    *,
    expected_session_num: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_post_cell_xml: Optional[list[str]] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
) -> str:
    """Restore the target cell if it matches expected row, identity, and post-state.

    Returns "reverted", "cell_modified" (when strict post-state/row checks detect edits), or "not_found".
    """
    targets = _link_targets(doc)
    wanted = {rid for rid, t in targets.items() if t == url}
    rid_attr = qn("r:id")

    if expected_row_label is not None or expected_post_cell_xml is not None or expected_row_mode is not None:
        if expected_row_label is None or expected_post_cell_xml is None:
            return "cell_modified"
        mode = expected_row_mode or "session"
        cell = _locate_exact_cell_for_revert(
            doc,
            row_label=expected_row_label,
            session_num=expected_session_num,
            row_mode=mode,
            row_date_text=expected_row_date,
        )
        if cell is None:
            return "cell_modified"
        current_xml = [_serialize(el) for el in _cell_blocks(cell)]
        if current_xml == expected_post_cell_xml:
            cell_wanted = {h.get(rid_attr) for h in cell._tc.iter(qn("w:hyperlink")) if h.get(rid_attr) in wanted}
            if not cell_wanted:
                return "cell_modified"
            _restore_tc_from_xml(doc, cell._tc, original_cell_xml, cell_wanted)
            return "reverted"
        if current_xml == original_cell_xml and not _cell_has_link(cell):
            return "not_found"
        return "cell_modified"

    if not wanted:
        return "not_found"
    for tc in doc.element.body.iter(qn("w:tc")):
        links = [h for h in tc.iter(qn("w:hyperlink")) if h.get(rid_attr) in wanted]
        if not links:
            continue
        _restore_tc_from_xml(doc, tc, original_cell_xml, wanted)
        return "reverted"
    return "not_found"


# --------------------------------------------------------------------------- #
# Drive wrappers
# --------------------------------------------------------------------------- #
def _download(drive, file_id: str) -> io.BytesIO:
    """Download only a real binary DOCX index; native Google Docs need a Docs API writer."""
    from googleapiclient.http import MediaIoBaseDownload
    metadata = drive.files().get(
        fileId=file_id, fields="id,name,mimeType,parents,trashed", supportsAllDrives=True
    ).execute()
    if metadata.get("trashed"):
        raise ValueError(f"Configured index file {file_id} is in the Drive Bin.")
    mime_type = metadata.get("mimeType", "")
    if mime_type == "application/vnd.google-apps.document":
        raise ValueError("Native Google Docs indexes are not writable by this bot; configure a binary DOCX index or implement Docs API support.")
    if mime_type != DOCX_MIME:
        raise ValueError(f"Unsupported recording-index MIME type {mime_type!r}; expected a binary DOCX file.")
    request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    fh.seek(0)
    return fh


def _upload(drive, file_id: str, doc) -> None:
    """Write DOCX bytes back only to an existing binary DOCX file."""
    from googleapiclient.http import MediaIoBaseUpload
    metadata = drive.files().get(
        fileId=file_id, fields="id,mimeType,trashed", supportsAllDrives=True
    ).execute()
    if metadata.get("trashed"):
        raise ValueError(f"Configured index file {file_id} is in the Drive Bin.")
    mime_type = metadata.get("mimeType", "")
    if mime_type == "application/vnd.google-apps.document":
        raise ValueError("Refusing to replace a native Google Doc with DOCX bytes; the Docs API is not configured.")
    if mime_type != DOCX_MIME:
        raise ValueError(f"Unsupported recording-index MIME type {mime_type!r}; expected a binary DOCX file.")
    out = io.BytesIO()
    doc.save(out)
    out.seek(0)
    media = MediaIoBaseUpload(out, mimetype=DOCX_MIME, resumable=True)
    drive.files().update(
        fileId=file_id, media_body=media, supportsAllDrives=True, fields="id"
    ).execute()


def _link_target(doc, cell) -> Optional[str]:
    """Return the unique external hyperlink target in a cell, if one exists."""
    targets = _link_targets(doc)
    found = {
        targets.get(h.get(qn("r:id")))
        for h in cell._tc.xpath(".//w:hyperlink")
        if targets.get(h.get(qn("r:id")))
    }
    return next(iter(found)) if len(found) == 1 else None


def _verify_index_link_with_identity(
    drive,
    file_id: str,
    session_num: int,
    url: str,
    when: Optional[datetime],
) -> tuple[bool, str, list[str], str, str]:
    doc = docx.Document(_download(drive, file_id))
    _cell, label, linked_cell, ambiguous, mode, date_text = _find_row_with_identity(doc, session_num, when)
    if ambiguous or linked_cell is None or _link_target(doc, linked_cell) != url:
        return False, "", [], "", ""
    post_xml = [_serialize(el) for el in _cell_blocks(linked_cell)]
    return True, label, post_xml, mode, date_text


def _verify_index_link_and_capture(
    drive,
    file_id: str,
    session_num: int,
    url: str,
    when: Optional[datetime],
) -> tuple[bool, str, list[str]]:
    ok, label, post_xml, _, _ = _verify_index_link_with_identity(drive, file_id, session_num, url, when)
    return ok, label, post_xml


def _verify_index_link(drive, file_id: str, session_num: int, url: str, when: Optional[datetime]) -> bool:
    ok, _, _ = _verify_index_link_and_capture(drive, file_id, session_num, url, when)
    return ok


def _resolve_docs_client(docs: Any, folder_id: str, folder: Optional[dict] = None) -> Any:
    """Resolve Google Docs API v1 client from explicit argument or matching Grade credentials."""
    if docs is not None:
        return docs
    from drive_api import get_docs_service

    auth_folder = folder
    if auth_folder is None:
        for grade, parts in (config.PART_ROUTING or {}).items():
            if not isinstance(parts, dict):
                continue
            for dest in parts.values():
                if isinstance(dest, dict) and str(dest.get("folder_id", "")).strip() == folder_id:
                    target_code = str(grade).upper()
                    auth_folder = next(
                        (val for val in config.FOLDERS.values() if str(val.get("code", "")).upper() == target_code),
                        None,
                    )
                    break
            if auth_folder is not None:
                break
    return get_docs_service(auth_folder)


def _fetch_verified_index_metadata(drive, folder_id: str, index_file_id: str) -> dict[str, Any]:
    """Fetch and fail-closed validate live Drive metadata for one configured index file."""
    metadata = drive.files().get(
        fileId=index_file_id, fields="id,name,mimeType,parents,trashed", supportsAllDrives=True
    ).execute()
    if not isinstance(metadata, dict) or metadata.get("id") != index_file_id:
        raise ValueError("Configured index metadata ID mismatch.")
    if metadata.get("trashed"):
        raise ValueError(f"Configured index file {index_file_id} is in the Drive Bin.")
    if folder_id not in (metadata.get("parents") or []):
        raise ValueError(f"Configured index file {index_file_id} is not verified inside destination folder {folder_id}.")
    if metadata.get("mimeType") not in SUPPORTED_INDEX_MIMES:
        raise ValueError(
            f"Unsupported recording-index MIME type {metadata.get('mimeType')!r}; "
            "expected native Google Docs or binary DOCX."
        )
    return metadata


def verify_configured_index_link(
    drive,
    folder_id: str,
    index_file_id: Optional[str],
    session_num: int,
    web_view_link: str,
    when: Optional[datetime] = None,
    *,
    docs: Any = None,
    folder: Optional[dict] = None,
) -> tuple[bool, str]:
    """Independently verify live Drive metadata and hyperlink presence for an already-completed index entry."""
    if not index_file_id or not web_view_link:
        return False, "Missing configured index_file_id or web_view_link."
    try:
        metadata = _fetch_verified_index_metadata(drive, folder_id, index_file_id)
    except Exception as exc:
        return False, f"{exc}"
    mime = metadata.get("mimeType")
    if mime == GOOGLE_DOC_MIME:
        try:
            docs_client = _resolve_docs_client(docs, folder_id, folder=folder)
            ok, label, _snap, _mode, _date, _rev = verify_google_doc_index_link(
                docs_client, index_file_id, session_num, web_view_link, when,
            )
        except Exception as exc:
            return False, f"Could not inspect native Google Doc index content: {exc}"
        if not ok:
            return False, f"Recording index does not contain verified link for session {session_num}."
        return True, label or "OK"
    try:
        ok, label, _ = _verify_index_link_and_capture(drive, index_file_id, session_num, web_view_link, when)
    except Exception as exc:
        return False, f"Could not inspect binary DOCX index content: {exc}"
    if not ok:
        return False, f"Recording index does not contain verified link for session {session_num}."
    return True, label or "OK"


def _update_binary_docx_in_drive(
    drive,
    folder_id: str,
    file_name: str,
    rec,
    web_view_link: str,
    session_num: int,
    index_file_id: str,
    before_write: Optional[Callable[[dict], None]],
    operation_id: Optional[str],
) -> dict:
    doc = docx.Document(_download(drive, index_file_id))
    when = rec.local_start()
    result = link_session_in_document(doc, session_num, web_view_link, when)
    info: dict = {
        "status": result.status,
        "detail": result.detail,
        "index_kind": "docx",
        "file_id": index_file_id,
        "file_name": file_name,
        "session_number": session_num,
        "row_label": result.row_label,
        "docx_row_mode": result.row_identity_mode,
        "docx_row_date": result.row_date_text,
    }
    if result.status == "updated":
        if before_write is not None:
            before_write({
                "index_kind": "docx",
                "file_id": index_file_id,
                "file_name": file_name,
                "original_cell_xml": result.original_cell_xml,
                "row_label": result.row_label,
                "row_identity_mode": result.row_identity_mode,
                "row_date_text": result.row_date_text,
                "session_number": session_num,
            })
        _upload(drive, index_file_id, doc)
        verified_ok, verified_label, post_cell_xml, verified_mode, verified_date = _verify_index_link_with_identity(
            drive, index_file_id, session_num, web_view_link, when
        )
        if (
            not verified_ok
            or verified_label != result.row_label
            or verified_mode != result.row_identity_mode
            or verified_date != result.row_date_text
        ):
            raise RuntimeError(f"Index update for session {session_num} could not be verified after write.")
        info["original_cell_xml"] = result.original_cell_xml
        info["post_cell_xml"] = post_cell_xml
        info["row_label"] = verified_label
        info["docx_row_mode"] = verified_mode
        info["docx_row_date"] = verified_date
        info["detail"] = result.detail + " (read-back verified)"
        op_id = operation_id or uuid.uuid4().hex
        info["operation_id"] = op_id
        if config.parse_undo_ownership_hmac_secret(config.UNDO_OWNERSHIP_HMAC_SECRET) is not None:
            from undo_ownership import create_docx_completion_receipt, create_docx_undo_proof
            now_iso = datetime.now(timezone.utc).isoformat()
            info["docx_undo_proof"] = create_docx_undo_proof(
                index_file_id=index_file_id,
                destination_folder_id=folder_id,
                operation_id=op_id,
                session_number=session_num,
                row_label=verified_label,
                row_identity_mode=verified_mode,
                row_date_text=verified_date,
                link=web_view_link,
                original_cell_xml=result.original_cell_xml,
                created_at=now_iso,
            )
            info["docx_completion_receipt"] = create_docx_completion_receipt(
                index_file_id=index_file_id,
                destination_folder_id=folder_id,
                operation_id=op_id,
                session_number=session_num,
                row_label=verified_label,
                row_identity_mode=verified_mode,
                row_date_text=verified_date,
                link=web_view_link,
                original_cell_xml=result.original_cell_xml,
                post_cell_xml=post_cell_xml,
                created_at=now_iso,
            )
    elif result.status == "already_linked":
        verified_ok, verified_label, post_cell_xml, verified_mode, verified_date = _verify_index_link_with_identity(
            drive, index_file_id, session_num, web_view_link, when
        )
        if not verified_ok:
            raise RuntimeError(f"Index link for session {session_num} does not match the uploaded video URL.")
        info["post_cell_xml"] = post_cell_xml
        info["row_label"] = verified_label or result.row_label
        info["docx_row_mode"] = verified_mode or result.row_identity_mode
        info["docx_row_date"] = verified_date if verified_mode else result.row_date_text
    return info


def update_docx_in_drive(
    drive,
    folder_id: str,
    rec,
    web_view_link: str,
    session_num: int,
    index_file_id: Optional[str] = None,
    before_write: Optional[Callable[[dict], None]] = None,
    operation_id: Optional[str] = None,
    *,
    docs: Any = None,
    folder: Optional[dict] = None,
) -> dict:
    """Update and read-back verify one explicitly configured index file (Google Docs or DOCX)."""
    if not web_view_link:
        return {"status": "skipped", "detail": "no link to insert"}
    if not index_file_id:
        raise ValueError("An explicit, operator-verified index_file_id is required for this destination.")
    metadata = _fetch_verified_index_metadata(drive, folder_id, index_file_id)
    file_name = metadata.get("name", index_file_id)
    mime = metadata.get("mimeType")
    if mime == GOOGLE_DOC_MIME:
        docs_client = _resolve_docs_client(docs, folder_id, folder=folder)
        return update_google_doc_in_drive(
            docs=docs_client,
            file_id=index_file_id,
            file_name=file_name,
            folder_id=folder_id,
            rec=rec,
            web_view_link=web_view_link,
            session_num=session_num,
            before_write=before_write,
            operation_id=operation_id,
        )
    return _update_binary_docx_in_drive(
        drive, folder_id, file_name, rec, web_view_link, session_num, index_file_id, before_write, operation_id,
    )


def revert_docx_in_drive(
    drive,
    file_id: str,
    url: str,
    original_cell_xml: list[str],
    *,
    expected_session_num: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_post_cell_xml: Optional[list[str]] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
) -> str:
    """Undo `update_docx_in_drive`. Returns 'reverted', 'cell_modified', or 'not_found'."""
    doc = docx.Document(_download(drive, file_id))
    status = revert_link_in_document(
        doc,
        url,
        original_cell_xml,
        expected_session_num=expected_session_num,
        expected_row_label=expected_row_label,
        expected_post_cell_xml=expected_post_cell_xml,
        expected_row_mode=expected_row_mode,
        expected_row_date=expected_row_date,
    )
    if status == "reverted":
        _upload(drive, file_id, doc)
    return status
