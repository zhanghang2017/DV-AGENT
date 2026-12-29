"""Observe receipts at the trusted desktop workspace boundary."""
from pathlib import Path
import asyncio
import hashlib
import re

from .errors import AppError
from .local_compute import phase, record_receipt
from .media import ensure_media_buffer


_SCOPE_OR_ACCESS_ERROR_HINTS = (
    "无权访问",
    "权限",
    "已删除",
    "隔离资源",
    "FORBIDDEN",
    "PERMISSION_DENIED",
)


def artifact_host(host_call, session):
    """Bind artifact registration and commit acknowledgements to a run. Follow the host RPC deadline."""
    async def host(method, payload, **options):
        if method in {"artifact.write", "artifact.edit", "artifact.submit"}:
            phase("submitting")
            pending = asyncio.create_task(host_call(method, payload, **options))

            def acknowledge(receipt):
                if isinstance(receipt, dict):
                    record_receipt(receipt)
                    ensure_media_buffer(session).register_artifact(receipt)
                return receipt

            try:
                return acknowledge(await asyncio.shield(pending))
            except asyncio.CancelledError:
                # A host commit is bounded by its RPC deadline. Reconcile its receipt
                # before finalizing cancellation, even if the request won the race.
                try:
                    acknowledge(await pending)
                except Exception:
                    pass
                raise
        result = await host_call(method, payload, **options)
        if method == "workspace.exec" and isinstance(result, dict):
            for receipt in result.get("artifacts", ()):
                if isinstance(receipt, dict):
                    record_receipt(receipt)
                    ensure_media_buffer(session).register_artifact(receipt)
        if method == "artifact.list":
            items = result.get("items", []) if isinstance(result, dict) else result
            for receipt in items or ():
                if isinstance(receipt, dict):
                    ensure_media_buffer(session).register_artifact(receipt, from_index=True)
        return result

    return host


def _has_usable_image(media, key_id: str) -> bool:
    entry = media.image_store.get(key_id)
    if not isinstance(entry, dict):
        return False
    b64 = entry.get("b64")
    if isinstance(b64, str) and b64.strip():
        return True
    disk_path = entry.get("path")
    if isinstance(disk_path, str) and disk_path.strip() and Path(disk_path).is_file():
        if hasattr(media, "_resolve_source_entry"):
            try:
                _, resolved_ent = media._resolve_source_entry(key_id)
                return isinstance(resolved_ent, dict) and bool(resolved_ent.get("b64"))
            except AppError as err:
                if err.code in ("PERMISSION_DENIED", "FORBIDDEN"):
                    raise
                return False
        return True
    return False


async def restore_image_reference(session, run, host, key):
    """Rehydrate a host artifact or unified image resource after cache eviction or restart."""
    media = ensure_media_buffer(session)
    raw_key = str(key or "").strip()
    if not raw_key:
        return
    resolved = media.resolve_alias(raw_key) if hasattr(media, "resolve_alias") else raw_key
    if _has_usable_image(media, resolved) or _has_usable_image(media, raw_key):
        return
    if re.fullmatch(r"[0-9a-f]{16}", raw_key) and callable(host):
        listing = await host("artifact.list", {"runId": run["runId"], "scoped": "deliverables" in run})
        items = listing.get("items", []) if isinstance(listing, dict) else listing
        for receipt in items or ():
            if isinstance(receipt, dict) and receipt.get("id") == raw_key:
                media.register_artifact(receipt, from_index=True)
                if _has_usable_image(media, resolved) or _has_usable_image(media, raw_key):
                    return
                break
    if not callable(host):
        return
    context = getattr(session, "context", None)
    chat_id = str((getattr(context, "chat", None) or {}).get("id") or run.get("chatId") or "").strip()
    payload = {
        "runId": run.get("runId") or "",
        "resourceId": raw_key,
        "encoding": "base64",
    }
    if chat_id:
        payload["chatId"] = chat_id
    if run.get("profileId"):
        payload["profileId"] = run["profileId"]
    if run.get("parentRunId"):
        payload["parentRunId"] = run["parentRunId"]
    try:
        res = await host("resource.read", payload)
    except Exception as err:
        msg = str(err)
        if any(hint in msg for hint in _SCOPE_OR_ACCESS_ERROR_HINTS):
            raise AppError(msg, "PERMISSION_DENIED") from err
        return
    if not isinstance(res, dict):
        return
    b64 = res.get("dataBase64")
    mime = str(res.get("mimeType") or (res.get("ref") or {}).get("mimeType") or "").strip()
    if not (isinstance(b64, str) and b64 and mime.startswith("image/")):
        return
    desc = res.get("descriptor") if isinstance(res.get("descriptor"), dict) else {}
    ref_meta = res.get("ref") if isinstance(res.get("ref"), dict) else {}
    provider = str(desc.get("provider") or "").strip()
    is_shot = provider == "playwright_output"
    ver_num = ref_meta.get("version") or desc.get("version") or 1
    version_str = f"{raw_key}:v{ver_num}"
    media.image_store[raw_key] = {
        "id": raw_key,
        "resourceId": raw_key,
        "b64": b64,
        "mimeType": mime,
        "name": str(ref_meta.get("name") or desc.get("name") or f"{raw_key}.png"),
        "version": version_str,
        "content_hash": hashlib.sha256(b64.encode("ascii", "ignore")).hexdigest()[:16],
        "tool": "resource_read",
        "kind": "screenshot" if is_shot else "original",
        "imageKind": "browser_screenshot" if is_shot else "other",
        "purpose": "observation" if is_shot else "asset",
    }
