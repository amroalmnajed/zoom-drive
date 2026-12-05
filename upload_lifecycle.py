"""Shared per-destination upload and recording-index lifecycle."""
from __future__ import annotations

import logging
import config
from typing import Any

from drive_api import upload_recording
from state import StateStore
from undo_store import UndoStore
from docx_updater import update_docx_in_drive

log = logging.getLogger("zoom_to_drive")


class UploadLifecycleError(RuntimeError):
    pass


def complete_destination(
    *, bot, drive, zoom, rec, grade_folder: dict, folder: dict, destination: dict,
    session_num: int, filename: str, state_store: StateStore, undo: UndoStore,
    shutdown_requested: bool = False,
) -> bool:
    """Upload once, then retry index-only until both video and index are verified."""
    dest_key = destination["destination_key"]
    prior = state_store.get_destination(rec.key, dest_key) or {}
    try:
        if prior.get("status") == "verified":
            bot.send_message(
                f"ℹ️ <code>{filename}</code> is already verified in {folder['name']}."
            )
            return True

        if bool(shutdown_requested() if callable(shutdown_requested) else shutdown_requested):
            raise UploadLifecycleError("Upload interrupted before starting due to shutdown.")

        drive_id = prior.get("drive_file_id")
        result: dict[str, Any]
        if drive_id and prior.get("status") in {
            "video_uploaded", "index_pending", "index_updated", "failed"
        }:
            metadata = drive.files().get(
                fileId=drive_id,
                fields="id,name,size,webViewLink,trashed,parents",
                supportsAllDrives=True,
            ).execute()
            if not metadata.get("id") or metadata.get("trashed"):
                raise UploadLifecycleError(
                    f"Previously uploaded Drive file {drive_id} is missing or trashed; refusing a duplicate upload."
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
            result = {
                **metadata,
                "existing": not bool(prior.get("video_owned")),
                "created": bool(prior.get("video_owned")),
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
            if not result:
                raise UploadLifecycleError("Uploader did not return a verified Drive file.")
            if not result.get("id"):
                raise UploadLifecycleError("Uploader returned no Drive file ID; upload is not complete.")

        drive_id = result.get("id")
        if not drive_id:
            raise UploadLifecycleError("No Drive file ID is available for index processing.")
        video_owned = bool(result.get("created") is True or prior.get("video_owned") is True)
        link = result.get("webViewLink") or prior.get("web_view_link")
        state_store.mark_destination(
            rec.key, dest_key, "video_uploaded",
            topic=rec.topic, grade=destination["grade"],
            part_number=destination["part_number"],
            destination_folder_id=destination["folder_id"],
            index_file_id=destination["index_file_id"],
            session_number=session_num, drive_file_id=drive_id,
            web_view_link=link, video_owned=video_owned,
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
        )

        def _save_index_snapshot(snapshot: dict) -> None:
            state_store.mark_destination(
                rec.key, dest_key, "index_pending",
                topic=rec.topic, grade=destination["grade"],
                part_number=destination["part_number"],
                destination_folder_id=destination["folder_id"],
                index_file_id=destination["index_file_id"],
                session_number=session_num, drive_file_id=drive_id,
                web_view_link=link, video_owned=video_owned,
                docx_id=snapshot["file_id"],
                docx_name=snapshot["file_name"],
                original_cell_xml=snapshot["original_cell_xml"],
            )

        index_info = update_docx_in_drive(
            drive, destination["folder_id"], rec, link, session_num,
            index_file_id=destination["index_file_id"],
            before_write=_save_index_snapshot,
        )
        if index_info.get("status") not in {"updated", "already_linked"}:
            raise UploadLifecycleError(
                f"Video exists, but recording index is not verified "
                f"({index_info.get('status', 'unknown')}): {index_info.get('detail', '')}"
            )

        stored_index = state_store.get_destination(rec.key, dest_key) or {}
        index_snapshot = stored_index.get("original_cell_xml") or index_info.get("original_cell_xml", [])
        docx_id = stored_index.get("docx_id") or index_info.get("file_id")
        docx_name = stored_index.get("docx_name") or index_info.get("file_name")
        docx_updated = bool(index_snapshot and docx_id)
        folder_key = next(
            (key for key, value in config.FOLDERS.items() if value.get("code") == destination["grade"]),
            None,
        )
        if folder_key is None:
            raise UploadLifecycleError(f"No Grade OAuth/token configuration exists for {destination['grade']}.")

        state_fields = {
            "topic": rec.topic, "grade": destination["grade"],
            "part_number": destination["part_number"],
            "destination_folder_id": destination["folder_id"],
            "index_file_id": destination["index_file_id"],
            "session_number": session_num, "drive_file_id": drive_id,
            "web_view_link": link, "video_owned": video_owned,
            "index_result": index_info.get("status"),
            "index_file_id_verified": index_info.get("file_id", destination["index_file_id"]),
            "docx_id": docx_id, "docx_name": docx_name,
            "original_cell_xml": index_snapshot,
        }
        state_store.mark_destination(rec.key, dest_key, "index_updated", **state_fields)

        if video_owned or docx_updated:
            entry_id = undo.add({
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
                "link": link,
                "docx_id": docx_id if docx_updated else None,
                "docx_name": docx_name if docx_updated else None,
                "docx_updated": docx_updated,
                "original_cell_xml": index_snapshot if docx_updated else [],
            })
            bot.send_message(
                f"Done with <code>{filename}</code> in {folder['name']}. Made a mistake?",
                reply_markup={"inline_keyboard": [[
                    {"text": "↩️ Undo this change", "callback_data": f"undo:{entry_id}"}
                ]]},
            )
        # Mark as verified only after the Undo record is durable.
        state_store.mark_destination(rec.key, dest_key, "verified", **state_fields)
        bot.send_message(
            f"✅ <b>Verified:</b> <code>{filename}</code> in {folder['name']} "
            "(video + recording index)."
        )
        return True
    except Exception as exc:
        # Keep Drive identity and ownership so a subsequent run retries the index, not the video.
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
            video_owned=bool(current.get("video_owned")),
            error=str(exc),
        )
        log.error("Destination lifecycle failed for %s (%s): %s", rec.key, dest_key, exc, exc_info=True)
        bot.send_message(
            f"⚠️ <b>Not fully complete in {folder['name']}:</b> {exc}. "
            "The destination remains retryable; an existing video will not be uploaded again."
        )
        return False
