"""
gdocs_updater.py - Native Google Docs recording-index reader, writer, and Undo verifier.

Also provides shared format-agnostic table/row identity helpers reused by `docx_updater.py`
so binary `.docx` and native Google Docs indexes follow identical session, date,
ambiguity, and fail-closed Undo verification semantics.
"""
from __future__ import annotations

import copy
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from googleapiclient.errors import HttpError

import config

log = logging.getLogger("zoom_to_drive")

DOCX_MIME = config.DOCX_INDEX_MIME
GOOGLE_DOC_MIME = config.GOOGLE_DOC_INDEX_MIME
SUPPORTED_INDEX_MIMES = frozenset({DOCX_MIME, GOOGLE_DOC_MIME})

# Exact colour Google Docs gives inserted links (#1155CC).
GOOGLE_LINK_BLUE_RGB = {
    "red": 0x11 / 255.0,
    "green": 0x55 / 255.0,
    "blue": 0xCC / 255.0,
}

DEFAULT_LAYOUT = {"session": 0, "date": 1, "day": 2, "link": None}
_ROW_LABEL_RE = re.compile(r"^table (\d+), row (\d+)$")

_SEMANTIC_TEXT_STYLE_KEYS = (
    "link",
    "foregroundColor",
    "backgroundColor",
    "underline",
    "bold",
    "italic",
    "strikethrough",
    "weightedFontFamily",
    "fontSize",
    "smallCaps",
    "baselineOffset",
)
_BASE_FONT_STYLE_KEYS = ("weightedFontFamily", "fontSize", "bold", "italic")
_SEMANTIC_PARA_STYLE_KEYS = ("namedStyleType", "alignment", "direction", "lineSpacing")


class ConcurrentDocumentEditError(RuntimeError):
    """Raised when a native Google Doc revision changes before a write completes."""


@dataclass
class TableCols:
    """Column indices for session, date, and hyperlink columns in one index table."""

    session: Optional[int]
    date: Optional[int]
    link: int


@dataclass
class LinkResult:
    """Outcome of trying to link one session inside one DOCX or Google Docs document."""

    status: str  # updated | already_linked | conflict | ambiguous | not_found
    detail: str = ""
    original_cell_xml: list[str] = field(default_factory=list)
    row_label: str = ""
    row_identity_mode: str = ""  # "session" | "date"
    row_date_text: str = ""
    index_kind: str = "docx"
    revision_id: str = ""
    post_revision_id: str = ""
    original_cell_snapshot: list[str] = field(default_factory=list)
    post_cell_snapshot: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Shared format-agnostic table / session / date identity matching
# --------------------------------------------------------------------------- #
def norm_text(text: str) -> str:
    """Normalize table cell text consistently across DOCX and Google Docs."""
    return re.sub(r"\s+", " ", text or "").strip().lower()


def norm_preserve_case(text: str) -> str:
    """Collapse internal whitespace while preserving character casing."""
    return re.sub(r"\s+", " ", text or "").strip()


def is_session_header(header: str) -> bool:
    """Return True if normalized column header denotes a Session number column."""
    return header.startswith("session") or header in ("#", "no", "no.", "s", "num", "number")


def is_header_row(texts: list[str]) -> bool:
    """A header row mentions 'link' and contains no bare session number."""
    if not any("link" in t for t in texts):
        return False
    return not any(re.fullmatch(r"s?\s*\d+", t) for t in texts)


def columns_from_header(texts: list[str]) -> Optional[TableCols]:
    """Infer Session, Date, and Link column offsets from normalized header row texts."""
    link = next((i for i, t in enumerate(texts) if "link" in t), None)
    if link is None:
        return None
    session = next((i for i, t in enumerate(texts) if is_session_header(t)), None)
    date = next((i for i, t in enumerate(texts) if t == "date" or t.startswith("date")), None)
    return TableCols(session, date, link)


def document_layout_from_rows(tables_rows: list[list[list[str]]]) -> TableCols:
    """Determine document-wide default column layout from the first header row."""
    for rows in tables_rows:
        if rows:
            texts = [norm_text(c) for c in rows[0]]
            if is_header_row(texts):
                cols = columns_from_header(texts)
                if cols is not None:
                    return cols
    return TableCols(DEFAULT_LAYOUT["session"], DEFAULT_LAYOUT["date"], -1)


def table_columns_from_rows(
    rows_texts: list[list[str]],
    layout: TableCols,
) -> tuple[Optional[TableCols], int]:
    """Return (columns, first_data_row_index) for one normalized/raw string table."""
    if not rows_texts:
        return None, 0
    header_texts = [norm_text(c) for c in rows_texts[0]]
    ncols = len(header_texts)
    if is_header_row(header_texts):
        cols = columns_from_header(header_texts)
        return (cols, 1) if cols else (None, 0)
    if ncols < 2:
        return None, 0
    link = layout.link if 0 <= layout.link < ncols else ncols - 1
    session = layout.session if layout.session is not None and layout.session < ncols else None
    date = layout.date if layout.date is not None and layout.date < ncols else None
    return TableCols(session, date, link), 0


def session_matches(text: str, session_num: int) -> bool:
    """Match explicit Session # cell values strictly against session_num."""
    match = re.fullmatch(r"s?\s*0*(\d+)", (text or "").strip(), re.IGNORECASE)
    matches = bool(match) and int(match.group(1)) == session_num
    log.debug(
        "Session matching: text='%s', session_num=%d, match=%s, extracted=%s",
        text, session_num, matches, int(match.group(1)) if match else None,
    )
    return matches


def date_matches(text: str, when: Optional[datetime]) -> bool:
    """True if the cell date equals `when` (d/m/y, m/d/y, or m-d)."""
    if not when:
        return False
    nums = [int(n) for n in re.findall(r"\d+", text or "")]
    if len(nums) < 2:
        return False
    a, b = nums[0], nums[1]
    if (a, b) not in ((when.day, when.month), (when.month, when.day)):
        return False
    if len(nums) >= 3 and nums[2] % 100 != when.year % 100:
        return False
    return True


def verify_target_row_identity_texts(
    cols: TableCols,
    cell_texts: list[str],
    *,
    session_num: Optional[int],
    row_mode: str,
    row_date_text: Optional[str],
) -> bool:
    """Fail-closed check that one row's cells match its recorded session or date identity."""
    if row_mode == "session":
        if session_num is None or cols.session is None or cols.session >= len(cell_texts):
            return False
        sess_text = cell_texts[cols.session]
        if not re.search(r"\d", sess_text):
            return False
        return session_matches(sess_text, session_num)
    if row_mode == "date":
        if not row_date_text or not row_date_text.strip():
            return False
        if cols.date is None or cols.date >= len(cell_texts):
            return False
        if cols.session is not None and cols.session < len(cell_texts):
            if re.search(r"\d", cell_texts[cols.session]):
                return False
        return norm_text(cell_texts[cols.date]) == norm_text(row_date_text)
    return False


def find_matching_rows_in_tables(
    tables_rows: list[list[list[str]]],
    session_num: int,
    when: Optional[datetime],
) -> tuple[list[tuple[int, int, int, str, str, str]], TableCols]:
    """Return all unambiguous candidate row hits across tables as (ti, ri, link_col, label, mode, date_txt)."""
    layout = document_layout_from_rows(tables_rows)
    session_hits: list[tuple[int, int, int, str, str, str]] = []
    date_hits: list[tuple[int, int, int, str, str, str]] = []
    for ti, rows in enumerate(tables_rows, start=1):
        cols, start = table_columns_from_rows(rows, layout)
        if not cols:
            continue
        for ri in range(start, len(rows)):
            cells = rows[ri]
            if cols.link >= len(cells):
                continue
            label = f"table {ti}, row {ri + 1}"
            sess_text = cells[cols.session] if cols.session is not None and cols.session < len(cells) else ""
            if re.search(r"\d", sess_text):
                if session_matches(sess_text, session_num):
                    session_hits.append((ti, ri, cols.link, label, "session", ""))
            elif cols.date is not None and cols.date < len(cells):
                if date_matches(cells[cols.date], when):
                    date_hits.append((ti, ri, cols.link, label, "date", norm_text(cells[cols.date])))
    return (session_hits or date_hits), layout


def count_identity_matches_in_tables(
    tables_rows: list[list[list[str]]],
    *,
    session_num: Optional[int],
    row_mode: str,
    row_date_text: Optional[str],
) -> int:
    """Count how many rows across all tables match the recorded Undo row identity."""
    layout = document_layout_from_rows(tables_rows)
    count = 0
    for rows in tables_rows:
        cols, start = table_columns_from_rows(rows, layout)
        if not cols:
            continue
        for ri in range(start, len(rows)):
            if cols.link >= len(rows[ri]):
                continue
            if verify_target_row_identity_texts(
                cols,
                rows[ri],
                session_num=session_num,
                row_mode=row_mode,
                row_date_text=row_date_text,
            ):
                count += 1
    return count


# --------------------------------------------------------------------------- #
# Google Docs structural parsing & canonical cell snapshots
# --------------------------------------------------------------------------- #
def _utf16_len(text: str) -> int:
    """Return Google Docs UTF-16 code-unit length for exact index math."""
    return len(text.encode("utf-16-le")) // 2


def _canon_value(value: object) -> object:
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        cleaned = {k: _canon_value(v) for k, v in value.items() if v is not None}
        return {k: v for k, v in cleaned.items() if v != {}}
    if isinstance(value, list):
        return [_canon_value(item) for item in value]
    return value


def _normalize_text_style(style: object) -> dict[str, Any]:
    if not isinstance(style, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _SEMANTIC_TEXT_STYLE_KEYS:
        if key in style and style[key] is not None:
            canon = _canon_value(style[key])
            if canon != {}:
                out[key] = canon
    return out


def _normalize_paragraph_style(style: object) -> dict[str, Any]:
    if not isinstance(style, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _SEMANTIC_PARA_STYLE_KEYS:
        if key in style and style[key] is not None:
            canon = _canon_value(style[key])
            if canon != {}:
                out[key] = canon
    return out


def _validate_doc_payload(doc: object, expected_doc_id: str) -> tuple[dict[str, Any], str]:
    """Validate Google Docs API `documents.get` payload and extract revisionId."""
    if not isinstance(doc, dict):
        raise ValueError("Google Docs API returned empty or non-object document payload.")
    doc_id = doc.get("documentId")
    if doc_id is not None and doc_id != expected_doc_id:
        raise ValueError(f"Google Doc documentId {doc_id!r} does not match configured ID {expected_doc_id!r}.")
    revision_id = doc.get("revisionId")
    if not isinstance(revision_id, str) or not revision_id.strip():
        raise ValueError(f"Google Doc {expected_doc_id} did not return a valid revisionId.")
    body = doc.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("content"), list):
        raise ValueError(f"Google Doc {expected_doc_id} is missing a valid body.content list.")
    return doc, revision_id


def _iter_doc_tables(doc: dict[str, Any]) -> list[dict[str, Any]]:
    content = doc["body"]["content"]
    return [
        el["table"]
        for el in content
        if isinstance(el, dict) and isinstance(el.get("table"), dict)
    ]


def _cell_raw_text(cell: dict[str, Any]) -> str:
    """Extract readable text across paragraphs inside a Google Docs tableCell."""
    if not isinstance(cell, dict):
        return ""
    para_texts: list[str] = []
    for block in cell.get("content", []):
        if not isinstance(block, dict):
            continue
        para = block.get("paragraph")
        if not isinstance(para, dict):
            continue
        parts = []
        for elem in para.get("elements", []):
            if isinstance(elem, dict) and isinstance(elem.get("textRun"), dict):
                parts.append(str(elem["textRun"].get("content", "")))
        joined = "".join(parts)
        if joined.endswith("\n"):
            joined = joined[:-1]
        para_texts.append(joined)
    return "\n".join(para_texts)


def _cell_links(cell: dict[str, Any]) -> list[str]:
    """Collect distinct hyperlink URLs from textRun links and richLinks in a cell."""
    urls: list[str] = []
    seen: set[str] = set()
    for block in cell.get("content", []):
        if not isinstance(block, dict):
            continue
        para = block.get("paragraph")
        if not isinstance(para, dict):
            continue
        for elem in para.get("elements", []):
            if not isinstance(elem, dict):
                continue
            url = None
            text_run = elem.get("textRun")
            if isinstance(text_run, dict):
                link_obj = (text_run.get("textStyle") or {}).get("link")
                if isinstance(link_obj, dict) and isinstance(link_obj.get("url"), str):
                    url = link_obj["url"].strip()
            if not url and isinstance(elem.get("richLink"), dict):
                props = elem["richLink"].get("richLinkProperties") or {}
                if isinstance(props.get("uri"), str):
                    url = props["uri"].strip()
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _gdoc_tables_and_rows(doc: dict[str, Any]) -> tuple[list[dict[str, Any]], list[list[list[str]]]]:
    """Return raw Google Docs tables alongside parallel extracted cell-text grids."""
    tables = _iter_doc_tables(doc)
    rows_grid: list[list[list[str]]] = []
    for table in tables:
        table_rows: list[list[str]] = []
        for row in table.get("tableRows", []):
            cells = row.get("tableCells", []) if isinstance(row, dict) else []
            table_rows.append([_cell_raw_text(c) for c in cells])
        rows_grid.append(table_rows)
    return tables, rows_grid


def _find_gdoc_row_with_identity(
    doc: dict[str, Any],
    session_num: int,
    when: Optional[datetime],
) -> tuple[Optional[dict[str, Any]], str, Optional[dict[str, Any]], bool, str, str]:
    """Locate one unique matching Google Docs tableCell and record its row identity."""
    tables, rows_grid = _gdoc_tables_and_rows(doc)
    hits, _ = find_matching_rows_in_tables(rows_grid, session_num, when)
    if len(hits) > 1:
        return None, f"ambiguous: {len(hits)} rows match session {session_num}", None, True, "", ""
    if not hits:
        return None, "", None, False, "", ""
    ti, ri, link_col, label, mode, date_text = hits[0]
    target_cell = tables[ti - 1]["tableRows"][ri]["tableCells"][link_col]
    if _cell_links(target_cell):
        return None, label, target_cell, False, mode, date_text
    return target_cell, label, None, False, mode, date_text


def _locate_gdoc_cell_for_revert(
    doc: dict[str, Any],
    *,
    row_label: str,
    session_num: Optional[int],
    row_mode: str,
    row_date_text: Optional[str],
) -> Optional[dict[str, Any]]:
    """Locate target Google Docs Link cell only when row coordinates and unique identity agree."""
    match = _ROW_LABEL_RE.fullmatch(row_label or "")
    if not match:
        return None
    ti_target, ri_target = int(match.group(1)), int(match.group(2))
    tables, rows_grid = _gdoc_tables_and_rows(doc)
    if not (1 <= ti_target <= len(tables)):
        return None
    rows = rows_grid[ti_target - 1]
    if not (1 <= ri_target <= len(rows)):
        return None
    layout = document_layout_from_rows(rows_grid)
    cols, start = table_columns_from_rows(rows, layout)
    if not cols or (ri_target - 1) < start or cols.link >= len(rows[ri_target - 1]):
        return None
    if not verify_target_row_identity_texts(
        cols, rows[ri_target - 1], session_num=session_num, row_mode=row_mode, row_date_text=row_date_text,
    ):
        return None
    if count_identity_matches_in_tables(
        rows_grid, session_num=session_num, row_mode=row_mode, row_date_text=row_date_text,
    ) != 1:
        return None
    return tables[ti_target - 1]["tableRows"][ri_target - 1]["tableCells"][cols.link]


def _merge_paragraph_runs(para: dict[str, Any], *, allow_rich_link: bool = True) -> list[dict[str, Any]]:
    """Validate paragraph elements inside a Link cell and coalesce identical textStyle runs."""
    elements = para.get("elements")
    if not isinstance(elements, list) or not elements:
        raise ValueError("Target Google Docs table cell paragraph has no elements.")
    merged: list[dict[str, Any]] = []
    for elem in elements:
        if not isinstance(elem, dict):
            raise ValueError("Malformed paragraph element in Google Docs table cell.")
        extra_keys = elem.keys() - {"startIndex", "endIndex", "textRun", "richLink"}
        if extra_keys:
            raise ValueError("Target Google Docs cell contains unsupported elements; refusing unsafe edit.")
        if "textRun" in elem:
            text_run = elem["textRun"]
            if not isinstance(text_run, dict) or not isinstance(text_run.get("content"), str):
                raise ValueError("Malformed textRun in target Google Docs table cell.")
            content = text_run["content"]
            style = _normalize_text_style(text_run.get("textStyle"))
            if merged and merged[-1].get("kind") == "text" and merged[-1]["textStyle"] == style:
                merged[-1]["text"] += content
            else:
                merged.append({"kind": "text", "text": content, "textStyle": style})
        elif allow_rich_link and "richLink" in elem and isinstance(elem["richLink"], dict):
            uri = str((elem["richLink"].get("richLinkProperties") or {}).get("uri", "")).strip()
            merged.append({"kind": "richLink", "uri": uri, "text": ""})
        else:
            raise ValueError("Target Google Docs cell contains unsupported non-text elements; refusing unsafe edit.")
    non_empty = [r for r in merged if r.get("text") or r.get("kind") == "richLink"]
    return non_empty if non_empty else merged[-1:]


def extract_cell_snapshot(cell: dict[str, Any], *, require_text_only: bool = False) -> list[str]:
    """Extract canonical position-independent paragraph snapshots for one Google Docs tableCell."""
    content = cell.get("content") if isinstance(cell, dict) else None
    if not isinstance(content, list) or not content:
        raise ValueError("Target Google Docs table cell has empty content.")
    snapshots: list[str] = []
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("paragraph"), dict):
            raise ValueError("Target Google Docs table cell contains unsupported non-paragraph content.")
        para = block["paragraph"]
        runs = _merge_paragraph_runs(para, allow_rich_link=not require_text_only)
        if not any(r.get("kind") == "richLink" for r in runs):
            if not "".join(r.get("text", "") for r in runs).endswith("\n"):
                raise ValueError("Target Google Docs table cell paragraph is missing trailing newline.")
        obj = {
            "paragraphStyle": _normalize_paragraph_style(para.get("paragraphStyle")),
            "runs": runs,
        }
        snapshots.append(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    return snapshots


def _cell_edit_range(cell: dict[str, Any]) -> tuple[int, int, dict[str, Any]]:
    """Return (edit_start, edit_end, base_font_style) strictly before cell's final newline."""
    content = cell.get("content")
    if not isinstance(content, list) or not content:
        raise ValueError("Target Google Docs cell has no structural content.")
    first_para = content[0]
    last_para = content[-1]
    start_idx = first_para.get("startIndex")
    end_idx = last_para.get("endIndex")
    if isinstance(start_idx, bool) or not isinstance(start_idx, int) or isinstance(end_idx, bool) or not isinstance(end_idx, int):
        raise ValueError("Target Google Docs cell is missing valid startIndex/endIndex.")
    if start_idx < 1 or end_idx <= start_idx:
        raise ValueError(f"Invalid Google Docs cell index bounds [{start_idx}, {end_idx}).")
    base_style: dict[str, Any] = {}
    for block in content:
        for elem in (block.get("paragraph") or {}).get("elements", []):
            tr = elem.get("textRun")
            if isinstance(tr, dict) and tr.get("content", "").strip():
                raw_style = _normalize_text_style(tr.get("textStyle"))
                base_style = {k: raw_style[k] for k in _BASE_FONT_STYLE_KEYS if k in raw_style}
                break
        if base_style:
            break
    return start_idx, end_idx - 1, base_style


# --------------------------------------------------------------------------- #
# Concurrency-protected batchUpdate requests & execution
# --------------------------------------------------------------------------- #
def _is_revision_conflict_error(exc: Exception) -> bool:
    if not isinstance(exc, HttpError):
        return False
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status in (409, 412):
        return True
    if status == 400:
        raw = getattr(exc, "content", b"") or b""
        msg = (raw.decode("utf-8", errors="ignore") + " " + str(exc)).lower()
        return any(tok in msg for tok in ("requiredrevisionid", "revision", "precondition", "stale"))
    return False


def _build_link_batch_requests(
    cell: dict[str, Any],
    url: str,
    link_text: str = "Link",
) -> list[dict[str, Any]]:
    edit_start, edit_end, base_style = _cell_edit_range(cell)
    requests: list[dict[str, Any]] = []
    if edit_end > edit_start:
        requests.append({
            "deleteContentRange": {
                "range": {"startIndex": edit_start, "endIndex": edit_end}
            }
        })
    requests.append({
        "insertText": {
            "location": {"index": edit_start},
            "text": link_text,
        }
    })
    style = {
        **base_style,
        "link": {"url": url},
        "foregroundColor": {"color": {"rgbColor": dict(GOOGLE_LINK_BLUE_RGB)}},
        "underline": True,
    }
    requests.append({
        "updateTextStyle": {
            "range": {"startIndex": edit_start, "endIndex": edit_start + _utf16_len(link_text)},
            "textStyle": style,
            "fields": ",".join(sorted(style.keys())),
        }
    })
    return requests


def _extract_restore_segments(
    original_cell_snapshot: list[str],
) -> tuple[str, list[tuple[str, dict[str, Any]]], list[tuple[int, int, dict[str, Any]]]]:
    """Decode saved canonical paragraph snapshots into text, styled runs, and paragraph spans."""
    if not original_cell_snapshot:
        raise ValueError("original_cell_snapshot must be non-empty.")
    para_objs = [json.loads(item) for item in original_cell_snapshot]
    segments: list[tuple[str, dict[str, Any]]] = []
    para_spans: list[tuple[int, int, dict[str, Any]]] = []
    cursor = 0
    for p_idx, para in enumerate(para_objs):
        runs = copy.deepcopy(para.get("runs", []))
        if p_idx == len(para_objs) - 1:
            if not runs or not runs[-1].get("text", "").endswith("\n"):
                raise ValueError("Last paragraph in original_cell_snapshot must end with newline.")
            runs[-1]["text"] = runs[-1]["text"][:-1]
        p_start = cursor
        for run in runs:
            txt = run.get("text", "")
            if txt:
                segments.append((txt, run.get("textStyle") or {}))
                cursor += _utf16_len(txt)
        p_end_with_nl = cursor + (1 if p_idx == len(para_objs) - 1 else 0)
        p_style = para.get("paragraphStyle") or {}
        if p_style:
            para_spans.append((p_start, p_end_with_nl, p_style))
    full_text = "".join(t for t, _ in segments)
    return full_text, segments, para_spans


def _build_restore_batch_requests(
    cell: dict[str, Any],
    original_cell_snapshot: list[str],
    expected_post_snapshot: list[str],
) -> list[dict[str, Any]]:
    """Build revision-controlled batchUpdate requests restoring ONLY target cell."""
    edit_start, edit_end, _ = _cell_edit_range(cell)
    full_text, segments, para_spans = _extract_restore_segments(original_cell_snapshot)
    post_style_keys: set[str] = {"link", "foregroundColor", "underline"}
    for raw_para in expected_post_snapshot:
        for run in json.loads(raw_para).get("runs", []):
            post_style_keys.update((run.get("textStyle") or {}).keys())

    requests: list[dict[str, Any]] = []
    if edit_end > edit_start:
        requests.append({
            "deleteContentRange": {
                "range": {"startIndex": edit_start, "endIndex": edit_end}
            }
        })
    if full_text:
        requests.append({
            "insertText": {
                "location": {"index": edit_start},
                "text": full_text,
            }
        })
    cursor = edit_start
    for txt, orig_style in segments:
        seg_len = _utf16_len(txt)
        clean_style = copy.deepcopy(orig_style)
        fields = sorted(post_style_keys | set(clean_style.keys()))
        requests.append({
            "updateTextStyle": {
                "range": {"startIndex": cursor, "endIndex": cursor + seg_len},
                "textStyle": clean_style,
                "fields": ",".join(fields),
            }
        })
        cursor += seg_len
    for p_start, p_end, p_style in para_spans:
        requests.append({
            "updateParagraphStyle": {
                "range": {"startIndex": edit_start + p_start, "endIndex": edit_start + p_end},
                "paragraphStyle": copy.deepcopy(p_style),
                "fields": ",".join(sorted(p_style.keys())),
            }
        })
    return requests


def _read_live_gdoc(docs, file_id: str) -> tuple[dict[str, Any], str]:
    doc = docs.documents().get(documentId=file_id).execute()
    return _validate_doc_payload(doc, file_id)


def _apply_revision_batch_update(
    docs,
    file_id: str,
    revision_id: str,
    requests_list: list[dict[str, Any]],
) -> Optional[str]:
    """Execute revision-checked batchUpdate, rereading and failing closed on conflict."""
    body = {
        "requests": requests_list,
        "writeControl": {"requiredRevisionId": revision_id},
    }
    try:
        docs.documents().batchUpdate(documentId=file_id, body=body).execute()
        return None
    except HttpError as exc:
        if _is_revision_conflict_error(exc):
            live_info = ""
            try:
                _, live_rev = _read_live_gdoc(docs, file_id)
                live_info = f" (expected revision {revision_id!r}, live revision {live_rev!r})"
            except Exception as reread_exc:
                live_info = f" (reread failed: {reread_exc})"
            raise ConcurrentDocumentEditError(
                f"Google Doc {file_id} changed during concurrent edit{live_info}; stale write rejected."
            ) from exc
        raise
    except Exception as exc:
        # Transport/timeout error: reread without blindly retrying stale writes.
        return str(exc)


# --------------------------------------------------------------------------- #
# Public Google Docs operations
# --------------------------------------------------------------------------- #
def verify_google_doc_index_link(
    docs,
    file_id: str,
    session_num: int,
    url: str,
    when: Optional[datetime] = None,
) -> tuple[bool, str, list[str], str, str, str]:
    """Verify live Google Doc contains exact unique row with url; return (ok, label, post_snap, mode, date_txt, rev_id)."""
    doc, rev_id = _read_live_gdoc(docs, file_id)
    _cell, label, linked_cell, ambiguous, mode, date_text = _find_gdoc_row_with_identity(doc, session_num, when)
    if ambiguous or linked_cell is None or _cell_links(linked_cell) != [url]:
        return False, "", [], "", "", ""
    post_snap = extract_cell_snapshot(linked_cell)
    return True, label, post_snap, mode, date_text, rev_id


def update_google_doc_in_drive(
    *,
    docs,
    file_id: str,
    file_name: str,
    folder_id: str,
    rec,
    web_view_link: str,
    session_num: int,
    before_write: Optional[Callable[[dict], None]] = None,
    operation_id: Optional[str] = None,
) -> dict[str, Any]:
    """Read, update with requiredRevisionId, and read-back verify a native Google Doc index."""
    doc, revision_id = _read_live_gdoc(docs, file_id)
    when = rec.local_start()
    cell, label, linked_cell, ambiguous, mode, date_text = _find_gdoc_row_with_identity(doc, session_num, when)
    info: dict[str, Any] = {
        "index_kind": "google_doc",
        "file_id": file_id,
        "file_name": file_name,
        "session_number": session_num,
        "row_label": label,
        "docx_row_mode": mode,
        "docx_row_date": date_text,
        "pre_revision_id": revision_id,
    }
    if ambiguous:
        info.update({"status": "ambiguous", "detail": label})
        return info
    if cell is None and linked_cell is not None:
        links = _cell_links(linked_cell)
        if links == [web_view_link]:
            info.update({
                "status": "already_linked",
                "detail": f"session {session_num} ({label}) already links to this video",
                "post_cell_snapshot": extract_cell_snapshot(linked_cell),
                "post_revision_id": revision_id,
            })
            return info
        info.update({
            "status": "conflict",
            "detail": f"session {session_num} ({label}) already contains a different link",
        })
        return info
    if cell is None:
        info.update({"status": "not_found", "detail": f"no row for session {session_num}"})
        return info

    original_snapshot = extract_cell_snapshot(cell, require_text_only=True)
    requests_list = _build_link_batch_requests(cell, web_view_link)
    if before_write is not None:
        before_write({
            "index_kind": "google_doc",
            "file_id": file_id,
            "file_name": file_name,
            "row_label": label,
            "row_identity_mode": mode,
            "row_date_text": date_text,
            "session_number": session_num,
            "pre_revision_id": revision_id,
            "original_cell_snapshot": original_snapshot,
        })

    transport_err = _apply_revision_batch_update(docs, file_id, revision_id, requests_list)
    ok_rb, rb_label, post_snap, rb_mode, rb_date, post_rev = verify_google_doc_index_link(
        docs, file_id, session_num, web_view_link, when,
    )
    if not ok_rb or rb_label != label or rb_mode != mode or rb_date != date_text:
        if transport_err:
            raise RuntimeError(
                f"Google Docs batchUpdate encountered an ambiguous error ({transport_err}) "
                f"and reread did not verify session {session_num}; refusing blind retry."
            )
        raise RuntimeError(f"Google Doc index update for session {session_num} could not be verified after write.")

    op_id = operation_id or uuid.uuid4().hex
    info.update({
        "status": "updated",
        "detail": f"session {session_num} ({rb_label}) (read-back verified)",
        "operation_id": op_id,
        "row_label": rb_label,
        "docx_row_mode": rb_mode,
        "docx_row_date": rb_date,
        "pre_revision_id": revision_id,
        "post_revision_id": post_rev,
        "original_cell_snapshot": original_snapshot,
        "post_cell_snapshot": post_snap,
    })
    if config.parse_undo_ownership_hmac_secret(config.UNDO_OWNERSHIP_HMAC_SECRET) is not None:
        from undo_ownership import create_gdoc_completion_receipt, create_gdoc_undo_proof
        now_iso = datetime.now(timezone.utc).isoformat()
        info["gdoc_undo_proof"] = create_gdoc_undo_proof(
            index_file_id=file_id,
            destination_folder_id=folder_id,
            operation_id=op_id,
            session_number=session_num,
            row_label=rb_label,
            row_identity_mode=rb_mode,
            row_date_text=rb_date,
            link=web_view_link,
            pre_revision_id=revision_id,
            original_cell_snapshot=original_snapshot,
            created_at=now_iso,
        )
        info["gdoc_completion_receipt"] = create_gdoc_completion_receipt(
            index_file_id=file_id,
            destination_folder_id=folder_id,
            operation_id=op_id,
            session_number=session_num,
            row_label=rb_label,
            row_identity_mode=rb_mode,
            row_date_text=rb_date,
            link=web_view_link,
            pre_revision_id=revision_id,
            post_revision_id=post_rev,
            original_cell_snapshot=original_snapshot,
            post_cell_snapshot=post_snap,
            created_at=now_iso,
        )
    return info


def check_gdoc_cell_state_for_undo(
    docs,
    file_id: str,
    url: str,
    original_cell_snapshot: list[str],
    expected_post_cell_snapshot: list[str],
    *,
    expected_session_num: int,
    expected_row_label: str,
    expected_row_mode: str,
    expected_row_date: str,
) -> tuple[str, Optional[dict[str, Any]], str]:
    """Inspect live Doc row/cell for Undo; return (state, cell, live_revision_id)."""
    doc, live_rev = _read_live_gdoc(docs, file_id)
    cell = _locate_gdoc_cell_for_revert(
        doc,
        row_label=expected_row_label,
        session_num=expected_session_num,
        row_mode=expected_row_mode,
        row_date_text=expected_row_date,
    )
    if cell is None:
        return "cell_modified", None, live_rev
    current_snap = extract_cell_snapshot(cell)
    live_links = _cell_links(cell)
    if current_snap == expected_post_cell_snapshot and url in live_links:
        return "ready_to_revert", cell, live_rev
    if current_snap == original_cell_snapshot and url not in live_links:
        return "already_reverted", cell, live_rev
    return "cell_modified", cell, live_rev


def revert_google_doc_in_drive(
    docs,
    file_id: str,
    url: str,
    original_cell_snapshot: list[str],
    *,
    expected_session_num: int,
    expected_row_label: str,
    expected_post_cell_snapshot: list[str],
    expected_row_mode: str = "session",
    expected_row_date: str = "",
) -> str:
    """Undo a Google Docs link update safely with requiredRevisionId and read-back verification.

    Returns 'reverted', 'cell_modified', or 'not_found'.
    """
    state, cell, live_rev = check_gdoc_cell_state_for_undo(
        docs, file_id, url, original_cell_snapshot, expected_post_cell_snapshot,
        expected_session_num=expected_session_num, expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode, expected_row_date=expected_row_date,
    )
    if state == "cell_modified" or cell is None:
        return "cell_modified"
    if state == "already_reverted":
        return "not_found"

    requests_list = _build_restore_batch_requests(cell, original_cell_snapshot, expected_post_cell_snapshot)
    try:
        transport_err = _apply_revision_batch_update(docs, file_id, live_rev, requests_list)
    except ConcurrentDocumentEditError:
        post_state, _, _ = check_gdoc_cell_state_for_undo(
            docs, file_id, url, original_cell_snapshot, expected_post_cell_snapshot,
            expected_session_num=expected_session_num, expected_row_label=expected_row_label,
            expected_row_mode=expected_row_mode, expected_row_date=expected_row_date,
        )
        if post_state == "cell_modified":
            return "cell_modified"
        raise

    rb_state, _, _ = check_gdoc_cell_state_for_undo(
        docs, file_id, url, original_cell_snapshot, expected_post_cell_snapshot,
        expected_session_num=expected_session_num, expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode, expected_row_date=expected_row_date,
    )
    if rb_state == "already_reverted":
        return "reverted"
    if transport_err:
        raise RuntimeError(f"Google Docs Undo batchUpdate failed or timed out ({transport_err}).")
    raise RuntimeError("Google Docs Undo could not confirm restoration during read-back check.")
