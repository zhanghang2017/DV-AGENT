"""Unified ScopedWorker execution model for Explore, Distill, and Parallel Tasks.

Implements:
- WorkerSpec & WorkerReceipt contracts (business-agnostic).
- Unified read-only ToolRegistry filtering with explicit empty-set semantics,
  per-call eligibility re-checking, and scoped resource ref isolation.
- Run-scoped Suspend / Resume lifecycle with LRU eviction (max 3 suspended workers),
  permission shrinkage checks, resource version change detection, and no-change
  cached receipt reuse (0 model calls).
- Shared root ExecutionLedger budget enforcement and configurable reasoning effort.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, Literal

from .browser_state import PAGE_MUTATING_TOOLS
from .compact import estimate_text_tokens
from .context import now
from .errors import AppError, BudgetExceeded
from .execution import ExecutionLedger, SummaryModel, empty_notes, within_budget
from .media import RunMediaBuffer, ensure_media_buffer
from .research_intent import extract_fenced_json
from .skills import read_skill

WorkerLifecycle = Literal["ephemeral", "run_scoped"]
WorkerStatus = Literal["created", "running", "completed", "suspended", "failed", "cancelled", "released"]
ReceiptStatus = Literal["completed", "partial", "failed", "cancelled"]

MAX_SUSPENDED_WORKERS = 3
DEFAULT_WORKER_CONCURRENCY = 3
MAX_WORKER_CONCURRENCY = 8
EPHEMERAL_WORKER_MAX_REQUESTS = 4
RUN_SCOPED_WORKER_MAX_REQUESTS = 8
COMPACT_RECEIPT_MAX_TOKENS = 1200

VALID_REASONING_EFFORTS = frozenset({"inherit", "low", "medium", "high", "xhigh"})

# Tools unconditionally forbidden inside any V1 read-only ScopedWorker.
WORKER_FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    PAGE_MUTATING_TOOLS
    | {
        "explore",
        "parallel_tasks",
        "ask_user",
        "task_state_update",
        "task_state_read",
        "plan_submit",
        "todo_update",
        "uncertain_action_resolve",
        "verification_submit",
    }
)

# Default browser tools excluded for general parallel workers unless explicitly opted in.
WORKER_DEFAULT_EXCLUDED_TOOLS: frozenset[str] = WORKER_FORBIDDEN_TOOLS | frozenset({
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_find",
    "browser_wait_for",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_tabs",
})

READONLY_WORKER_CONTRACT = (
    "[子任务通用契约]\n"
    "1. 工具纪律：先看结构骨架，优先用 tool_result_read(expr/query) 精准筛选，禁止盲目从头分页通读。\n"
    "2. 原值保真：ID、路径、坐标、数值、枚举值、错误码必须原样保留，禁止概括或润色。\n"
    "3. 可回溯坐标：关键条目附带 sourceRef（JSON 用 <ref>#<path>，文本/日志用 <ref>#L<start>-L<end>），供主代理按需核验。\n"
    "4. 输出纪律：有 resultSchema 时严格输出紧凑 JSON；显式声明省略项与不确定项，禁止编造。"
)


@dataclass(frozen=True)
class WorkerSpec:
    """Declarative, read-only specification for a ScopedWorker task."""

    objective: str
    context_refs: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] | None = None
    lifecycle: WorkerLifecycle = "ephemeral"
    reasoning_effort: str = "inherit"
    result_schema: dict[str, Any] | None = None
    scope_id: str | None = None
    role: str = ""
    system_hint: str = ""
    model_id: str = ""
    skill_refs: tuple[str, ...] | None = None
    image_refs: tuple[str, ...] = ()
    confirmed_constraints: tuple[str, ...] = ()


@dataclass
class WorkerReceipt:
    """Unified structured receipt returned by every ScopedWorker execution."""

    worker_id: str
    status: ReceiptStatus
    summary: str = ""
    findings: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    result_ref: str | None = None
    stop_reason: str = ""
    resumable: bool = False
    structured: Any = None
    output: str = ""
    error: str = ""
    partial_output: str = ""
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "workerId": self.worker_id,
            "status": self.status,
            "summary": self.summary,
            "findings": list(self.findings),
            "constraints": list(self.constraints),
            "sourceRefs": list(self.source_refs),
            "unresolved": list(self.unresolved),
            "resultRef": self.result_ref,
            "stopReason": self.stop_reason,
            "resumable": self.resumable,
        }

    def to_compat_dict(self, item_id: str) -> dict[str, Any]:
        """Return backward-compatible parallel_tasks item payload enriched with receipt fields."""
        ok = self.status == "completed" or (self.status == "partial" and bool(self.output) and not self.error)
        payload: dict[str, Any] = {
            "id": item_id,
            "workerId": self.worker_id,
            "status": self.status,
            "ok": ok,
            "stopReason": self.stop_reason,
            "resumable": self.resumable,
        }
        if self.output:
            payload["output"] = self.output
        if self.structured is not None:
            payload["structured"] = self.structured
        if self.status == "partial":
            payload["partial"] = True
            if self.partial_output:
                payload["partialOutput"] = self.partial_output
        if self.error:
            payload["error"] = self.error
        if self.summary:
            payload["summary"] = self.summary
        if self.findings:
            payload["findings"] = list(self.findings)
        if self.constraints:
            payload["constraints"] = list(self.constraints)
        if self.source_refs:
            payload["sourceRefs"] = list(self.source_refs)
        if self.unresolved:
            payload["unresolved"] = list(self.unresolved)
        if self.result_ref:
            payload["resultRef"] = self.result_ref
        if self.cached:
            payload["cached"] = True
        return payload


def is_worker_write_enabled(settings: dict[str, Any] | None) -> bool:
    """Return True only when controlled Worker write delegation is explicitly enabled (default False)."""
    if not isinstance(settings, dict):
        return False
    flags = settings.get("v3Flags")
    if isinstance(flags, dict) and isinstance(flags.get("workerWriteDelegation"), bool):
        return flags["workerWriteDelegation"]
    if isinstance(settings.get("workerWriteDelegation"), bool):
        return settings["workerWriteDelegation"]
    return False


def revoke_worker_write_scope(parent_run: dict[str, Any] | None, scope_id: str | None) -> None:
    """Revoke a delegated worker write scope on the parent run (takes effect before next write dispatch)."""
    if not isinstance(parent_run, dict) or not isinstance(scope_id, str) or not scope_id.strip():
        return
    clean = scope_id.strip()
    revoked = parent_run.get("_revokedWriteScopes")
    if isinstance(revoked, list):
        if clean not in revoked:
            revoked.append(clean)
    else:
        parent_run["_revokedWriteScopes"] = [clean]


def is_worker_write_scope_revoked(parent_run: dict[str, Any] | None, scope_id: str | None) -> bool:
    """Return True if scope_id has been revoked on parent_run."""
    if not isinstance(parent_run, dict) or not isinstance(scope_id, str) or not scope_id.strip():
        return False
    revoked = parent_run.get("_revokedWriteScopes")
    if not isinstance(revoked, (list, set, frozenset, tuple)):
        return False
    return scope_id.strip() in revoked


def is_tool_readonly_eligible(source_registry: Any, name: str, *, explore_only: bool = False) -> bool:
    """Check whether a tool in source_registry is currently eligible for a read-only worker."""
    if name in WORKER_FORBIDDEN_TOOLS:
        return False
    if source_registry.classifications.get(name) != "readonly":
        return False
    desc = source_registry.descriptor(name) if hasattr(source_registry, "descriptor") else None
    caps = desc.capabilities if desc and isinstance(desc.capabilities, dict) else {}
    if caps.get("mutatesPage") is True:
        return False
    if caps.get("access") in ("write", "eval", "tab"):
        return False
    if desc is not None and desc.effect_type == "mutation":
        return False
    if explore_only:
        if desc is None or caps.get("exploreEligible") is not True:
            return False
    return True


def is_tool_write_delegatable(source_registry: Any, name: str) -> bool:
    """Check whether a tool declares controlled, conditional, target-resolvable worker write delegation.

    Strictly business-agnostic: relies only on ToolDescriptor capabilities and target resolver.
    """
    if name in WORKER_FORBIDDEN_TOOLS:
        return False
    desc = source_registry.descriptor(name) if hasattr(source_registry, "descriptor") else None
    if desc is None:
        return False
    caps = desc.capabilities if isinstance(desc.capabilities, dict) else {}
    if caps.get("workerWriteDelegatable") is not True:
        return False
    if caps.get("conditionalWrite") is not True:
        return False
    if caps.get("access") in ("eval", "tab") or caps.get("mutatesPage") is True:
        return False
    if not callable(getattr(desc, "resolve_write_targets", None)):
        return False
    return True


def record_trusted_result_ref(run: dict[str, Any] | None, ref: str | None) -> None:
    """Record a runtime-verified offloaded result ref on run['_ownResultRefs'] as a JSON-safe list."""
    if not isinstance(run, dict) or not isinstance(ref, str) or not ref.strip():
        return
    clean = ref.strip()
    own = run.get("_ownResultRefs")
    if isinstance(own, list):
        if clean not in own:
            own.append(clean)
    elif isinstance(own, (set, frozenset, tuple)):
        items = list(dict.fromkeys(str(r).strip() for r in own if isinstance(r, str) and r.strip()))
        if clean not in items:
            items.append(clean)
        run["_ownResultRefs"] = items
    else:
        run["_ownResultRefs"] = [clean]


def collect_trusted_parent_refs(
    parent_run: dict[str, Any] | None,
    parent_chat: dict[str, Any] | None = None,
) -> set[str]:
    """Collect trusted resource refs actually held by the parent run from host/runtime records.

    Never trusts model-submitted contextResources, model-generated receipts, unverified entries,
    or historical chat traces.
    """
    trusted: set[str] = set()
    if isinstance(parent_run, dict):
        for key in ("_ownResultRefs", "_authorizedRefs"):
            raw = parent_run.get(key)
            if isinstance(raw, (set, frozenset, list, tuple)):
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        trusted.add(item.strip())
        facts = parent_run.get("executionFacts")
        if isinstance(facts, dict):
            for res in facts.get("resources") or ():
                if not isinstance(res, dict):
                    continue
                if res.get("trustLevel") == "host_verified" or bool(res.get("callId")):
                    ref = res.get("ref")
                    if isinstance(ref, str) and ref.strip():
                        trusted.add(ref.strip())
        for cres in parent_run.get("contextResources") or ():
            if not isinstance(cres, dict):
                continue
            if cres.get("source") == "model":
                continue
            if cres.get("sourceCallId") or cres.get("trusted") is True or cres.get("hostVerified") is True:
                ref = cres.get("ref")
                if isinstance(ref, str) and ref.strip():
                    trusted.add(ref.strip())
    if isinstance(parent_chat, dict):
        compact_state = parent_chat.get("compact")
        if isinstance(compact_state, dict):
            for ev in compact_state.get("evicted") or ():
                if isinstance(ev, dict):
                    rref = ev.get("resultRef")
                    if isinstance(rref, str) and rref.strip():
                        trusted.add(rref.strip())
    return trusted


def check_worker_resource_access(
    ref: str | None,
    *,
    authorized_refs: set[str] | frozenset[str] | None,
    own_refs: set[str] | frozenset[str] | None = None,
) -> None:
    """Enforce unified worker resource access: permitted_refs = authorized_refs | own_refs."""
    clean_ref = str(ref or "").strip()
    permitted: set[str] = set()
    if isinstance(authorized_refs, (set, frozenset, list, tuple)):
        permitted.update(str(r).strip() for r in authorized_refs if isinstance(r, str) and r.strip())
    if isinstance(own_refs, (set, frozenset, list, tuple)):
        permitted.update(str(r).strip() for r in own_refs if isinstance(r, str) and r.strip())
    if not clean_ref or clean_ref not in permitted:
        raise AppError(
            f"无权读取未授权的外存引用：{clean_ref or '(empty)'}",
            "RESOURCE_ACCESS_DENIED",
        )


def build_scoped_worker_registry(
    source_registry: Any,
    *,
    registry_cls: type | None = None,
    excluded_tools: set[str] | frozenset[str] | None = None,
    allowed_tools: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    authorized_refs: set[str] | frozenset[str] | None = frozenset(),
    own_refs: set[str] | list[str] | None = None,
    recheck_on_call: bool = True,
    allow_write: bool = False,
    write_grant: dict[str, Any] | None = None,
    parent_run: dict[str, Any] | None = None,
) -> Any:
    """Build a permission-intersected ToolRegistry for a ScopedWorker.

    Default is strictly read-only (`allow_write=False`). Controlled write tools are
    registered only when:
      1. `allow_write=True` and `write_grant` is a valid runtime-issued grant;
      2. `allowed_tools` explicitly names the tool (never granted implicitly);
      3. `write_grant['allowedTools']` authorizes the tool;
      4. The tool's descriptor declares `workerWriteDelegatable`, `conditionalWrite`,
         and a `resolve_write_targets` hook.

    Explicitly distinguishes ``allowed_tools is None`` (no extra whitelist restriction)
    from an explicit empty collection ``allowed_tools == frozenset()`` (zero tools available).
    Always enforces explicit ``authorized_refs`` (default empty set, never skipped).
    """
    cls = registry_cls or type(source_registry)
    worker_registry = cls()

    # Explicit empty tool set -> zero tools (never fall back to all readonly tools).
    if allowed_tools is not None and len(allowed_tools) == 0:
        return worker_registry

    effective_authorized_refs: frozenset[str] = (
        frozenset(str(r).strip() for r in authorized_refs if isinstance(r, str) and r.strip())
        if isinstance(authorized_refs, (set, frozenset, list, tuple))
        else frozenset()
    )
    allowed_set = frozenset(allowed_tools) if allowed_tools is not None else None
    excluded = WORKER_DEFAULT_EXCLUDED_TOOLS if excluded_tools is None else (frozenset(excluded_tools) | WORKER_FORBIDDEN_TOOLS)

    grant_valid = (
        allow_write is True
        and isinstance(write_grant, dict)
        and bool(str(write_grant.get("scopeId") or "").strip())
        and write_grant.get("revoked") is not True
        and not is_worker_write_scope_revoked(parent_run, write_grant.get("scopeId"))
        and bool(write_grant.get("allowedTargets"))
    )
    grant_write_tools: frozenset[str] = (
        frozenset(str(t).strip() for t in (write_grant.get("allowedTools") or ()) if isinstance(t, str) and t.strip())
        if grant_valid
        else frozenset()
    )
    grant_scope_id = str(write_grant.get("scopeId") or "").strip() if grant_valid else ""

    def _wrap_handler(tool_name: str, orig_handler: Any, orig_source: Any, *, is_write_tool: bool = False) -> Any:
        async def _guarded(args: Any) -> Any:
            if recheck_on_call:
                entry = source_registry.entries.get(tool_name)
                if not entry or entry[1] is not orig_handler or source_registry.sources.get(tool_name) != orig_source:
                    raise AppError("工具在当前子任务中不可用或权限已变更", "WORKER_PERMISSION")
                if is_write_tool:
                    if (
                        not grant_valid
                        or (isinstance(write_grant, dict) and write_grant.get("revoked") is True)
                        or is_worker_write_scope_revoked(parent_run, grant_scope_id)
                        or not is_tool_write_delegatable(source_registry, tool_name)
                    ):
                        raise AppError("子任务写入权限已撤销或不再可用", "WORKER_PERMISSION")
                else:
                    if not is_tool_readonly_eligible(source_registry, tool_name):
                        raise AppError("工具在当前子任务中不可用或权限已变更", "WORKER_PERMISSION")
            if tool_name == "tool_result_read":
                raw_ref = ""
                if isinstance(args, dict):
                    raw_ref = str(args.get("ref") or args.get("resultRef") or "").strip()
                check_worker_resource_access(
                    raw_ref,
                    authorized_refs=effective_authorized_refs,
                    own_refs=own_refs,
                )
            return await orig_handler(args)

        return _guarded

    for name, (definition, handler, limit_key, legacy_name) in source_registry.entries.items():
        if allowed_set is not None and name not in allowed_set:
            continue
        if name in excluded or (excluded_tools is None and name.startswith("browser_")):
            continue
        readonly_ok = is_tool_readonly_eligible(source_registry, name)
        write_ok = (
            not readonly_ok
            and grant_valid
            and allowed_set is not None
            and name in allowed_set
            and name in grant_write_tools
            and is_tool_write_delegatable(source_registry, name)
        )
        if not readonly_ok and not write_ok:
            continue
        desc = source_registry.descriptor(name) if hasattr(source_registry, "descriptor") else None
        caps = desc.capabilities if desc and isinstance(desc.capabilities, dict) else {}
        protocol = source_registry.protocols.get(name, "builtin")
        source = source_registry.sources.get(name)
        wrapped = (
            _wrap_handler(name, handler, source, is_write_tool=write_ok)
            if (recheck_on_call or name == "tool_result_read" or write_ok)
            else handler
        )
        effective_cls = source_registry.classifications.get(name, "side_effect") if write_ok else "readonly"
        worker_registry.register(
            definition,
            wrapped,
            limit_key,
            legacy_name,
            protocol=protocol,
            classification=effective_cls,
            source=source,
            deferred=source_registry.is_deferred(name) if hasattr(source_registry, "is_deferred") else None,
            capabilities=caps or None,
            effect_type=desc.effect_type if desc else None,
            builtin_trusted=desc.builtin_trusted if desc else False,
            locator_fields=desc.locator_fields if desc else None,
            untrusted_output=desc.untrusted_output if desc else None,
            allow_offload=desc.allow_offload if desc else True,
            pre_dispatch=desc.pre_dispatch if desc else None,
            resolve_write_targets=desc.resolve_write_targets if desc else None,
            normalize_result=desc.normalize_result if desc else None,
            execution=desc.execution if desc else None,
        )
        if desc is not None and hasattr(worker_registry, "descriptors"):
            worker_registry.descriptors[name] = replace(desc)
    return worker_registry


def resolve_worker_reasoning_effort(
    worker_model: dict[str, Any],
    requested_effort: str | None,
    *,
    explore_mode: str | None = None,
) -> None:
    """Apply configured reasoning effort without blanket-downgrading all workers to low."""
    if explore_mode:
        # Explore mode compatibility is handled by explore.configure().
        return
    req = str(requested_effort or "inherit").strip().lower()
    if req not in VALID_REASONING_EFFORTS:
        raise AppError(f"不支持的 reasoningEffort 配置：{requested_effort}", "INVALID_ARGUMENT")
    if req == "inherit":
        return
    worker_model["reasoningEffort"] = req


def normalize_workspace_path(path: Any) -> str:
    """Normalize workspace path for consistent identity comparison when workspaceId is absent."""
    if not isinstance(path, str) or not path.strip():
        return ""
    return os.path.normcase(os.path.normpath(path.strip()))


def normalize_confirmed_constraints(run: dict[str, Any] | None) -> tuple[str, ...]:
    """Return a canonical tuple representation of parent confirmedConstraints."""
    if not isinstance(run, dict):
        return ()
    raw = run.get("confirmedConstraints")
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            val = item.strip()
            if val:
                out.append(val)
        elif item is not None:
            out.append(json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    return tuple(out)


def canonical_schema_digest(schema: dict[str, Any] | None) -> str:
    """Return a deterministic digest for a JSON Schema dict, or empty string when None."""
    if not isinstance(schema, dict):
        return ""
    raw = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def collect_image_versions(parent_rt: Any, image_refs: tuple[str, ...] | list[str]) -> dict[str, str | None]:
    """Snapshot deterministic content/version digests for requested imageRefs."""
    if not image_refs:
        return {}
    media = ensure_media_buffer(parent_rt)
    versions: dict[str, str | None] = {}
    for ref in image_refs:
        try:
            resolved_id, entry = media._resolve_source_entry(ref)
            ver = str(entry.get("version") or "").strip()
            b64 = str(entry.get("b64") or "")
            digest = hashlib.sha256(b64.encode("utf-8", errors="replace")).hexdigest()[:16] if b64 else ""
            versions[ref] = f"{resolved_id}:{ver}:{digest}" if (ver or digest) else None
        except Exception:
            versions[ref] = None
    return versions


def collect_skill_versions(
    parent_settings: dict[str, Any] | None,
    skill_ids: set[str] | frozenset[str] | tuple[str, ...] | list[str] | None,
) -> dict[str, str | None]:
    """Snapshot deterministic content digests of SKILL.md and skill text files for each authorized skill."""
    from pathlib import Path

    if not skill_ids:
        return {}
    skills_cfg = parent_settings.get("skills") if isinstance(parent_settings, dict) else None
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(skills_cfg, list):
        for s in skills_cfg:
            if isinstance(s, dict) and s.get("enabled") and s.get("directory") and s.get("id"):
                by_id[str(s["id"])] = s
                if s.get("name"):
                    by_id[str(s["name"])] = s
    versions: dict[str, str | None] = {}
    for sid in sorted(set(str(x) for x in skill_ids if isinstance(x, str) and x.strip())):
        matched = by_id.get(sid)
        if not matched:
            versions[sid] = None
            continue
        try:
            root = Path(matched["directory"]).resolve(strict=True)
            h = hashlib.sha256()
            doc = read_skill(matched["directory"], "SKILL.md")
            h.update(b"SKILL.md\0")
            h.update(str(doc).encode("utf-8", errors="replace"))
            # Include digest of other text files in skill directory so reference updates invalidate Resume.
            extra_files: list[Path] = []
            for idx, p in enumerate(sorted(root.rglob("*"))):
                if idx >= 200:
                    break
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                if rel == "SKILL.md" or any(part.startswith(".") for part in p.relative_to(root).parts):
                    continue
                if p.stat().st_size <= 100000:
                    extra_files.append(p)
            for p in extra_files:
                rel = p.relative_to(root).as_posix()
                try:
                    raw = p.read_bytes()
                    if b"\0" in raw:
                        continue
                    h.update(b"\0")
                    h.update(rel.encode("utf-8", errors="replace"))
                    h.update(b"\0")
                    h.update(raw)
                except OSError:
                    continue
            versions[sid] = f"{normalize_workspace_path(matched['directory'])}:{h.hexdigest()[:24]}"
        except Exception:
            versions[sid] = None
    return versions


def collect_resource_versions(run: dict[str, Any], refs: tuple[str, ...] | list[str]) -> dict[str, str | None]:
    """Snapshot known resource versions from parent run['contextResources'] for given refs."""
    resources = run.get("contextResources") if isinstance(run, dict) else None
    by_ref: dict[str, dict[str, Any]] = {}
    if isinstance(resources, list):
        for item in resources:
            if isinstance(item, dict) and isinstance(item.get("ref"), str):
                by_ref[item["ref"]] = item
    versions: dict[str, str | None] = {}
    for ref in refs:
        entry = by_ref.get(ref)
        if entry is not None and entry.get("version") is not None and str(entry.get("version")).strip():
            versions[ref] = str(entry["version"]).strip()
        else:
            versions[ref] = None
    return versions


def export_worker_evidence_to_parent(
    parent_run: dict[str, Any],
    *,
    parent_call_id: str,
    receipt: WorkerReceipt,
) -> None:
    """Export controlled parent-referenceable evidence records without forging parent tool call IDs."""
    if not isinstance(parent_run, dict) or not parent_call_id:
        return
    if not receipt.source_refs and not receipt.findings:
        return
    records = parent_run.setdefault("evidenceRecords", [])
    if not isinstance(records, list):
        return
    records.append({
        "id": f"worker_ev_{uuid.uuid4().hex[:10]}",
        "sourceCallId": parent_call_id,
        "kind": "worker_receipt",
        "workerId": receipt.worker_id,
        "status": receipt.status,
        "workerSourceRefs": list(receipt.source_refs[:16]),
        "summary": (receipt.summary or "")[:300],
    })
    if len(records) > 200:
        del records[:-200]


class ScopedWorker:
    """Runtime-owned isolated read-only worker instance supporting Run-scoped Suspend/Resume."""

    def __init__(
        self,
        *,
        worker_id: str,
        spec: WorkerSpec,
        parent_run_id: str,
        profile_id: str,
        workspace_id: str,
        context: Any,
        ledger: ExecutionLedger,
        own_refs: list[str] | set[str],
        authorized_skills: set[str] | None,
        allowed_tool_names: frozenset[str],
        resource_versions: dict[str, str | None],
        chat_id: str = "",
        workspace_path: str = "",
        image_versions: dict[str, str | None] | None = None,
        skill_versions: dict[str, str | None] | None = None,
        prior_budget_spent: int = 0,
    ) -> None:
        self.worker_id = worker_id
        self.spec = spec
        self.parent_run_id = parent_run_id
        self.profile_id = profile_id
        self.workspace_id = workspace_id
        self.chat_id = str(chat_id or "")
        self.workspace_path = normalize_workspace_path(workspace_path)
        self.context = context
        self.ledger = ledger
        self.own_refs = own_refs
        self.authorized_skills = set(authorized_skills) if authorized_skills is not None else None
        self.allowed_tool_names = allowed_tool_names
        self.resource_versions = dict(resource_versions)
        self.image_versions = dict(image_versions or {})
        self.skill_versions = dict(skill_versions or {})
        self.prior_budget_spent = max(0, int(prior_budget_spent or 0))
        self.status: WorkerStatus = "created"
        self.last_receipt: WorkerReceipt | None = None
        self.last_used_at: float = time.monotonic()
        self.active_lock = asyncio.Lock()

    def suspend(self, receipt: WorkerReceipt) -> None:
        self.last_receipt = receipt
        self.status = "suspended"
        self.last_used_at = time.monotonic()

    def release(self) -> None:
        self.status = "released"
        self.last_used_at = time.monotonic()
        if self.context is not None:
            rt = getattr(self.context, "runtime", None)
            media = getattr(rt, "media", None) if rt is not None else None
            if media is not None and hasattr(media, "clear"):
                media.clear()
        self.context = None

    def check_resume_eligibility(
        self,
        *,
        parent_run: dict[str, Any],
        current_allowed_tools: frozenset[str],
        current_skills: set[str] | None,
        chat_id: str | None = None,
        current_trusted_refs: set[str] | frozenset[str] | None = None,
    ) -> tuple[bool, str, bool]:
        """Validate execution identity, status, and permission/resource shrinkage before resuming.

        Returns ``(eligible, error_reason, permissions_shrank)``.
        """
        if self.status != "suspended" or self.context is None:
            return False, "目标 Worker 当前不可恢复或已释放", False
        if str(parent_run.get("runId") or "") != self.parent_run_id:
            return False, "跨 Run 禁止恢复旧 Worker 实例", False
        if str(parent_run.get("profileId") or "") != self.profile_id:
            return False, "Profile 身份不匹配，禁止恢复 Worker", False
        effective_chat_id = str(chat_id if chat_id is not None else (parent_run.get("chatId") or ""))
        if effective_chat_id != self.chat_id:
            return False, "Chat 身份不匹配，禁止恢复 Worker", False
        cur_ws_id = str(parent_run.get("workspaceId") or "")
        if self.workspace_id or cur_ws_id:
            if cur_ws_id != self.workspace_id:
                return False, "Workspace 身份不匹配，禁止恢复 Worker", False
        else:
            cur_ws_path = normalize_workspace_path(parent_run.get("workspacePath"))
            if cur_ws_path != self.workspace_path:
                return False, "Workspace 路径不匹配，禁止恢复 Worker", False
        tools_shrank = not (self.allowed_tool_names <= current_allowed_tools)
        skills_shrank = (
            self.authorized_skills is not None
            and current_skills is not None
            and not (self.authorized_skills <= current_skills)
        )
        refs_revoked = False
        if self.spec.context_refs and current_trusted_refs is not None:
            refs_revoked = not (set(self.spec.context_refs) <= set(current_trusted_refs))
        return True, "", (tools_shrank or skills_shrank or refs_revoked)

    def detect_effective_changes(
        self,
        *,
        new_objective: str,
        new_context_refs: tuple[str, ...],
        current_versions: dict[str, str | None],
        new_result_schema: dict[str, Any] | None = None,
        new_role: str | None = None,
        new_system_hint: str | None = None,
        new_reasoning_effort: str | None = None,
        new_model_id: str | None = None,
        new_confirmed_constraints: tuple[str, ...] | None = None,
        new_skill_refs: tuple[str, ...] | None = None,
        current_skill_versions: dict[str, str | None] | None = None,
        new_image_refs: tuple[str, ...] | None = None,
        current_image_versions: dict[str, str | None] | None = None,
        force_continue: bool = False,
    ) -> tuple[bool, str, bool]:
        """Determine whether resuming requires re-execution or can reuse last_receipt.

        Returns ``(changed, reason, must_recreate)``.
        """
        if force_continue:
            return True, "用户或父任务要求继续分析", False
        if canonical_schema_digest(new_result_schema) != canonical_schema_digest(self.spec.result_schema):
            return True, "resultSchema 已变化，需按新契约重新执行", True
        if new_role is not None and new_role.strip() != self.spec.role.strip():
            return True, "角色配置已变化，需按新条件重新执行", True
        if new_system_hint is not None and new_system_hint.strip() != self.spec.system_hint.strip():
            return True, "系统提示约束已变化，需按新条件重新执行", True
        if new_reasoning_effort is not None and new_reasoning_effort != self.spec.reasoning_effort:
            return True, "推理强度配置已变化，需按新条件重新执行", True
        if new_model_id is not None and new_model_id.strip() != self.spec.model_id.strip():
            return True, "模型配置已变化，需按新条件重新执行", True
        if new_confirmed_constraints is not None and tuple(new_confirmed_constraints) != self.spec.confirmed_constraints:
            return True, "已确认执行约束已变化，需按新条件重新执行", True
        if new_skill_refs is not None and tuple(new_skill_refs) != (self.spec.skill_refs or ()):
            return True, "技能引用已变化，需重新加载并执行", True
        if current_skill_versions is not None and (self.skill_versions or current_skill_versions):
            all_sids = sorted(set(self.skill_versions.keys()) | set(current_skill_versions.keys()))
            for sid in all_sids:
                prev_sv = self.skill_versions.get(sid)
                curr_sv = current_skill_versions.get(sid)
                if prev_sv is None or curr_sv is None or prev_sv != curr_sv:
                    return True, f"技能 {sid} 内容版本已变化，需重新加载并执行", True
        if new_image_refs is not None and tuple(new_image_refs) != self.spec.image_refs:
            return True, "图片引用已变化，需重新核查", True
        if current_image_versions is not None and (self.image_versions or current_image_versions):
            all_imgs = sorted(set(self.image_versions.keys()) | set(current_image_versions.keys()))
            for img in all_imgs:
                prev_iv = self.image_versions.get(img)
                curr_iv = current_image_versions.get(img)
                if prev_iv is None or curr_iv is None or prev_iv != curr_iv:
                    return True, f"图片 {img} 版本已变化，需重新核查", True
        if new_objective.strip() and new_objective.strip() != self.spec.objective.strip():
            return True, f"子目标已更新：{new_objective.strip()[:160]}", False
        added_refs = [r for r in new_context_refs if r not in self.spec.context_refs]
        if added_refs:
            return True, f"新增授权参考资料：{', '.join(added_refs[:6])}", False
        # Dynamic resources without reliable versions cannot be assumed unchanged.
        all_refs = tuple(dict.fromkeys([*self.spec.context_refs, *new_context_refs]))
        if all_refs:
            for ref in all_refs:
                prev_v = self.resource_versions.get(ref)
                curr_v = current_versions.get(ref)
                if prev_v is None or curr_v is None:
                    return True, f"资源 {ref} 缺少可靠版本号，需重新核查", False
                if prev_v != curr_v:
                    return True, f"资源 {ref} 版本已变化（{prev_v} -> {curr_v}）", False
        if self.last_receipt is None or self.last_receipt.status not in ("completed", "partial"):
            return True, "尚无有效历史回执", False
        return False, "", False


def get_worker_pool(parent_rt: Any) -> dict[str, ScopedWorker]:
    """Return the in-memory Run-scoped worker pool stored on parent runtime (never persisted to DB)."""
    pool = getattr(parent_rt, "_scoped_workers", None)
    if isinstance(pool, dict):
        return pool
    pool = {}
    try:
        parent_rt._scoped_workers = pool
    except Exception:
        pass
    return pool


def register_suspended_worker(parent_rt: Any, worker: ScopedWorker) -> None:
    """Store a suspended Run-scoped worker and evict the LRU worker if exceeding MAX_SUSPENDED_WORKERS."""
    pool = get_worker_pool(parent_rt)
    pool[worker.worker_id] = worker
    suspended = [w for w in pool.values() if w.status == "suspended"]
    if len(suspended) > MAX_SUSPENDED_WORKERS:
        suspended.sort(key=lambda w: w.last_used_at)
        for victim in suspended[: len(suspended) - MAX_SUSPENDED_WORKERS]:
            if victim.worker_id == worker.worker_id:
                continue
            receipt = victim.last_receipt
            victim.release()
            pool.pop(victim.worker_id, None)
            if receipt is not None:
                evicted = getattr(parent_rt, "_evicted_worker_receipts", None)
                if not isinstance(evicted, dict):
                    evicted = {}
                    try:
                        parent_rt._evicted_worker_receipts = evicted
                    except Exception:
                        pass
                evicted[victim.worker_id] = receipt


def release_all_workers(parent_rt: Any) -> None:
    """Release every Run-scoped worker held on parent_rt when the parent run finishes."""
    pool = getattr(parent_rt, "_scoped_workers", None)
    if isinstance(pool, dict):
        for worker in list(pool.values()):
            try:
                worker.release()
            except Exception:
                pass
        pool.clear()
