"""Observe receipts at the trusted desktop workspace boundary."""
import asyncio
import re

from .local_compute import phase, record_receipt
from .media import ensure_media_buffer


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


async def restore_image_reference(session, run, host, key):
    """Rehydrate a host artifact ID from the same workspace after a session restart."""
    media = ensure_media_buffer(session)
    if key in media.image_store or not re.fullmatch(r"[0-9a-f]{16}", key):
        return
    listing = await host("artifact.list", {"runId": run["runId"], "scoped": "deliverables" in run})
    items = listing.get("items", []) if isinstance(listing, dict) else listing
    for receipt in items or ():
        if isinstance(receipt, dict) and receipt.get("id") == key:
            media.register_artifact(receipt, from_index=True)
            break
