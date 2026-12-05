"""
docx_updater.py - put the uploaded video's link into the course-records .docx
that lives next to the videos in Drive, and (new) revert that edit again.

Why this file was rewritten
---------------------------
The old matcher failed with "Matching row not found or it already had a link":

  * It tried the DATE as a fallback on every row, even rows whose Session #
    clearly differed.  "4/10/2026" (Oct 4) matched a recording from Oct 10
    because both "4" and "10" appear in it, so an earlier row that was already
    linked "won" and the real row was never reached.
  * It only looked at ``doc.tables[0]``.  The records docs repeat the title +
    a new table on later pages (e.g. Crash: sessions 26-29 sit in a second
    table that has no header row), so those sessions were never searched.
  * It treated "already has a link" as an error.

Now: every table is searched, the header row is optional, the Session # is the
only thing that decides the row (date is used only for rows with no session
number), and an already-linked row is reported, not raised.
"""
from __future__ import annotations

import copy
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

import docx
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import RGBColor
from docx.text.run import Run
from lxml import etree

log = logging.getLogger("zoom_to_drive")

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# The exact colour Google Docs gives text when you press Ctrl+K and add a link.
GOOGLE_LINK_BLUE = RGBColor(0x11, 0x55, 0xCC)  # #1155CC

# Used for tables that have no header row (e.g. the Crash doc's second table).
DEFAULT_LAYOUT = {"session": 0, "date": 1, "day": 2, "link": None}  # link = last col


# --------------------------------------------------------------------------- #
# Table / row detection
# --------------------------------------------------------------------------- #
@dataclass
class _Cols:
    session: Optional[int]
    date: Optional[int]
    link: int


@dataclass
class LinkResult:
    """Outcome of trying to link one session inside one document."""
    status: str                      # updated | already_linked | conflict | ambiguous | not_found
    detail: str = ""
    # XML of everything that was in the Link cell before we touched it (undo).
    original_cell_xml: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _is_session_header(h: str) -> bool:
    return h.startswith("session") or h in ("#", "no", "no.", "s", "num", "number")


def _row_texts(row) -> list[str]:
    return [_norm(c.text) for c in row.cells]


def _is_header_row(texts: list[str]) -> bool:
    """A header row mentions 'link' but has no bare session number in it."""
    if not any("link" in t for t in texts):
        return False
    return not any(re.fullmatch(r"s?\s*\d+", t) for t in texts)


def _columns_from_header(texts: list[str]) -> Optional[_Cols]:
    link = next((i for i, t in enumerate(texts) if "link" in t), None)
    if link is None:
        return None
    session = next((i for i, t in enumerate(texts) if _is_session_header(t)), None)
    date = next((i for i, t in enumerate(texts) if t == "date" or t.startswith("date")), None)
    return _Cols(session, date, link)


def _document_layout(doc) -> _Cols:
    """Column layout taken from the first table that has a real header row."""
    for table in doc.tables:
        if table.rows:
            texts = _row_texts(table.rows[0])
            if _is_header_row(texts):
                cols = _columns_from_header(texts)
                if cols:
                    return cols
    return _Cols(DEFAULT_LAYOUT["session"], DEFAULT_LAYOUT["date"], -1)  # -1 = last col


def _table_columns(table, layout: _Cols) -> tuple[Optional[_Cols], int]:
    """Return (columns, first_data_row_index) for a table, or (None, 0) if unusable."""
    if not table.rows:
        return None, 0
    texts = _row_texts(table.rows[0])
    ncols = len(texts)
    if _is_header_row(texts):
        cols = _columns_from_header(texts)
        return (cols, 1) if cols else (None, 0)

    # Header-less table: reuse the layout from the rest of the document.
    link = layout.link if 0 <= layout.link < ncols else ncols - 1
    session = layout.session if layout.session is not None and layout.session < ncols else None
    date = layout.date if layout.date is not None and layout.date < ncols else None
    if ncols < 2:
        return None, 0
    return _Cols(session, date, link), 0


def _session_matches(text: str, session_num: int) -> bool:
    m = re.fullmatch(r"s?\s*0*(\d+)", (text or "").strip(), re.IGNORECASE)
    matches = bool(m) and int(m.group(1)) == session_num
    log.debug("Session matching: text='%s', session_num=%d, match=%s, extracted=%s",
              text, session_num, matches, int(m.group(1)) if m else None)
    return matches


def _date_matches(text: str, when: Optional[datetime]) -> bool:
    """True if the cell date equals `when`, reading d/m/y or m/d/y (also 'm-d')."""
    if not when:
        return False
    nums = [int(n) for n in re.findall(r"\d+", text or "")]
    if len(nums) < 2:
        return False
    a, b = nums[0], nums[1]
    matches = (a, b) in ((when.day, when.month), (when.month, when.day))
    log.debug("Date matching: text='%s', nums=%s, when=%s, matches=%s", text, nums, when, matches)
    if not matches:
        return False
    if len(nums) >= 3 and nums[2] % 100 != when.year % 100:
        log.debug("Year mismatch: nums[2]=%s %% 100 = %s != when.year %% 100 = %s",
                  nums[2], nums[2] % 100, when.year % 100)
        return False
    return True


_HYPERLINK_XPATH = (
    ".//w:hyperlink | .//w:instrText[contains(., 'HYPERLINK')] "
    "| .//w:fldSimple[contains(@w:instr, 'HYPERLINK')]"
)


def _cell_has_link(cell) -> bool:
    return bool(cell._tc.xpath(_HYPERLINK_XPATH))


def _find_row(doc, session_num: int, when: Optional[datetime]):
    """Locate exactly one intended Link cell; return explicit ambiguity when duplicates exist."""
    layout = _document_layout(doc)
    log.info("Document layout: session_col=%s, date_col=%s, link_col=%s", layout.session, layout.date, layout.link)
    session_hits, date_hits = [], []

    for ti, table in enumerate(doc.tables, start=1):
        cols, start = _table_columns(table, layout)
        if not cols:
            continue
        for ri in range(start, len(table.rows)):
            cells = table.rows[ri].cells
            if cols.link >= len(cells):
                continue
            link_cell = cells[cols.link]
            label = f"table {ti}, row {ri + 1}"
            sess_text = cells[cols.session].text if cols.session is not None and cols.session < len(cells) else ""
            has_session_value = bool(re.search(r"\d", sess_text))
            if has_session_value:
                if _session_matches(sess_text, session_num):
                    session_hits.append((link_cell, label))
            elif cols.date is not None and cols.date < len(cells):
                if _date_matches(cells[cols.date].text, when):
                    date_hits.append((link_cell, label))

    hits = session_hits or date_hits
    if len(hits) > 1:
        return None, f"ambiguous: {len(hits)} rows match session {session_num}", None, True
    if not hits:
        return None, "", None, False
    cell, label = hits[0]
    if not _cell_has_link(cell):
        return cell, label, None, False
    return None, label, cell, False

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
    cell, label, linked_cell, ambiguous = _find_row(doc, session_num, when)
    if ambiguous:
        return LinkResult("ambiguous", label)
    if cell is None and linked_cell is not None:
        targets = _link_targets(doc)
        linked_urls = [
            targets.get(h.get(qn("r:id")))
            for h in linked_cell._tc.xpath(".//w:hyperlink")
        ]
        if url in linked_urls:
            return LinkResult("already_linked", f"session {session_num} ({label}) already links to this video")
        return LinkResult("conflict", f"session {session_num} ({label}) already contains a different link")
    if cell is None:
        return LinkResult("not_found", f"no row for session {session_num}")
    original = _write_link(doc, cell, url)
    return LinkResult("updated", f"session {session_num} ({label})", original)

# --------------------------------------------------------------------------- #
# Undo: put the Link cell back exactly as it was
# --------------------------------------------------------------------------- #
def _link_targets(doc) -> dict[str, str]:
    return {rid: rel.target_ref for rid, rel in doc.part.rels.items() if rel.is_external}


def revert_link_in_document(doc, url: str, original_cell_xml: list[str]) -> str:
    """
    Find the cell whose hyperlink points at `url` and restore its old content.
    Returns "reverted" or "not_found" (link already removed / edited away).
    """
    targets = _link_targets(doc)
    wanted = {rid for rid, t in targets.items() if t == url}
    if not wanted:
        return "not_found"

    rid_attr = qn("r:id")
    for tc in doc.element.body.iter(qn("w:tc")):
        links = [h for h in tc.iter(qn("w:hyperlink")) if h.get(rid_attr) in wanted]
        if not links:
            continue
        for el in [e for e in tc if e.tag != qn("w:tcPr")]:
            tc.remove(el)
        for xml in original_cell_xml:
            tc.append(parse_xml(xml))
        if not any(e.tag == qn("w:p") for e in tc):
            tc.append(OxmlElement("w:p"))
        for rid in wanted:  # drop the now-unused relationship
            try:
                doc.part.drop_rel(rid)
            except Exception:  # pragma: no cover - harmless leftovers
                pass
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


def _verify_index_link(drive, file_id: str, session_num: int, url: str, when: Optional[datetime]) -> bool:
    doc = docx.Document(_download(drive, file_id))
    cell, _label, linked_cell, ambiguous = _find_row(doc, session_num, when)
    return bool(not ambiguous and linked_cell is not None and _link_target(doc, linked_cell) == url)


def update_docx_in_drive(drive, folder_id: str, rec, web_view_link: str, session_num: int,
                        index_file_id: Optional[str] = None, before_write: Optional[Callable[[dict], None]] = None) -> dict:
    """Update and read-back verify one explicitly configured binary DOCX index file."""
    if not web_view_link:
        return {"status": "skipped", "detail": "no link to insert"}
    if not index_file_id:
        raise ValueError("An explicit, operator-verified index_file_id is required for this destination.")
    metadata = drive.files().get(
        fileId=index_file_id, fields="id,name,mimeType,parents,trashed", supportsAllDrives=True
    ).execute()
    if metadata.get("trashed"):
        raise ValueError(f"Configured index file {index_file_id} is in the Drive Bin.")
    parents = metadata.get("parents") or []
    if folder_id not in parents:
        raise ValueError(f"Configured index file {index_file_id} is not verified inside destination folder {folder_id}.")
    if metadata.get("mimeType") != DOCX_MIME:
        if metadata.get("mimeType") == "application/vnd.google-apps.document":
            raise ValueError("Native Google Docs indexes are not supported for writes; use a binary DOCX index.")
        raise ValueError(f"Unsupported recording-index MIME type {metadata.get('mimeType')!r}; expected DOCX.")
    file_info = {"id": index_file_id, "name": metadata.get("name", index_file_id)}
    doc = docx.Document(_download(drive, index_file_id))
    when = rec.local_start()
    result = link_session_in_document(doc, session_num, web_view_link, when)
    info = {"status": result.status, "detail": result.detail, "file_id": file_info["id"], "file_name": file_info["name"]}
    if result.status == "updated":
        if before_write is not None:
            # Save the exact pre-change cell before any Drive write. This permits
            # safe Undo if the process stops after the link update.
            before_write({
                "file_id": index_file_id,
                "file_name": file_info["name"],
                "original_cell_xml": result.original_cell_xml,
            })
        _upload(drive, index_file_id, doc)
        if not _verify_index_link(drive, index_file_id, session_num, web_view_link, when):
            raise RuntimeError(f"Index update for session {session_num} could not be verified after write.")
        info["original_cell_xml"] = result.original_cell_xml
        info["detail"] = result.detail + " (read-back verified)"
    elif result.status == "already_linked":
        if not _verify_index_link(drive, index_file_id, session_num, web_view_link, when):
            raise RuntimeError(f"Index link for session {session_num} does not match the uploaded video URL.")
    return info

def revert_docx_in_drive(drive, file_id: str, url: str, original_cell_xml: list[str]) -> str:
    """Undo `update_docx_in_drive`. Returns "reverted" or "not_found"."""
    doc = docx.Document(_download(drive, file_id))
    status = revert_link_in_document(doc, url, original_cell_xml)
    if status == "reverted":
        _upload(drive, file_id, doc)
    return status
