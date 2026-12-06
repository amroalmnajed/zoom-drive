"""Shared per-destination upload and recording-index lifecycle."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import uuid
import config
from typing import Any, Optional

from drive_api import upload_recording
from state import StateStore
from undo_store import UndoStore
from undo_ownership import (
    DRIVE_FILE_METADATA_FIELDS,
    create_docx_completion_receipt,
    create_docx_undo_proof,
    create_gdoc_completion_receipt,
    create_gdoc_undo_proof,
    verify_drive_metadata_matches_proof,
    verify_ownership_proof_signature,
)
from docx_updater import update_docx_in_drive, verify_configured_index_link

log = logging.getLogger("zoom_to_drive")


class UploadLifecycleError(RuntimeError):
    pass


def _validate_existing_drive_video(
    *,
    drive,
    drive_id: str,
    folder: dict,
    destination: dict,
    filename: str,
    rec,
    prior: dict,
) -> tuple[dict[str, Any], bool, Optional[dict[str, Any]]]:
    """Fetch and verify live Drive video metadata (and ownership proof if claimed)."""
    metadata = drive.files().get(
        fileId=drive_id,
        fields=DRIVE_FILE_METADATA_FIELDS,
        supportsAllDrives=True,
    ).execute()
    if not isinstance(metadata, dict) or not metadata.get("id") or metadata.get("trashed"):
        raise UploadLifecycleError(
            f"Previously uploaded Drive file {drive_id} is missing or trashed; refusing unverified completion."
        )
    if metadata.get("name") and metadata["name"] != filename:
        raise UploadLifecycleError(
            f"Previously uploaded Drive file {drive_id} has an unexpected filename; refusing index modification."
        )
    parents = metadata.get("parents") or []
    if folder["id"] not in parents:
        raise UploadLifecycleError(
            f"Previously uploaded Drive file {drive_id} is not verified in the configured Part folder."
        )
    if getattr(rec, "file_size", None) and metadata.get("size") and int(metadata["size"]) != int(rec.file_size):
        raise UploadLifecycleError(
            f"Previously uploaded Drive file {drive_id} has a different size from this Zoom recording."
        )

    prior_proof = prior.get("ownership_proof")
    if prior.get("video_owned") is True and not isinstance(prior_proof, dict):
        raise UploadLifecycleError(
            f"Destination claims video_owned for {drive_id}, but lacks a verifiable ownership_proof."
        )
    sig_res = verify_ownership_proof_signature(
        prior_proof,
        expected_file_id=drive_id,
        expected_destination_folder_id=destination["folder_id"],
    )
    meta_res = (
        verify_drive_metadata_matches_proof(metadata, sig_res.proof)
        if sig_res.ok and sig_res.proof
        else None
    )
    if (prior.get("video_owned") is True or prior_proof is not None) and not (sig_res.ok and meta_res and meta_res.ok):
        raise UploadLifecycleError(
            f"Existing Drive file {drive_id} failed cryptographic or live-metadata ownership verification."
        )
    verified_owned = bool(sig_res.ok and meta_res and meta_res.ok)
    return metadata, verified_owned, (sig_res.proof if verified_owned else None)


def _revalidate_prior_terminal_state(
    *,
    drive,
    rec,
    folder: dict,
    destination: dict,
    session_num: int,
    filename: str,
    prior: dict,
    docs: Any = None,
) -> tuple[bool, Optional[dict[str, Any]], int]:
    """Never trust prior 'verified' without live video + ownership + configured index checks."""
    status = prior.get("status")
    drive_id = prior.get("drive_file_id")
    if status == "verified" and (not isinstance(drive_id, str) or not drive_id.strip()):
        raise UploadLifecycleError("Destination marked 'verified' lacks a verifiable drive_file_id.")
    if status == "needs_revalidation" and (not isinstance(drive_id, str) or not drive_id.strip()):
        return False, None, session_num

    effective_session = int(prior.get("session_number", session_num))
    metadata, verified_owned, verified_proof = _validate_existing_drive_video(
        drive=drive,
        drive_id=str(drive_id),
        folder=folder,
        destination=destination,
        filename=filename,
        rec=rec,
        prior=prior,
    )
    live_link = metadata.get("webViewLink") or ""
    prior_link = prior.get("web_view_link") or ""
    link = live_link or prior_link
    when = rec.local_start() if hasattr(rec, "local_start") else None
    idx_ok, idx_detail = verify_configured_index_link(
        drive,
        destination["folder_id"],
        destination["index_file_id"],
        effective_session,
        link,
        when,
        docs=docs,
        folder=folder,
    )
    if idx_ok:
        return True, {
            "metadata": metadata,
            "verified_owned": verified_owned,
            "verified_proof": verified_proof,
            "link": link,
        }, effective_session
    if status == "verified":
        raise UploadLifecycleError(f"Restored or prior 'verified' destination failed live index check: {idx_detail}")
    return False, {
        "metadata": metadata,
        "verified_owned": verified_owned,
        "verified_proof": verified_proof,
        "link": link,
    }, effective_session


def _build_stage1_index_fields(
    snapshot: dict,
    *,
    destination: dict,
    operation_id: str,
    session_num: int,
    link: str,
) -> dict[str, Any]:
    """Build Stage 1 pre-write index snapshot fields and proof for Google Docs or DOCX."""
    snap_session = snapshot.get("session_number", session_num)
    snap_row_label = snapshot.get("row_label") or f"session {snap_session}"
    snap_row_mode = snapshot.get("row_identity_mode") or "session"
    snap_row_date = snapshot.get("row_date_text") or ""
    snap_kind = snapshot.get("index_kind") or (
        "google_doc" if snapshot.get("original_cell_snapshot") else "docx"
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    fields: dict[str, Any] = {
        "index_kind": snap_kind,
        "docx_id": snapshot["file_id"],
        "docx_name": snapshot["file_name"],
        "docx_row_label": snap_row_label,
        "docx_row_mode": snap_row_mode,
        "docx_row_date": snap_row_date,
    }
    if snap_kind == "google_doc":
        pre_rev = snapshot.get("pre_revision_id", "")
        orig_snap = snapshot.get("original_cell_snapshot") or []
        fields["gdoc_pre_revision_id"] = pre_rev
        fields["original_cell_snapshot"] = orig_snap
        fields["gdoc_undo_proof"] = create_gdoc_undo_proof(
            index_file_id=snapshot["file_id"],
            destination_folder_id=destination["folder_id"],
            operation_id=operation_id,
            session_number=snap_session,
            row_label=snap_row_label,
            row_identity_mode=snap_row_mode,
            row_date_text=snap_row_date,
            link=link,
            pre_revision_id=pre_rev,
            original_cell_snapshot=orig_snap,
            created_at=now_iso,
        )
        return fields
    orig_xml = snapshot["original_cell_xml"]
    fields["original_cell_xml"] = orig_xml
    fields["docx_undo_proof"] = create_docx_undo_proof(
        index_file_id=snapshot["file_id"],
        destination_folder_id=destination["folder_id"],
        operation_id=operation_id,
        session_number=snap_session,
        row_label=snap_row_label,
        row_identity_mode=snap_row_mode,
        row_date_text=snap_row_date,
        link=link,
        original_cell_xml=orig_xml,
        created_at=now_iso,
    )
    return fields


def _finalize_index_proof_fields(
    *,
    stored_index: dict,
    index_info: dict,
    destination: dict,
    operation_id: str,
    session_num: int,
    link: str,
) -> tuple[bool, dict[str, Any], dict[str, Any]]:
    """Resolve verified Stage 1+2 index proofs for state_store and undo_store."""
    index_kind = (
        index_info.get("index_kind")
        or stored_index.get("index_kind")
        or ("google_doc" if (stored_index.get("original_cell_snapshot") or index_info.get("original_cell_snapshot")) else "docx")
    )
    docx_id = stored_index.get("docx_id") or index_info.get("file_id")
    docx_name = stored_index.get("docx_name") or index_info.get("file_name")
    row_label = index_info.get("row_label") or stored_index.get("docx_row_label") or ""
    row_mode = index_info.get("docx_row_mode") or stored_index.get("docx_row_mode") or "session"
    row_date = (
        index_info.get("docx_row_date") if "docx_row_date" in index_info else stored_index.get("docx_row_date", "")
    ) or ""
    now_iso = datetime.now(timezone.utc).isoformat()

    if index_kind == "google_doc":
        orig_snap = stored_index.get("original_cell_snapshot") or index_info.get("original_cell_snapshot", [])
        post_snap = index_info.get("post_cell_snapshot") or []
        pre_rev = stored_index.get("gdoc_pre_revision_id") or index_info.get("pre_revision_id") or ""
        post_rev = index_info.get("post_revision_id") or ""
        updated = bool(orig_snap and docx_id and pre_rev)
        proof = stored_index.get("gdoc_undo_proof")
        receipt = None
        if updated:
            if proof is None and index_info.get("status") == "updated":
                proof = index_info.get("gdoc_undo_proof") or (
                    create_gdoc_undo_proof(
                        index_file_id=docx_id, destination_folder_id=destination["folder_id"],
                        operation_id=operation_id, session_number=session_num,
                        row_label=row_label, row_identity_mode=row_mode, row_date_text=row_date,
                        link=link, pre_revision_id=pre_rev, original_cell_snapshot=orig_snap, created_at=now_iso,
                    ) if row_label else None
                )
            if proof is not None and row_label and post_snap and post_rev:
                receipt = create_gdoc_completion_receipt(
                    index_file_id=docx_id, destination_folder_id=destination["folder_id"],
                    operation_id=operation_id, session_number=session_num,
                    row_label=row_label, row_identity_mode=row_mode, row_date_text=row_date,
                    link=link, pre_revision_id=pre_rev, post_revision_id=post_rev,
                    original_cell_snapshot=orig_snap, post_cell_snapshot=post_snap, created_at=now_iso,
                )
        extra = {
            "index_kind": "google_doc",
            "docx_id": docx_id,
            "docx_name": docx_name,
            "docx_row_label": row_label if updated else None,
            "docx_row_mode": row_mode if updated else None,
            "docx_row_date": row_date if updated else None,
            "gdoc_pre_revision_id": pre_rev if updated else None,
            "gdoc_post_revision_id": post_rev if updated else None,
            "original_cell_snapshot": orig_snap if updated else [],
            "post_cell_snapshot": post_snap if updated else [],
            "gdoc_undo_proof": proof if updated else None,
            "gdoc_completion_receipt": receipt if updated else None,
        }
        return updated, extra, (extra if updated else {})

    orig_xml = stored_index.get("original_cell_xml") or index_info.get("original_cell_xml", [])
    post_xml = index_info.get("post_cell_xml") or []
    updated = bool(orig_xml and docx_id)
    proof = stored_index.get("docx_undo_proof")
    receipt = None
    if updated:
        if proof is None and index_info.get("status") == "updated":
            proof = index_info.get("docx_undo_proof") or (
                create_docx_undo_proof(
                    index_file_id=docx_id, destination_folder_id=destination["folder_id"],
                    operation_id=operation_id, session_number=session_num,
                    row_label=row_label, row_identity_mode=row_mode, row_date_text=row_date,
                    link=link, original_cell_xml=orig_xml, created_at=now_iso,
                ) if row_label else None
            )
        if proof is not None and row_label and post_xml:
            receipt = create_docx_completion_receipt(
                index_file_id=docx_id, destination_folder_id=destination["folder_id"],
                operation_id=operation_id, session_number=session_num,
                row_label=row_label, row_identity_mode=row_mode, row_date_text=row_date,
                link=link, original_cell_xml=orig_xml, post_cell_xml=post_xml, created_at=now_iso,
            )
    state_part = {
        "index_kind": "docx",
        "docx_id": docx_id,
        "docx_name": docx_name,
        "docx_row_label": row_label if updated else None,
        "docx_row_mode": row_mode if updated else None,
        "docx_row_date": row_date if updated else None,
        "original_cell_xml": orig_xml,
        "post_cell_xml": post_xml if updated else [],
        "docx_undo_proof": proof if updated else None,
        "docx_completion_receipt": receipt if updated else None,
    }
    undo_part = dict(state_part) if updated else {}
    return updated, state_part, undo_part


def complete_destination(
    *, bot, drive, zoom, rec, grade_folder: dict, folder: dict, destination: dict,
    session_num: int, filename: str, state_store: StateStore, undo: UndoStore,
    shutdown_requested: bool = False, docs: Any = None,
) -> bool:
    """Upload once, then retry index-only until both live video and index are independently verified."""
    dest_key = destination["destination_key"]
    prior = state_store.get_destination(rec.key, dest_key) or {}
    try:
        if bool(shutdown_requested() if callable(shutdown_requested) else shutdown_requested):
            raise UploadLifecycleError("Upload interrupted before starting due to shutdown.")

        prior_status = prior.get("status")
        drive_id = prior.get("drive_file_id")
        result: dict[str, Any] | None = None

        if prior_status in {"verified", "needs_revalidation"}:
            fully_verified, reval_info, session_num = _revalidate_prior_terminal_state(
                drive=drive,
                rec=rec,
                folder=folder,
                destination=destination,
                session_num=session_num,
                filename=filename,
                prior=prior,
                docs=docs,
            )
            if fully_verified and reval_info is not None:
                if prior_status != "verified":
                    state_store.mark_destination(
                        rec.key,
                        dest_key,
                        "verified",
                        topic=rec.topic,
                        grade=destination["grade"],
                        part_number=destination["part_number"],
                        destination_folder_id=destination["folder_id"],
                        index_file_id=destination["index_file_id"],
                        session_number=session_num,
                        drive_file_id=reval_info["metadata"]["id"],
                        web_view_link=reval_info["link"],
                        video_owned=reval_info["verified_owned"],
                        ownership_proof=reval_info["verified_proof"],
                    )
                bot.send_message(f"ℹ️ <code>{filename}</code> is already verified in {folder['name']}.")
                return True
            if reval_info is not None:
                result = {
                    **reval_info["metadata"],
                    "existing": not reval_info["verified_owned"],
                    "created": reval_info["verified_owned"],
                    "ownership_verified": reval_info["verified_owned"],
                    "ownership_proof": reval_info["verified_proof"],
                }

        if result is None:
            if drive_id and prior_status in {"video_uploaded", "index_pending", "index_updated", "failed"}:
                metadata, verified_owned, verified_proof = _validate_existing_drive_video(
                    drive=drive,
                    drive_id=drive_id,
                    folder=folder,
                    destination=destination,
                    filename=filename,
                    rec=rec,
                    prior=prior,
                )
                result = {
                    **metadata,
                    "existing": not verified_owned,
                    "created": verified_owned,
                    "ownership_verified": verified_owned,
                    "ownership_proof": verified_proof,
                }
                session_num = int(prior.get("session_number", session_num))
            else:
                state_store.mark_destination(
                    rec.key, dest_key, "uploading",
                    topic=rec.topic, grade=destination["grade"],
                    part_number=destination["part_number"],
                    destination_folder_id=destination["folder_id"],
                    index_file_id=destination["index_file_id"],
                    session_number=session_num,
                )
                result = upload_recording(
                    drive, zoom, rec, folder, session_num, bot=bot,
                    shutdown_requested=shutdown_requested,
                )
                if not result or not result.get("id"):
                    raise UploadLifecycleError("Uploader did not return a verified Drive file.")

        drive_id = result["id"]
        candidate_proof = result.get("ownership_proof")
        proof_sig = verify_ownership_proof_signature(
            candidate_proof,
            expected_file_id=drive_id,
            expected_destination_folder_id=destination["folder_id"],
        )
        video_owned = bool(
            result.get("created") is True
            and result.get("ownership_verified") is True
            and proof_sig.ok
            and proof_sig.proof is not None
        )
        ownership_proof = proof_sig.proof if video_owned else None
        operation_id = (
            (ownership_proof["operation_id"] if ownership_proof else None)
            or prior.get("operation_id")
            or uuid.uuid4().hex
        )
        link = result.get("webViewLink") or prior.get("web_view_link")
        state_store.mark_destination(
            rec.key, dest_key, "video_uploaded",
            topic=rec.topic, grade=destination["grade"],
            part_number=destination["part_number"],
            destination_folder_id=destination["folder_id"],
            index_file_id=destination["index_file_id"],
            session_number=session_num, drive_file_id=drive_id,
            web_view_link=link, video_owned=video_owned,
            operation_id=operation_id, ownership_proof=ownership_proof,
        )
        if not link:
            metadata = drive.files().get(
                fileId=drive_id, fields="id,webViewLink,trashed", supportsAllDrives=True
            ).execute()
            link = metadata.get("webViewLink")
        if not link:
            raise UploadLifecycleError("Drive file has no webViewLink; the recording index cannot be updated.")

        state_store.mark_destination(
            rec.key, dest_key, "index_pending",
            topic=rec.topic, grade=destination["grade"],
            part_number=destination["part_number"],
            destination_folder_id=destination["folder_id"],
            index_file_id=destination["index_file_id"],
            session_number=session_num, drive_file_id=drive_id,
            web_view_link=link, video_owned=video_owned,
            operation_id=operation_id, ownership_proof=ownership_proof,
        )

        def _save_index_snapshot(snapshot: dict) -> None:
            snap_fields = _build_stage1_index_fields(
                snapshot,
                destination=destination,
                operation_id=operation_id,
                session_num=session_num,
                link=link,
            )
            state_store.mark_destination(
                rec.key, dest_key, "index_pending",
                topic=rec.topic, grade=destination["grade"],
                part_number=destination["part_number"],
                destination_folder_id=destination["folder_id"],
                index_file_id=destination["index_file_id"],
                session_number=session_num, drive_file_id=drive_id,
                web_view_link=link, video_owned=video_owned,
                operation_id=operation_id, ownership_proof=ownership_proof,
                **snap_fields,
            )

        update_kwargs: dict[str, Any] = {
            "index_file_id": destination["index_file_id"],
            "before_write": _save_index_snapshot,
            "folder": folder,
        }
        if docs is not None:
            update_kwargs["docs"] = docs
        index_info = update_docx_in_drive(
            drive, destination["folder_id"], rec, link, session_num, **update_kwargs,
        )
        if index_info.get("status") not in {"updated", "already_linked"}:
            raise UploadLifecycleError(
                f"Video exists, but recording index is not verified "
                f"({index_info.get('status', 'unknown')}): {index_info.get('detail', '')}"
            )

        stored_index = state_store.get_destination(rec.key, dest_key) or {}
        folder_key = next(
            (key for key, value in config.FOLDERS.items() if value.get("code") == destination["grade"]),
            None,
        )
        if folder_key is None:
            raise UploadLifecycleError(f"No Grade OAuth/token configuration exists for {destination['grade']}.")

        docx_updated, index_state_fields, undo_extra_fields = _finalize_index_proof_fields(
            stored_index=stored_index,
            index_info=index_info,
            destination=destination,
            operation_id=operation_id,
            session_num=session_num,
            link=link,
        )
        state_fields: dict[str, Any] = {
            "topic": rec.topic, "grade": destination["grade"],
            "part_number": destination["part_number"],
            "destination_folder_id": destination["folder_id"],
            "index_file_id": destination["index_file_id"],
            "session_number": session_num, "drive_file_id": drive_id,
            "web_view_link": link, "video_owned": video_owned,
            "operation_id": operation_id,
            "ownership_proof": ownership_proof,
            "index_result": index_info.get("status"),
            "index_file_id_verified": index_info.get("file_id", destination["index_file_id"]),
            **index_state_fields,
        }

        state_store.mark_destination(rec.key, dest_key, "index_updated", **state_fields)

        if video_owned or docx_updated:
            undo_payload: dict[str, Any] = {
                "idempotency_key": f"{rec.key}:{dest_key}:{drive_id}",
                "rec_key": rec.key,
                "state_destination": dest_key,
                "topic": rec.topic,
                "folder_key": folder_key,
                "folder_name": folder["name"],
                "grade": destination["grade"],
                "part_number": destination["part_number"],
                "destination_folder_id": destination["folder_id"],
                "session": session_num,
                "video_name": filename,
                "video_id": drive_id,
                "video_uploaded": video_owned,
                "video_owned": video_owned,
                "ownership": "created_by_this_operation" if video_owned else "pre_existing",
                "operation_id": operation_id,
                "ownership_proof": ownership_proof,
                "link": link,
                "docx_updated": docx_updated,
            }
            if docx_updated:
                undo_payload.update(undo_extra_fields)
            else:
                undo_payload.update({
                    "docx_id": None,
                    "docx_name": None,
                    "docx_row_label": None,
                    "docx_row_mode": None,
                    "docx_row_date": None,
                    "original_cell_xml": [],
                    "post_cell_xml": [],
                    "docx_undo_proof": None,
                    "docx_completion_receipt": None,
                })
            entry_id = undo.add(undo_payload)
            bot.send_message(
                f"Done with <code>{filename}</code> in {folder['name']}. Made a mistake?",
                reply_markup={"inline_keyboard": [[
                    {"text": "↩️ Undo this change", "callback_data": f"undo:{entry_id}"}
                ]]},
            )
        state_store.mark_destination(rec.key, dest_key, "verified", **state_fields)
        bot.send_message(
            f"✅ <b>Verified:</b> <code>{filename}</code> in {folder['name']} "
            "(video + recording index)."
        )
        return True
    except Exception as exc:
        current = state_store.get_destination(rec.key, dest_key) or prior
        stored_session = current.get("session_number")
        if not isinstance(stored_session, int) or isinstance(stored_session, bool) or stored_session < 1:
            stored_session = session_num
        state_store.mark_destination(
            rec.key, dest_key, "failed",
            topic=rec.topic, grade=destination["grade"],
            part_number=destination["part_number"],
            destination_folder_id=destination["folder_id"],
            index_file_id=destination["index_file_id"],
            session_number=stored_session,
            drive_file_id=current.get("drive_file_id"),
            web_view_link=current.get("web_view_link"),
            video_owned=bool(current.get("video_owned") and current.get("ownership_proof")),
            operation_id=current.get("operation_id"),
            ownership_proof=current.get("ownership_proof"),
            error=str(exc),
        )
        log.error("Destination lifecycle failed for %s (%s): %s", rec.key, dest_key, exc, exc_info=True)
        bot.send_message(
            f"⚠️ <b>Not fully complete in {folder['name']}:</b> {exc}. "
            "The destination remains retryable; an existing video will not be uploaded again."
        )
        return False
