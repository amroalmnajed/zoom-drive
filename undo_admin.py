#!/usr/bin/env python3
"""
undo_admin.py - Undo and state administration workflow.

Undo operations (revert DOCX links, trash Drive videos, forget processed recordings)
and state administration (status, stats, reset, backup, restore).
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

import config
from backup_restore import (
    RestoreOutcome,
    RestoreResult,
    create_backup_archive_bytes,
    restore_backup_archive,
)
from drive_api import get_docs_service, get_drive_service
from state import StateStore
from telegram_bot import TelegramBot
from undo_ownership import (
    DocxRevertOutcome,
    DriveRemovalOutcome,
    create_drive_action_receipt,
    create_index_action_receipt,
    resolve_entry_index_kind,
    verify_and_remove_drive_video,
    verify_and_revert_docx_in_drive,
    verify_configured_docx_target,
    verify_entry_drive_action_receipt,
    verify_entry_index_action_receipt,
    verify_entry_index_undo_authorization,
    verify_entry_ownership_proof,
    verify_reconciled_drive_action,
)
from undo_store import UndoStore
from utils import get_state_io_lock

log = logging.getLogger("zoom_to_drive")


def _handle_status(bot: "TelegramBot") -> None:
    """Send a /status summary to Telegram."""
    state_path = config.STATE_FILE
    if not state_path.exists():
        bot.send_message("📂 <b>Status:</b> No recordings processed yet.")
        return
    try:
        data: dict = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        bot.send_message("⚠️ Could not read processed.json.")
        return

    uploaded = sum(1 for v in data.values() if isinstance(v, dict) and v.get("status") == "uploaded")
    skipped = sum(1 for v in data.values() if isinstance(v, dict) and v.get("status") == "skipped")
    revalidation = sum(
        1 for v in data.values()
        if isinstance(v, dict) and v.get("status") == "needs_revalidation"
    )
    manual_rec = sum(
        1 for v in data.values()
        if isinstance(v, dict) and v.get("status") == "manual_reconciliation"
    )
    lines = [
        "📊 <b>Processed Recordings</b>",
        "",
        f"• Uploaded: <b>{uploaded}</b>",
        f"• Skipped:  <b>{skipped}</b>",
    ]
    if revalidation:
        lines.append(f"• Needs revalidation: <b>{revalidation}</b>")
    if manual_rec:
        lines.append(f"• Manual reconciliation: <b>{manual_rec}</b>")
    lines.append(f"• Total:    <b>{len(data)}</b>")
    bot.send_message("\n".join(lines))


def _handle_stats(bot: "TelegramBot") -> None:
    """Send detailed statistics/analytics to Telegram."""
    state_path = config.STATE_FILE
    if not state_path.exists():
        bot.send_message("📊 <b>Statistics:</b> No data available yet.")
        return

    try:
        data: dict = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        bot.send_message("⚠️ Could not read processed.json.")
        return

    if not data:
        bot.send_message("📊 <b>Statistics:</b> No recordings processed yet.")
        return

    uploaded = sum(1 for v in data.values() if isinstance(v, dict) and v.get("status") == "uploaded")
    skipped = sum(1 for v in data.values() if isinstance(v, dict) and v.get("status") == "skipped")
    failed = sum(1 for v in data.values() if isinstance(v, dict) and v.get("status") == "failed")
    revalidation = sum(
        1 for v in data.values()
        if isinstance(v, dict) and v.get("status") == "needs_revalidation"
    )
    manual_rec = sum(
        1 for v in data.values()
        if isinstance(v, dict) and v.get("status") == "manual_reconciliation"
    )

    folder_counts: dict[str, int] = {}
    for v in data.values():
        folder = v.get("folder", "Unknown")
        folder_counts[folder] = folder_counts.get(folder, 0) + 1

    recent_uploads = []
    for _key, v in sorted(data.items(), key=lambda x: x[1].get("at", ""), reverse=True)[:5]:
        if v.get("status") == "uploaded":
            topic = v.get("topic", "Unknown")[:30]
            folder = v.get("folder", "Unknown")
            recent_uploads.append(f"• {topic} → {folder}")

    lines = [
        "📊 <b>Detailed Statistics</b>",
        "",
        "<b>Overview:</b>",
        f"• Total Processed: <b>{len(data)}</b>",
        f"• Uploaded: <b>{uploaded}</b>",
        f"• Skipped: <b>{skipped}</b>",
        f"• Failed: <b>{failed}</b>",
    ]
    if revalidation:
        lines.append(f"• Needs Revalidation: <b>{revalidation}</b>")
    if manual_rec:
        lines.append(f"• Manual Reconciliation: <b>{manual_rec}</b>")
    lines.extend([
        "",
        "<b>Uploads by Folder:</b>",
    ])

    for folder, count in sorted(folder_counts.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"• {folder}: <b>{count}</b>")

    if recent_uploads:
        lines.extend(["", "<b>Recent Uploads (Last 5):</b>"])
        lines.extend(recent_uploads)

    bot.send_message("\n".join(lines))


def _handle_reset(bot: "TelegramBot") -> None:
    """Request confirmation before backing up and clearing processed state."""
    if not config.STATE_FILE.exists():
        bot.send_message("ℹ️ Nothing to reset — processed.json did not exist.")
        return
    bot.send_message(
        "⚠️ <b>Confirm reset?</b> This will back up processed.json, then clear only the processed recording state. "
        "Undo history will be kept.",
        reply_markup={"inline_keyboard": [[
            {"text": "✅ Yes, back up and reset", "callback_data": "resetyes:confirm"},
            {"text": "✖ Cancel", "callback_data": "resetno:confirm"},
        ]]},
    )


def _handle_reset_yes(bot: "TelegramBot") -> None:
    """Back up processed.json before atomically clearing it."""
    state_path = config.STATE_FILE
    if not state_path.exists():
        bot.send_message("ℹ️ Nothing to reset — processed.json did not exist.")
        return
    try:
        with get_state_io_lock(state_path.parent):
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            backup_path = config.DATA_DIR / f"processed_pre_reset_{timestamp}.json"
            backup_path.write_bytes(state_path.read_bytes())
            temp_path = state_path.with_name(f".{state_path.name}.reset_tmp.{uuid.uuid4().hex[:8]}")
            try:
                temp_path.write_text("{}", encoding="utf-8")
                os.replace(temp_path, state_path)
            finally:
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
        bot.send_message(f"✅ <b>Reset complete.</b> Backup saved as <code>{backup_path.name}</code>. Undo history was preserved.")
    except Exception as exc:
        bot.send_message(f"❌ <b>Reset aborted.</b> The state was not cleared because backup/reset failed: {exc}")
        log.error("State reset failed: %s", exc, exc_info=True)


def _handle_backup(bot: "TelegramBot") -> None:
    """Backup state files (processed.json and undo_history.json) as a downloadable file."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"zoom_drive_backup_{timestamp}.zip"

    try:
        archive_bytes = create_backup_archive_bytes(config.STATE_FILE, config.UNDO_FILE)
        bot.send_document(archive_bytes, filename)
        bot.send_message(f"✅ <b>Backup created:</b> {filename}\n\nContains processed.json and undo_history.json.")
    except Exception as exc:
        bot.send_message(f"❌ <b>Backup failed:</b> {exc}")
        log.error("Backup failed: %s", exc)


def _handle_restore(bot: "TelegramBot", file_data: bytes, filename: str) -> RestoreResult:
    """Validate and transactionally restore state files from a backup zip file."""
    result = restore_backup_archive(
        file_data,
        config.STATE_FILE,
        config.UNDO_FILE,
        filename=filename,
    )
    if result.outcome == RestoreOutcome.SUCCESS:
        bot.send_message(
            f"✅ <b>Restore complete.</b>\n\n"
            f"Restored from: {filename}\n"
            f"Files: {', '.join(result.restored_files)}\n\n"
            f"ℹ️ Restored entries are marked for revalidation until /run checks live Drive & DOCX state. "
            f"Send /status to verify the restored state."
        )
    elif result.outcome == RestoreOutcome.INVALID_ARCHIVE:
        bot.send_message(f"❌ <b>Restore rejected (invalid archive):</b> {result.detail or result.message}")
        log.warning("Restore rejected (invalid archive) for %s: %s", filename, result.detail)
    elif result.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE:
        bot.send_message(
            f"❌ <b>Restore rejected (invalid JSON or state structure):</b> {result.detail or result.message}"
        )
        log.warning("Restore rejected (invalid state structure) for %s: %s", filename, result.detail)
    elif result.outcome == RestoreOutcome.UNSUPPORTED_BACKUP_VERSION:
        bot.send_message(
            f"❌ <b>Restore rejected (unsupported backup version):</b> {result.detail or result.message}"
        )
        log.warning("Restore rejected (unsupported version) for %s: %s", filename, result.detail)
    elif result.outcome == RestoreOutcome.ROLLED_BACK:
        bot.send_message(f"❌ <b>Restore failed (rolled back safely):</b> {result.message}")
        log.error("Restore failed with rollback for %s: %s", filename, result.detail)
    else:
        bot.send_message(f"⚠️ <b>Restore aborted (recovery required):</b> {result.message}")
        log.error("Restore aborted requiring recovery for %s: %s", filename, result.detail)
    return result


def _handle_restore_from_telegram(bot: "TelegramBot", file_id: str, filename: str) -> None:
    """Handle restore command triggered by uploading a document to Telegram."""
    file_data = bot.get_document_file(file_id)
    if file_data is None:
        bot.send_message("❌ <b>Failed to download the document.</b>")
        return

    _handle_restore(bot, file_data, filename)


def _has_verified_docx_undo(e: dict) -> bool:
    if e.get("docx_updated") is not True:
        return False
    auth = verify_entry_index_undo_authorization(e)
    if not auth.ok:
        return False
    return verify_configured_docx_target(e, auth.proof).ok


def _describe(e: dict) -> str:
    """Describe only actions backed by verifiable cryptographic proofs and receipts."""
    parts = []
    if e.get("docx_updated"):
        docx_label = e.get("docx_name") or e.get("docx_id") or "recording index"
        if _has_verified_docx_undo(e):
            parts.append(f"remove the link from <b>{docx_label}</b> (cryptographic proof present; Drive index will be verified)")
        else:
            parts.append(f"leave <b>{docx_label}</b> untouched (no verifiable cryptographic DOCX Undo proof)")
    if e.get("index_action_status") is not None and not verify_entry_index_action_receipt(e).ok:
        parts.append("reject unverified imported index action status")
    proof_check = verify_entry_ownership_proof(e)
    if e.get("drive_action_status") is not None and not verify_entry_drive_action_receipt(e).ok:
        parts.append("reject unverified imported Drive action status")
    elif proof_check.ok and e.get("video_id"):
        how = "permanently delete" if config.is_permanent_undo_delete_enabled() else "move to the Drive Bin"
        parts.append(
            f"{how} <code>{e.get('video_name')}</code> (cryptographic proof present; Drive metadata will be verified)"
        )
    elif e.get("video_id"):
        parts.append(
            f"leave <code>{e.get('video_name')}</code> untouched (no verifiable cryptographic ownership proof)"
        )
    parts.append("offer this recording again on the next /run only if verified")
    return "\n".join(f"• {p}" for p in parts)


def _handle_undo_list(bot: "TelegramBot") -> None:
    """List recent uploads available for undo."""
    undo = UndoStore(config.UNDO_FILE)
    recent = undo.recent(5)
    if not recent:
        bot.send_message("↩️ Nothing to undo — no recent uploads on record.")
        return
    keyboard = [[{
        "text": f"↩️ S{e.get('session', '?')} {e.get('folder_name', 'Unknown')} — {e.get('video_name', 'Unknown')}",
        "callback_data": f"undo:{e['id']}",
    }] for e in recent]
    bot.send_message("↩️ <b>Which upload do you want to undo?</b>", reply_markup={"inline_keyboard": keyboard})


def _handle_undo_ask(bot: "TelegramBot", entry_id: str) -> None:
    """Ask user to confirm undo operation."""
    e = UndoStore(config.UNDO_FILE).get(entry_id)
    if not e or e.get("undone"):
        bot.send_message("ℹ️ That upload was already undone (or is no longer on record).")
        return
    has_video_proof = verify_entry_ownership_proof(e).ok
    has_docx_proof = _has_verified_docx_undo(e)
    if has_video_proof and config.is_permanent_undo_delete_enabled():
        confirm_label = "⚠️ YES, PERMANENTLY DELETE VIDEO"
    elif has_video_proof:
        confirm_label = "✅ Yes, undo (verify & move video to Bin)"
    elif has_docx_proof:
        kind, _ = resolve_entry_index_kind(e)
        kind_label = "Google Doc" if kind == "google_doc" else "DOCX"
        confirm_label = f"✅ Yes, undo verified {kind_label} link (leave video untouched)"
    else:
        confirm_label = "ℹ️ Unverified entry (no Drive changes allowed)"
    bot.send_message(
        f"⚠️ <b>Undo S{e.get('session', '?')} ({e.get('folder_name', 'Unknown')})?</b>\n\nThis will:\n{_describe(e)}",
        reply_markup={"inline_keyboard": [[
            {"text": confirm_label, "callback_data": f"undoyes:{entry_id}"},
            {"text": "✖ Cancel", "callback_data": f"undono:{entry_id}"},
        ]]},
    )


def _resolve_drive_folder_for_entry(e: dict) -> dict | None:
    folder_key = e.get("folder_key")
    if folder_key not in config.FOLDERS:
        grade = str(e.get("grade", "")).upper()
        folder_key = next(
            (key for key, value in config.FOLDERS.items() if value.get("code") == grade),
            None,
        )
    if folder_key not in config.FOLDERS:
        return None
    folder = dict(config.FOLDERS[folder_key])
    if e.get("destination_folder_id"):
        folder["id"] = e["destination_folder_id"]
    return folder


def _sign_and_store_completed_action(
    store: UndoStore,
    e: dict,
    entry_id: str,
    final_status: str,
) -> bool:
    try:
        issued_at = datetime.now(timezone.utc).isoformat()
        receipt = create_drive_action_receipt(entry=e, action_status=final_status, issued_at=issued_at)
        if receipt is None:
            raise RuntimeError(f"Could not sign {final_status!r} Drive action receipt.")
        store.mark_drive_action_completed(
            entry_id,
            final_status,
            receipt=receipt,
            issued_at=issued_at,
        )
        return True
    except Exception as exc:
        log.error("Drive %s succeeded for %s, but saving receipt failed: %s", final_status, entry_id, exc)
        return False


def _execute_verified_video_undo(
    *,
    drive,
    store: UndoStore,
    e: dict,
    entry_id: str,
    proof_check,
    reconcile_status: object,
    lines: list[str],
) -> tuple[bool, bool, str, bool]:
    """Execute or reconcile verified video removal; returns (ok, confirmed, label, receipt_save_failed)."""
    video_name = e.get("video_name", e["video_id"])
    if reconcile_status in ("trashed", "permanently_deleted"):
        rec_res = verify_reconciled_drive_action(drive, e)
        if rec_res.ok:
            lines.append(
                f"🗑️ Reconciled prior confirmed Drive action (<code>{reconcile_status}</code>) "
                f"for <code>{video_name}</code> after live Drive verification."
            )
            return True, True, str(reconcile_status), False
        lines.append(f"🛡️ {rec_res.message}" + (f" ({rec_res.detail})" if rec_res.detail else ""))
        return False, False, "", False

    if not proof_check.ok:
        lines.append(f"ℹ️ Left pre-existing video <code>{video_name}</code> untouched ({proof_check.reason}).")
        return True, False, "", False

    permanent = config.is_permanent_undo_delete_enabled()
    pending_status = "pending_delete" if permanent else "pending_trash"
    was_already_pending = reconcile_status == pending_status

    def _persist_pending() -> None:
        if was_already_pending:
            return
        issued_at = datetime.now(timezone.utc).isoformat()
        pending_receipt = create_drive_action_receipt(entry=e, action_status=pending_status, issued_at=issued_at)
        if pending_receipt is None:
            raise RuntimeError("Could not sign pending Drive action receipt.")
        store.mark_drive_action_pending(entry_id, pending_status, receipt=pending_receipt, issued_at=issued_at)

    removal = verify_and_remove_drive_video(drive, e, permanent=permanent, before_mutation=_persist_pending)
    if removal.outcome in (DriveRemovalOutcome.TRASHED, DriveRemovalOutcome.ALREADY_TRASHED):
        msg = (
            f"🗑️ Moved <code>{video_name}</code> to the Drive Bin (empty the Bin to free the space)."
            if removal.outcome == DriveRemovalOutcome.TRASHED
            else f"🗑️ Video <code>{video_name}</code> was already in the Drive Bin (reconciled safely)."
        )
        lines.append(msg)
        failed = not _sign_and_store_completed_action(store, e, entry_id, "trashed")
        return True, True, "trashed", failed

    if removal.outcome == DriveRemovalOutcome.PERMANENTLY_DELETED:
        lines.append(f"🗑️ Permanently deleted <code>{video_name}</code> from Drive.")
        failed = not _sign_and_store_completed_action(store, e, entry_id, "permanently_deleted")
        return True, True, "permanently_deleted", failed

    if removal.outcome == DriveRemovalOutcome.FILE_NOT_FOUND:
        if reconcile_status == "pending_delete":
            lines.append(
                f"🗑️ Reconciled: Drive file <code>{video_name}</code> was absent (404) "
                "after a signed permanent-delete Undo request."
            )
            failed = not _sign_and_store_completed_action(store, e, entry_id, "permanently_deleted")
            return True, True, "permanently_deleted", failed
        lines.append(
            f"⚠️ Drive file not found (404) for <code>{video_name}</code>; missing Drive metadata alone "
            "cannot prove completion. Local state was preserved."
        )
        return False, False, "", False

    if removal.outcome in (DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED, DriveRemovalOutcome.METADATA_UNAVAILABLE):
        if not was_already_pending:
            try:
                store.clear_drive_action_pending(entry_id)
            except Exception:
                pass
        prefix = "🛡️ Ownership verification failed" if removal.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED else "⚠️ Drive metadata could not be retrieved"
        lines.append(f"{prefix}: {removal.detail or removal.message}")
        return False, False, "", False

    lines.append(f"⚠️ {removal.message}")
    return False, False, "", False


def _execute_verified_index_undo(
    *,
    drive,
    docs,
    folder: dict,
    store: UndoStore,
    e: dict,
    entry_id: str,
    reconcile_index_status: object,
    lines: list[str],
) -> tuple[bool, Optional[DocxRevertOutcome], str]:
    """Execute verified DOCX or native Google Docs Undo; never proceed to video removal on failure."""
    kind, _ = resolve_entry_index_kind(e)
    docs_client = docs
    if kind == "google_doc" and docs_client is None:
        docs_client = get_docs_service(folder)
    was_pending_or_reverted = reconcile_index_status in ("pending_revert", "reverted")

    def _persist_pending_revert() -> None:
        if was_pending_or_reverted:
            return
        issued_at = datetime.now(timezone.utc).isoformat()
        pending_receipt = create_index_action_receipt(
            entry=e, action_status="pending_revert", issued_at=issued_at,
        )
        if pending_receipt is None:
            raise RuntimeError("Could not sign pending index Undo receipt.")
        store.mark_index_action_pending(
            entry_id, "pending_revert", receipt=pending_receipt, issued_at=issued_at,
        )

    docx_res = verify_and_revert_docx_in_drive(
        drive, e, docs=docs_client, before_mutation=_persist_pending_revert,
    )
    if docx_res.ok:
        if docx_res.outcome == DocxRevertOutcome.REVERTED or reconcile_index_status == "pending_revert":
            try:
                issued_at = datetime.now(timezone.utc).isoformat()
                done_receipt = create_index_action_receipt(
                    entry=e, action_status="reverted", issued_at=issued_at,
                )
                if done_receipt is None:
                    raise RuntimeError("Could not sign completed index Undo receipt.")
                store.mark_index_action_completed(
                    entry_id, "reverted", receipt=done_receipt, issued_at=issued_at,
                )
            except Exception as exc:
                log.error("Index revert succeeded for %s, but saving receipt failed: %s", entry_id, exc)
                lines.append(f"⚠️ Index link was reverted, but saving completion receipt failed ({exc}).")
                return False, docx_res.outcome, f"Receipt save failed: {exc}"
        lines.append(f"📝 {docx_res.message}")
        return True, docx_res.outcome, ""

    if not was_pending_or_reverted and docx_res.outcome in (
        DocxRevertOutcome.VERIFICATION_FAILED,
        DocxRevertOutcome.CELL_MODIFIED,
        DocxRevertOutcome.FILE_NOT_FOUND,
        DocxRevertOutcome.METADATA_UNAVAILABLE,
    ):
        try:
            store.clear_index_action_pending(entry_id)
        except Exception:
            pass
    return False, docx_res.outcome, (docx_res.detail or docx_res.message)


def _handle_undo_yes(bot: "TelegramBot", entry_id: str, *, docs=None) -> None:
    """Perform Undo only after cryptographic proofs, receipts, config bindings, and live Drive checks."""
    store = UndoStore(config.UNDO_FILE)
    e = store.get(entry_id)
    if not e or e.get("undone"):
        bot.send_message("ℹ️ That upload was already undone (or is no longer on record).")
        return

    proof_check = verify_entry_ownership_proof(e)
    reconcile_status = e.get("drive_action_status")
    receipt_check = verify_entry_drive_action_receipt(e) if reconcile_status is not None else None
    reconcile_index_status = e.get("index_action_status")
    index_receipt_check = verify_entry_index_action_receipt(e) if reconcile_index_status is not None else None

    docx_claimed = e.get("docx_updated") is True
    docx_sig_check = verify_entry_index_undo_authorization(e) if docx_claimed else None
    docx_cfg_check = verify_configured_docx_target(e, docx_sig_check.proof) if (docx_sig_check and docx_sig_check.ok) else None
    docx_authorized = bool(docx_claimed and docx_sig_check and docx_sig_check.ok and docx_cfg_check and docx_cfg_check.ok)

    if reconcile_index_status is not None and (not index_receipt_check or not index_receipt_check.ok):
        reason = index_receipt_check.reason if index_receipt_check else "Missing index action receipt."
        bot.send_message(
            f"🛡️ <b>DOCX Undo verification failed:</b> {reason} "
            "Imported or unauthenticated index action statuses are not accepted; nothing was changed and local state was preserved."
        )
        return

    if reconcile_status is not None and (not receipt_check or not receipt_check.ok or not proof_check.ok):
        reason = receipt_check.reason if receipt_check else proof_check.reason
        bot.send_message(
            f"🛡️ <b>Drive action verification failed:</b> {reason} "
            "Imported or unauthenticated action statuses are not accepted; nothing was changed and local state was preserved."
        )
        return

    if docx_claimed and not docx_authorized:
        reason = (
            docx_cfg_check.reason
            if (docx_sig_check and docx_sig_check.ok and docx_cfg_check)
            else (docx_sig_check.reason if docx_sig_check else "Missing DOCX Undo proof.")
        )
        bot.send_message(
            f"🛡️ <b>DOCX Undo verification failed:</b> {reason} "
            "Historical record preserved; Drive document and local state were not modified."
        )
        return

    if not proof_check.ok and not docx_authorized:
        if e.get("video_id"):
            bot.send_message(
                f"🛡️ <b>Ownership verification failed:</b> {proof_check.reason} "
                "Nothing was changed; the Drive file and state were preserved."
            )
        else:
            bot.send_message(
                "⚠️ This historical Undo entry does not prove the bot created the Drive video "
                "or changed its recording index. Nothing was changed; the file and state were preserved."
            )
        return

    folder = _resolve_drive_folder_for_entry(e)
    if folder is None:
        bot.send_message("⚠️ This Undo entry has no verified Grade account mapping. Nothing was changed.")
        return

    try:
        drive = get_drive_service(folder)
    except Exception as exc:
        bot.send_message(f"❌ <b>Google Drive auth failed for {folder['name']}:</b> {exc}")
        return

    lines = [f"↩️ <b>Undo S{e.get('session', '?')} ({e.get('folder_name', 'Unknown')})</b>"]
    ok = True
    drive_action_confirmed = False
    drive_action_label = ""
    local_drive_status_save_failed = False

    if docx_authorized:
        try:
            idx_ok, idx_outcome, idx_detail = _execute_verified_index_undo(
                drive=drive,
                docs=docs,
                folder=folder,
                store=store,
                e=e,
                entry_id=entry_id,
                reconcile_index_status=reconcile_index_status,
                lines=lines,
            )
        except Exception as exc:
            log.error("Index Undo initialization failed for %s: %s", entry_id, exc, exc_info=True)
            bot.send_message(
                f"⚠️ <b>Index Undo failed:</b> {exc}. "
                "The linked video and local state were preserved — tap Undo again to retry."
            )
            return
        if not idx_ok:
            # Never trash or delete the linked video when Google Docs / DOCX Undo fails.
            if idx_outcome == DocxRevertOutcome.CELL_MODIFIED:
                bot.send_message(
                    f"🛡️ <b>DOCX Undo aborted to protect later edits:</b> {idx_detail} "
                    "The video and local state were preserved."
                )
            elif idx_outcome == DocxRevertOutcome.VERIFICATION_FAILED:
                bot.send_message(f"🛡️ <b>DOCX Undo verification failed:</b> {idx_detail}")
            else:
                bot.send_message(
                    f"⚠️ <b>Index Undo failed:</b> {idx_detail} "
                    "The linked video was left untouched and this stays in /undo — tap Undo again to retry."
                )
            return

    if e.get("video_id"):
        vid_ok, drive_action_confirmed, drive_action_label, local_drive_status_save_failed = _execute_verified_video_undo(
            drive=drive,
            store=store,
            e=e,
            entry_id=entry_id,
            proof_check=proof_check,
            reconcile_status=reconcile_status,
            lines=lines,
        )
        if not vid_ok:
            ok = False

    if ok:
        try:
            state = StateStore(config.STATE_FILE)
            if e.get("state_destination") and e.get("rec_key"):
                state.forget_destination(e["rec_key"], e["state_destination"])
            elif e.get("rec_key"):
                state.forget(e["rec_key"])
            store.mark_undone(entry_id)
            if local_drive_status_save_failed:
                raise RuntimeError("Drive action status write failed earlier during this Undo operation.")
            lines.append("🔁 The recording will be offered again on the next /run.")
        except Exception as exc:
            log.error("Local Undo-state persistence failed after Drive action: %s", exc, exc_info=True)
            if drive_action_confirmed:
                lines.append(
                    f"⚠️ <b>Reconciliation required:</b> Drive already confirmed (<code>{drive_action_label}</code>), "
                    f"but local Undo-state persistence failed ({exc}). "
                    "Do not assume Drive was untouched — tap Undo again to reconcile local state safely."
                )
            else:
                lines.append(
                    f"⚠️ Local Undo-state persistence failed ({exc}); tap Undo again to retry."
                )
    else:
        lines.append("Some steps failed, so this stays in /undo — tap it again to retry.")
    bot.send_message("\n".join(lines))
