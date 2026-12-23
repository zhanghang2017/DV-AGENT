"""Interaction unit parser for legal compaction boundaries, protocol checks, and chunking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .errors import AppError

VALID_ORIGINS = frozenset({"user", "runtime", "model", "tool"})


def message_origin(message: dict[str, Any]) -> str:
    """Return orthogonal internal origin ('user'|'runtime'|'model'|'tool').

    Legacy messages without explicit origin metadata fall back strictly by structural
    role/markers rather than user-facing text prefixes.
    """
    explicit = message.get("origin")
    if isinstance(explicit, str) and explicit in VALID_ORIGINS:
        return explicit
    meta = message.get("meta")
    if isinstance(meta, dict):
        meta_origin = meta.get("origin")
        if isinstance(meta_origin, str) and meta_origin in VALID_ORIGINS:
            return meta_origin
        if meta.get("runtimeInjected") is True:
            return "runtime"
    if message.get("isRuntime") is True:
        return "runtime"
    role = message.get("role")
    if role == "tool":
        return "tool"
    if role == "assistant":
        return "model"
    if role == "system":
        return "runtime"
    return "user"


def with_origin(message: dict[str, Any], origin: str) -> dict[str, Any]:
    """Return a shallow copy of message tagged with internal origin metadata."""
    if origin not in VALID_ORIGINS:
        raise ValueError(f"Unsupported message origin: {origin}")
    return {**message, "origin": origin}


@dataclass(frozen=True)
class InteractionUnit:
    """Atomic, non-splittable slice of conversation messages."""

    start: int
    end: int
    kind: str  # 'user' | 'runtime' | 'assistant_text' | 'tool_batch'
    origin: str
    call_ids: tuple[str, ...] = ()
    is_complete: bool = True
    is_frontier: bool = False


def parse_interaction_units(messages: list[dict[str, Any]]) -> list[InteractionUnit]:
    """Parse messages into legal, non-splittable interaction units.

    Raises AppError(..., 'PROTOCOL_ERROR') on orphan tool results, duplicate
    tool_call_id results, or incomplete tool batches followed by newer turns.
    """
    units: list[InteractionUnit] = []
    n = len(messages)
    i = 0
    while i < n:
        msg = messages[i]
        role = msg.get("role")
        origin = message_origin(msg)

        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            raise AppError(
                f"检测到孤立的工具结果消息 (tool_call_id={call_id or 'empty'})",
                "PROTOCOL_ERROR",
            )

        if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
            expected_ids: list[str] = []
            seen_call_ids: set[str] = set()
            for tc in msg["tool_calls"]:
                if not isinstance(tc, dict) or not tc.get("id"):
                    raise AppError("工具调用缺少有效 id", "PROTOCOL_ERROR")
                cid = str(tc["id"])
                if cid in seen_call_ids:
                    raise AppError(f"检测到重复的工具调用 id ({cid})", "PROTOCOL_ERROR")
                seen_call_ids.add(cid)
                expected_ids.append(cid)

            expected_set = set(expected_ids)
            received_ids: set[str] = set()
            j = i + 1
            while j < n and messages[j].get("role") == "tool":
                t_msg = messages[j]
                cid = str(t_msg.get("tool_call_id") or "")
                if not cid or cid not in expected_set:
                    raise AppError(
                        f"检测到孤立的工具结果消息 (tool_call_id={cid or 'empty'})",
                        "PROTOCOL_ERROR",
                    )
                if cid in received_ids:
                    raise AppError(
                        f"检测到重复的工具结果消息 (tool_call_id={cid})",
                        "PROTOCOL_ERROR",
                    )
                received_ids.add(cid)
                j += 1

            is_complete = len(received_ids) == len(expected_set)
            if not is_complete and j < n:
                missing = [cid for cid in expected_ids if cid not in received_ids]
                raise AppError(
                    f"检测到缺失工具调用结果 ({', '.join(missing)})",
                    "PROTOCOL_ERROR",
                )

            units.append(
                InteractionUnit(
                    start=i,
                    end=j,
                    kind="tool_batch",
                    origin=origin,
                    call_ids=tuple(expected_ids),
                    is_complete=is_complete,
                    is_frontier=not is_complete,
                )
            )
            i = j
            continue

        kind = (
            "runtime"
            if origin == "runtime"
            else ("assistant_text" if role == "assistant" else "user")
        )
        units.append(
            InteractionUnit(
                start=i,
                end=i + 1,
                kind=kind,
                origin=origin,
            )
        )
        i += 1

    # Mark any incomplete tail unit and everything following a frontier as protected frontier.
    frontier_seen = False
    resolved: list[InteractionUnit] = []
    for unit in units:
        if unit.is_frontier:
            frontier_seen = True
        if frontier_seen and not unit.is_frontier:
            resolved.append(
                InteractionUnit(
                    start=unit.start,
                    end=unit.end,
                    kind=unit.kind,
                    origin=unit.origin,
                    call_ids=unit.call_ids,
                    is_complete=unit.is_complete,
                    is_frontier=True,
                )
            )
        else:
            resolved.append(unit)
    return resolved


def legal_compact_splits(units: list[InteractionUnit]) -> list[int]:
    """Return all legal message split indices (strictly > 0) before any frontier."""
    splits: list[int] = []
    for idx, unit in enumerate(units):
        if unit.is_frontier:
            break
        # Never compact past the last non-frontier unit if it leaves nothing unless caller decides,
        # but every unit boundary before a frontier is structurally legal.
        if idx > 0:
            splits.append(unit.start)
    # Also include the end of the last complete non-frontier unit if followed by another unit.
    if units and not units[-1].is_frontier and units[-1].end not in splits and units[-1].start > 0:
        pass
    return splits


def default_compact_split(units: list[InteractionUnit]) -> int:
    """Choose the default compaction split boundary preserving the latest user turn or recent rounds."""
    non_frontier = [u for u in units if not u.is_frontier]
    if len(non_frontier) < 2:
        return 0
    user_units = [u for u in non_frontier if u.kind == "user" and u.origin == "user"]
    if len(user_units) >= 2:
        return user_units[-1].start
    tool_batches = [u for u in non_frontier if u.kind == "tool_batch"]
    if len(tool_batches) > 2:
        return tool_batches[-2].start
    return 0


def earlier_legal_split(units: list[InteractionUnit], current_split: int) -> int:
    """Step back to an earlier legal InteractionUnit boundary (never mid-unit split // 2)."""
    candidates = [u.start for u in units if not u.is_frontier and 0 < u.start < current_split]
    if not candidates:
        return 0
    # Step back roughly to the middle of legal unit boundaries, not raw message index.
    mid = len(candidates) // 2
    return candidates[mid]


def chunk_units_by_tokens(
    messages: list[dict[str, Any]],
    units: list[InteractionUnit],
    token_budget: int,
    token_fn: Callable[[list[dict[str, Any]]], int],
) -> list[list[dict[str, Any]]]:
    """Group complete InteractionUnits into chunks fitting token_budget without splitting a unit."""
    if not units:
        return []
    chunks: list[list[dict[str, Any]]] = []
    current_chunk: list[dict[str, Any]] = []
    for unit in units:
        unit_msgs = messages[unit.start : unit.end]
        if current_chunk and token_fn(current_chunk + unit_msgs) > token_budget:
            chunks.append(current_chunk)
            current_chunk = list(unit_msgs)
        else:
            current_chunk.extend(unit_msgs)
    if current_chunk:
        chunks.append(current_chunk)
    return chunks
