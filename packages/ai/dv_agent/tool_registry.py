"""Tool registry and discovery/retrieval infrastructure."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .browser_state import wrap_untrusted_content
from .errors import AppError
from .local_compute import execute_isolated
from .skills import parse_skill_document
from .tool_policy import builtin_classification, classification_from_capabilities, is_deferred_tool


@dataclass(frozen=True)
class ExecutionPolicy:
    location: str = "inline"
    timeout: float | None = None
    operation: str | None = None
    track_uncertain_effects: bool = True


@dataclass
class ToolDescriptor:
    """Static metadata and domain hooks for a registered tool."""

    name: str
    category: str
    source: str
    protocol: str | None
    original_name: str
    deferred: bool
    execution: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    capabilities: dict[str, Any] = field(default_factory=dict)
    effect_type: str | None = None
    builtin_trusted: bool = False
    untrusted_output: bool = False
    allow_offload: bool = True
    allow_in_final_reply_with_deliverables: bool = False
    evidence_eligible: bool = False
    streak_scoped: bool = False
    visibility_check: Callable[[dict], bool] | None = None
    pre_dispatch: Callable[..., None] | None = None
    normalize_result: Callable[..., "NormalizedToolOutcome"] | None = None
    domain_update: Callable[..., dict[str, Any]] | None = None


@dataclass
class NormalizedToolOutcome:
    """Execution-layer outcome for a single tool invocation."""

    status: str  # succeeded | failed | cancelled | unknown
    effect_certainty: str = "certain"  # certain | not_applied | unknown
    diagnostic_status: str | None = None  # e.g. "timeout"
    reported_error: bool = False
    error_message: str = ""
    result: Any = None


def default_normalize_outcome(
    tool_name: str,
    result: Any,
    *,
    protocol: str | None = None,
) -> NormalizedToolOutcome:
    """Default outcome normalizer for tools without a specialized domain normalizer."""
    if protocol == "mcp" and isinstance(result, dict) and result.get("isError") is True:
        return NormalizedToolOutcome(
            status="failed",
            effect_certainty="not_applied",
            reported_error=True,
            result=result,
        )
    return NormalizedToolOutcome(
        status="succeeded",
        effect_certainty="certain",
        reported_error=False,
        result=result,
    )


def default_workspace_normalize_result(_tool_name: str, result: Any) -> NormalizedToolOutcome:
    """Default outcome normalizer for `workspace_exec` when registered without `register_workspace_tools`."""
    if isinstance(result, dict) and (result.get("ok") is False or result.get("timedOut") is True):
        if result.get("timedOut") is True:
            result_state = "none" if result.get("effectState") == "none" else "unknown"
            norm_result = {**result, "errorCode": "TOOL_TIMEOUT", "effectState": result_state}
            return NormalizedToolOutcome(
                status="unknown" if result_state == "unknown" else "failed",
                effect_certainty="not_applied" if result_state == "none" else "unknown",
                diagnostic_status="timeout",
                reported_error=True,
                error_message="workspace_exec 执行超时",
                result=norm_result,
            )
        err_code = result.get("errorCode")
        err_msg = (
            "workspace_exec 产物导出失败（请检查脚本是否正确写入声明的 outputs 路径）"
            if err_code == "WORKSPACE_EXPORT_FAILED"
            else f"workspace_exec 执行失败（退出码 {result.get('exitCode')}）"
        )
        return NormalizedToolOutcome(
            status="failed",
            effect_certainty="not_applied",
            reported_error=True,
            error_message=err_msg,
            result=result,
        )
    return NormalizedToolOutcome(status="succeeded", effect_certainty="certain", reported_error=False, result=result)


def default_browser_domain_update(
    *,
    browser_state: Any,
    run: dict,
    trace: dict,
    tool_name: str,
    args: Any,
    result: Any,
    status: str,
    media: Any,
    round_idx: int | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Default domain update adapter delegating browser outcomes to RunBrowserState."""
    return browser_state.on_tool_outcome(
        run,
        trace,
        tool_name,
        args,
        result,
        status=status,
        media=media,
        round_idx=round_idx,
        capabilities=capabilities,
    )


def tool_limit(settings, name, legacy_name=None):
    """Resolve per-tool call limit from settings, defaulting to 50."""
    limits = settings.get("toolLimits")
    if not isinstance(limits, dict):
        return 50
    limit = limits.get(name, limits.get(legacy_name))
    return limit if type(limit) is int and 1 <= limit <= 500 else 50


class ToolRegistry:
    """Per-run registry of tool definitions, handlers, classifications, and deferrals."""

    def __init__(self):
        self.entries = {}
        self.protocols = {}
        self.classifications = {}
        self.deferred = {}
        self.sources = {}
        self.descriptors: dict[str, ToolDescriptor] = {}

    def register(
        self,
        definition,
        handler,
        limit_key=None,
        legacy_name=None,
        protocol=None,
        classification=None,
        deferred=None,
        source=None,
        *,
        capabilities=None,
        effect_type=None,
        builtin_trusted=False,
        untrusted_output=None,
        allow_offload=None,
        allow_in_final_reply_with_deliverables=None,
        evidence_eligible=None,
        streak_scoped=None,
        visibility_check=None,
        pre_dispatch=None,
        normalize_result=None,
        domain_update=None,
        execution=None,
        commit=None,
    ):
        name = definition["function"]["name"]
        if name in self.entries:
            raise AppError("工具名称重复")
        raw_caps = capabilities if isinstance(capabilities, dict) else (
            definition.get("capabilities") if isinstance(definition.get("capabilities"), dict) else None
        )
        resolved_caps = dict(raw_caps) if isinstance(raw_caps, dict) else {}
        resolved_source = source or definition.get("mcpSource") or ("mcp" if protocol == "mcp" else "builtin")
        caps_cls = classification_from_capabilities(resolved_caps) if resolved_caps else None
        resolved_cls = classification or caps_cls or (
            builtin_classification(name)
            if resolved_source == "official_playwright_mcp"
            else ("unknown" if protocol == "mcp" else builtin_classification(name))
        )
        if deferred is not None:
            resolved_deferred = bool(deferred)
        elif "deferred" in resolved_caps:
            resolved_deferred = bool(resolved_caps["deferred"])
        else:
            resolved_deferred = is_deferred_tool(name, protocol, resolved_source)
        resolved_limit_key = limit_key or name
        resolved_orig = legacy_name

        clean_definition = (
            {"type": definition.get("type", "function"), "function": definition["function"]}
            if any(k in definition for k in ("capabilities", "mcpSource", "annotations"))
            else definition
        )
        if execution and execution.location == "isolated":
            if not execution.operation or not execution.timeout or execution.timeout <= 0:
                raise ValueError("isolated tools require a registered operation and a positive deadline")
            prepare = handler

            async def handler(args):
                return await execute_isolated(execution, prepare, commit, args)

        self.entries[name] = (clean_definition, handler, resolved_limit_key, resolved_orig)
        self.protocols[name] = protocol
        self.classifications[name] = resolved_cls
        self.deferred[name] = resolved_deferred
        self.sources[name] = resolved_source

        if domain_update is None and name.startswith("browser_"):
            domain_update = default_browser_domain_update
        if normalize_result is None and name == "workspace_exec":
            normalize_result = default_workspace_normalize_result
        if execution is None and normalize_result is default_workspace_normalize_result:
            execution = ExecutionPolicy("host", track_uncertain_effects=False)

        if untrusted_output is not None:
            resolved_untrusted = bool(untrusted_output)
        elif "resultTrust" in resolved_caps:
            resolved_untrusted = resolved_caps["resultTrust"] in ("untrusted_page", "untrusted_script")
        else:
            resolved_untrusted = name in {
                "browser_snapshot",
                "browser_find",
                "browser_evaluate",
                "browser_console_messages",
                "browser_network_requests",
                "browser_network_request",
                "web_search",
                "web_fetch",
            }

        if evidence_eligible is not None:
            resolved_evidence = bool(evidence_eligible)
        elif "evidenceEligible" in resolved_caps:
            resolved_evidence = bool(resolved_caps["evidenceEligible"])
        else:
            resolved_evidence = (
                (resolved_cls == "readonly")
                and name not in {"task_state_read", "tool_result_read", "skill_read", "parallel_tasks", "uncertain_action_resolve"}
            )

        self.descriptors[name] = ToolDescriptor(
            name=name,
            category=resolved_cls,
            source=resolved_source,
            protocol=protocol,
            execution=execution or ExecutionPolicy("host" if protocol else "inline"),
            original_name=resolved_orig or name,
            deferred=resolved_deferred,
            capabilities=resolved_caps,
            effect_type=effect_type if effect_type in {"read", "mutation", "artifact", "navigation"} else None,
            builtin_trusted=bool(builtin_trusted),
            untrusted_output=resolved_untrusted,
            allow_offload=(
                name not in {"skill_read", "tool_result_read", "resource_read", "task_state_read", "task_state_update"}
                if allow_offload is None
                else bool(allow_offload)
            ),
            allow_in_final_reply_with_deliverables=(
                name in {"artifact_write", "artifact_edit", "artifact_submit", "artifact_read", "artifact_list", "doc_read", "tool_result_read", "resource_read", "resource_list", "todo_update"}
                if allow_in_final_reply_with_deliverables is None
                else bool(allow_in_final_reply_with_deliverables)
            ),
            evidence_eligible=resolved_evidence,
            streak_scoped=(name.startswith("browser_") if streak_scoped is None else bool(streak_scoped)),
            visibility_check=visibility_check,
            pre_dispatch=pre_dispatch,
            normalize_result=normalize_result,
            domain_update=domain_update,
        )

    def descriptor(self, name: str) -> ToolDescriptor | None:
        return self.descriptors.get(name)

    def is_deferred(self, name):
        return bool(self.deferred.get(name))

    def source(self, name):
        return self.sources.get(name, "builtin")

    @property
    def definitions(self):
        return [entry[0] for entry in self.entries.values()]

    def limit(self, settings, name):
        entry = self.entries.get(name)
        return tool_limit(settings, entry[2], entry[3]) if entry else tool_limit(settings, name)

    async def call(self, name, args):
        if name not in self.entries:
            raise AppError("未知工具")
        if not isinstance(args, dict):
            raise AppError("工具参数必须为对象")
        return await self.entries[name][1](args)


def _browser_op_scope_for_tool(registry: ToolRegistry, tool_name: str) -> str | None:
    desc = registry.descriptor(tool_name)
    caps = (desc.capabilities if desc and isinstance(desc.capabilities, dict) else {}) or {}
    if caps.get("requiresRunBrowserAuth") is True:
        access = caps.get("access")
        if access == "navigation":
            return "navigate"
        if access == "tab":
            return "tabs"
        return "interact"
    if caps.get("requiresRunBrowserAuth") is False:
        return None
    if tool_name in {"browser_navigate", "browser_navigate_back"}:
        return "navigate"
    if tool_name == "browser_tabs":
        return "tabs"
    if tool_name.startswith("browser_") and desc and desc.category in {"side_effect", "navigation"}:
        return "interact"
    return None


def register_tool_search(registry: ToolRegistry, session, run: dict, host) -> None:
    """Register `tool_search` on the registry to discover and activate deferred tools."""

    async def search_tools(args):
        raw_names = args.get("names")
        names_req = (
            [str(item).strip() for item in raw_names if isinstance(item, str) and item.strip()][:10]
            if isinstance(raw_names, list)
            else []
        )
        query = str(args.get("query") or "").strip().lower()
        active_filter = (
            getattr(session.context, "active_tool_filter", None)
            if session and session.context
            else None
        )
        candidates = []
        for definition in registry.definitions:
            tool_name = definition["function"]["name"]
            if tool_name == "tool_search" or not registry.is_deferred(tool_name):
                continue
            entry = registry.entries.get(tool_name)
            orig_name = entry[3] if entry and entry[3] else tool_name
            if active_filter is not None and not bool(active_filter(tool_name, orig_name)):
                continue
            candidates.append(definition)

        matched = []
        if names_req:
            wanted_exact = set(names_req)
            wanted_lower = {item.lower() for item in names_req}
            for definition in candidates:
                tool_name = definition["function"]["name"]
                if tool_name in wanted_exact or tool_name.lower() in wanted_lower:
                    matched.append(definition)
        elif query:
            tokens = [tok for tok in query.split() if tok]
            scored: list[tuple[tuple[int, int, int, int], int, dict]] = []
            for idx, definition in enumerate(candidates):
                tool_name = definition["function"]["name"]
                tool_name_lower = tool_name.lower()
                haystack = " ".join([
                    tool_name,
                    registry.source(tool_name),
                    str(definition["function"].get("description") or ""),
                ]).lower()
                exact_name_hit = int(any(tok == tool_name_lower for tok in tokens))
                name_substr_hit = int(any(tok in tool_name_lower for tok in tokens))
                matched_count = sum(1 for tok in tokens if tok in haystack)
                if matched_count > 0:
                    all_hit = int(matched_count == len(tokens))
                    scored.append(((exact_name_hit, all_hit, matched_count, name_substr_hit), -idx, definition))
            high_conf = [item for item in scored if item[0][0] or item[0][1]]
            if high_conf:
                pool = high_conf
            elif len(tokens) >= 2:
                min_hits = max(2, (len(tokens) + 1) // 2)
                pool = [item for item in scored if item[0][2] >= min_hits]
            else:
                pool = scored
            pool.sort(key=lambda item: (item[0], item[1]), reverse=True)
            matched = [item[2] for item in pool[:8]]
        else:
            matched = candidates[:8]

        # Least-privilege group co-activation for small MCP servers (<= 8 deferred tools without browser op scope):
        # - builtinTrusted servers (e.g. builtin Figma) co-activate all siblings to prevent mid-run prefix cache wipes.
        # - Third-party MCP servers ONLY co-activate explicitly readonly siblings; never implicitly expose side_effect/unknown tools.
        matched_set = {item["function"]["name"] for item in matched}
        matched_mcp_sources = []
        for item in matched:
            tname = item["function"]["name"]
            if registry.protocols.get(tname) == "mcp":
                src = registry.source(tname)
                if src not in matched_mcp_sources:
                    matched_mcp_sources.append(src)
        for src in matched_mcp_sources:
            same_source = [
                defn for defn in candidates
                if registry.protocols.get(defn["function"]["name"]) == "mcp"
                and registry.source(defn["function"]["name"]) == src
                and _browser_op_scope_for_tool(registry, defn["function"]["name"]) is None
            ]
            if not (1 < len(same_source) <= 8):
                continue
            is_trusted_server = any(
                bool(getattr(registry.descriptor(defn["function"]["name"]), "builtin_trusted", False))
                for defn in same_source
            )
            for defn in same_source:
                tname = defn["function"]["name"]
                if tname in matched_set:
                    continue
                if is_trusted_server or registry.classifications.get(tname) == "readonly":
                    matched.append(defn)
                    matched_set.add(tname)

        unavailable = {}
        if any(item["function"]["name"] == "workspace_exec" for item in matched):
            status = await host("workspace.status", {"runId": run["runId"]})
            if not status.get("available"):
                unavailable["workspace_exec"] = status.get("message", "分析沙箱不可用")
                matched = [item for item in matched if item["function"]["name"] != "workspace_exec"]
        if host is not None and not run.get("parentRunId"):
            scope_groups: dict[str, list[str]] = {}
            for item in matched:
                tname = item["function"]["name"]
                op_scope = _browser_op_scope_for_tool(registry, tname)
                if op_scope:
                    scope_groups.setdefault(op_scope, []).append(tname)
            denied_tools: set[str] = set()
            for op_scope, group_names in scope_groups.items():
                try:
                    await host(
                        "browser.authorizeOperation",
                        {
                            "runId": run["runId"],
                            "scope": op_scope,
                            "detail": f"启用浏览器操作工具：{', '.join(group_names)}",
                        },
                        timeout=0,
                    )
                except AppError as err:
                    msg = str(err) or "用户拒绝本轮浏览器操作授权"
                    for tname in group_names:
                        unavailable[tname] = msg
                        denied_tools.add(tname)
            if denied_tools:
                matched = [item for item in matched if item["function"]["name"] not in denied_tools]
        matched_names = [definition["function"]["name"] for definition in matched]
        activate_tools(run, registry, matched_names)
        return {
            "activated": matched_names,
            "summaries": [
                {
                    "name": d["function"]["name"],
                    "description": str(d["function"].get("description") or "")[:160],
                }
                for d in matched
            ],
            "totalMatched": len(matched),
            **({"unavailable": unavailable} if unavailable else {}),
        }

    registry.register(
        {
            "type": "function",
            "function": {
                "name": "tool_search",
                "description": "按工具名或关键词检索并激活延迟加载的扩展工具，激活后下一轮即可直接调用",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 10,
                            "description": "精确激活的工具名称列表",
                        },
                        "query": {
                            "type": "string",
                            "description": "按工具名称、来源或能力关键词检索",
                        },
                    },
                    "additionalProperties": False,
                },
            },
        },
        search_tools,
    )


def register_tool_result_read(registry: ToolRegistry, run: dict, host) -> None:
    """Register `tool_result_read` for paged retrieval of offloaded large tool outputs."""

    async def read_tool_result(args):
        if not isinstance(args, dict) or not isinstance(args.get("ref"), str) or not args["ref"].strip():
            raise AppError("请提供有效的结果句柄 ref")
        payload = {"runId": run["runId"], "ref": args["ref"].strip()}
        for k in ("offset", "limit", "query"):
            if k in args and args[k] is not None:
                payload[k] = args[k]
        res = await host("toolResult.read", payload, timeout=0)
        if (
            isinstance(res, dict)
            and res.get("tool") in (
                "browser_snapshot",
                "browser_find",
                "browser_evaluate",
                "browser_console_messages",
                "browser_network_requests",
                "browser_network_request",
                "web_search",
                "web_fetch",
            )
            and isinstance(res.get("content"), str)
        ):
            res = {**res, "content": wrap_untrusted_content(res["content"])}
        return res

    tool_result_schema = {
        "type": "object",
        "properties": {
            "ref": {"type": "string", "description": "外存工具返回的 resultRef 句柄"},
            "offset": {"type": "integer", "description": "起始字符偏移量（默认 0）"},
            "limit": {"type": "integer", "description": "最大读取字符数（200–16000，默认 6000）"},
            "query": {"type": "string", "description": "可选关键词检索，传入后返回匹配上下文片段"},
        },
        "required": ["ref"],
        "additionalProperties": False,
    }
    registry.register(
        {
            "type": "function",
            "function": {
                "name": "tool_result_read",
                "description": "按句柄分段读取或按关键词检索已外存的大型工具返回结果",
                "parameters": tool_result_schema,
            },
        },
        read_tool_result,
    )


_DOC_DELIVERABLE_EXTS = (".docx", ".xlsx", ".pptx", ".pdf")


def activate_tools(run: dict, registry: ToolRegistry, names) -> list[str]:
    active = dict.fromkeys(
        name for name in (run.get("activatedTools") or [])
        if isinstance(name, str) and registry.is_deferred(name)
    )
    for name in names:
        if registry.is_deferred(name):
            active.setdefault(name, None)
    run["activatedTools"] = list(active)
    return run["activatedTools"]


def activate_skill_tools(run: dict, registry: ToolRegistry, text, allowed=None):
    if not isinstance(text, str) or not text.strip():
        return
    try:
        meta, _ = parse_skill_document(text)
    except AppError:
        return
    names = meta.get("tools")
    wanted = {name.strip().casefold() for name in names if isinstance(name, str)} if isinstance(names, list) else set()
    workflow = meta.get("workflow")
    if isinstance(workflow, dict):
        for step in (workflow, workflow.get("select"), workflow.get("detail")):
            if isinstance(step, dict) and isinstance(step.get("tool"), str):
                wanted.add(step["tool"].strip().casefold())
    server = workflow.get("server") if isinstance(workflow, dict) else None
    matches = []
    for name, entry in registry.entries.items():
        original = entry[3] or name
        if name == "workspace_exec" or not registry.is_deferred(name):
            continue
        if registry.protocols.get(name) == "mcp" and server and registry.source(name) != f"mcp:{server}":
            continue
        if (name.casefold() in wanted or original.casefold() in wanted) and (allowed is None or allowed(name, original)):
            matches.append(name)
    activate_tools(run, registry, matches)


def seed_activated_tools(run: dict, chat: dict, registry: ToolRegistry) -> list[str]:
    """Restore/seed deferred tools activated in history or implied by deliverables."""
    names = [
        trace["name"] for trace in (chat.get("traces") or [])
        if trace.get("invocationStatus") == "succeeded" and not trace.get("reportedError")
        and isinstance(trace.get("name"), str)
        and trace["name"] not in {"workspace_exec", "browser_tabs", "artifact_list"}
        and _browser_op_scope_for_tool(registry, trace["name"]) is None
    ]
    for item in (run.get("deliverables") or []):
        if not isinstance(item, dict):
            continue
        target = str(item.get("filename") or item.get("path") or item.get("name") or "").strip().lower()
        fmt = str(item.get("extension") or item.get("format") or "").strip().lower().lstrip(".")
        if any(target.endswith(ext) for ext in _DOC_DELIVERABLE_EXTS) or fmt in {"docx", "xlsx", "pptx", "pdf"}:
            names.append("workspace_exec")
    if run.get("confirmedDocumentTargets"):
        names.append("workspace_exec")
    return activate_tools(run, registry, names)
