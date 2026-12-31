"""Tool registry and discovery/retrieval infrastructure."""

from __future__ import annotations

import ast
import json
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
    locator_fields: tuple[str, ...] = ()
    untrusted_output: bool = False
    allow_offload: bool = True
    content_kind: str = "observation"  # reference | observation
    allow_in_final_reply_with_deliverables: bool = False
    evidence_eligible: bool = False
    streak_scoped: bool = False
    visibility_check: Callable[[dict], bool] | None = None
    pre_dispatch: Callable[..., None] | None = None
    resolve_write_targets: Callable[[dict], set[str] | None] | None = None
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
    tracks_uncertain: bool = False,
) -> NormalizedToolOutcome:
    """Default outcome normalizer for tools without a specialized domain normalizer."""
    if protocol == "mcp" and isinstance(result, dict) and result.get("isError") is True:
        explicit_certainty = str(result.get("effectCertainty") or "").strip().lower()
        if explicit_certainty in ("certain", "not_applied", "unknown"):
            certainty = explicit_certainty
        elif (
            not tracks_uncertain
            or result.get("rolledBack") is True
            or result.get("executionStarted") is False
            or result.get("trustedReadOnly") is True
        ):
            certainty = "not_applied"
        else:
            certainty = "unknown"
        return NormalizedToolOutcome(
            status="failed",
            effect_certainty=certainty,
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
        locator_fields=None,
        untrusted_output=None,
        allow_offload=None,
        content_kind=None,
        allow_in_final_reply_with_deliverables=None,
        evidence_eligible=None,
        streak_scoped=None,
        visibility_check=None,
        pre_dispatch=None,
        resolve_write_targets=None,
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
                and name not in {"task_state_read", "tool_result_read", "skill_read", "parallel_tasks", "explore", "uncertain_action_resolve"}
            )

        raw_content_kind = content_kind if isinstance(content_kind, str) and content_kind.strip() else resolved_caps.get("contentKind")
        if isinstance(raw_content_kind, str) and raw_content_kind.strip().lower() in {"reference", "observation"}:
            resolved_content_kind = raw_content_kind.strip().lower()
        elif name in {"skill_read", "doc_read", "artifact_read", "resource_read"}:
            resolved_content_kind = "reference"
        else:
            resolved_content_kind = "observation"

        raw_params = definition.get("function", {}).get("parameters") if isinstance(definition, dict) else None
        schema_props = raw_params.get("properties") if isinstance(raw_params, dict) and isinstance(raw_params.get("properties"), dict) else None
        resolved_locator_fields: tuple[str, ...] = ()
        if (builtin_trusted or protocol is None) and isinstance(locator_fields, (list, tuple)):
            deduped: list[str] = []
            for field_name in locator_fields:
                if not isinstance(field_name, str):
                    continue
                cleaned = field_name.strip()
                if not cleaned or cleaned in deduped:
                    continue
                if schema_props is not None and cleaned not in schema_props:
                    continue
                deduped.append(cleaned)
            resolved_locator_fields = tuple(deduped)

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
            locator_fields=resolved_locator_fields,
            untrusted_output=resolved_untrusted,
            allow_offload=(
                (resolved_content_kind != "reference" and name not in {"tool_result_read", "resource_read", "task_state_read", "task_state_update"})
                if allow_offload is None
                else bool(allow_offload)
            ),
            content_kind=resolved_content_kind,
            allow_in_final_reply_with_deliverables=(
                name in {"artifact_write", "artifact_edit", "artifact_submit", "artifact_read", "artifact_list", "doc_read", "tool_result_read", "resource_read", "resource_list", "todo_update"}
                if allow_in_final_reply_with_deliverables is None
                else bool(allow_in_final_reply_with_deliverables)
            ),
            evidence_eligible=resolved_evidence,
            streak_scoped=(name.startswith("browser_") if streak_scoped is None else bool(streak_scoped)),
            visibility_check=visibility_check,
            pre_dispatch=pre_dispatch,
            resolve_write_targets=resolve_write_targets,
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


def register_tool_search(registry: ToolRegistry, session, run: dict, host, *, discovery=None) -> None:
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
        if discovery is not None:
            kind = args.get("kind", "tool")
            if kind not in ("tool", "skill") or not isinstance(args.get("query", ""), str):
                raise AppError("Invalid discovery query", "INVALID_ARGUMENT")
            if kind == "skill":
                from .explore import search_skills
                return search_skills(session, names_req, query)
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
        elif discovery is not None:
            words = query.split()
            if words:
                for definition in candidates:
                    fn = definition["function"]
                    text = (fn["name"] + " " + str(fn.get("description") or "")).lower()
                    if all(word in text for word in words):
                        matched.append(definition)
                        if len(matched) == 8:
                            break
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

        if discovery is not None:
            discovery.update(d["function"]["name"] for d in matched)
            run["discoveredTools"] = sorted(discovery)
            return {"found": [d["function"] for d in matched], "totalMatched": len(matched)}
        # Group activation is limited to regular sessions.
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
        discovered = run.setdefault("discoveredTools", [])
        if isinstance(discovered, list):
            for name in matched_names:
                if name not in discovered:
                    discovered.append(name)
        return {
            "found": [
                {
                    "name": d["function"]["name"],
                    "description": str(d["function"].get("description") or ""),
                    "parameters": d["function"].get("parameters") or {"type": "object", "properties": {}},
                }
                for d in matched
            ],
            "activated": matched_names,
            "summaries": [
                {
                    "name": d["function"]["name"],
                    "description": str(d["function"].get("description") or "")[:160],
                }
                for d in matched
            ],
            "totalMatched": len(matched),
            "note": "上述工具 Schema 已就绪，请通过 tool_invoke(name=..., arguments={...}) 调用，以保持上下文前缀缓存稳定。",
            **({"unavailable": unavailable} if unavailable else {}),
        }

    registry.register(
        {
            "type": "function",
            "function": {
                "name": "tool_search",
                "description": "按工具名或关键词检索扩展/外部工具并返回其完整参数 Schema，随后可通过 tool_invoke 调用",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 10,
                            "description": "精确检索的工具名称列表",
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
        deferred=False if discovery is not None else None,
    )

    if discovery is not None:
        search = registry.entries["tool_search"][0]["function"]
        search["description"] = "Find authorized skills or read methods by names or query. Use skill_read by id, or tool_invoke for matching methods."
        search["parameters"]["properties"]["kind"] = {"type": "string", "enum": ["tool", "skill"], "default": "tool"}

    async def invoke_deferred_tool(_args):
        raise AppError("tool_invoke 必须由执行内核解包分发", "INTERNAL_ERROR")

    registry.register(
        {
            "type": "function",
            "function": {
                "name": "tool_invoke",
                "description": "调用已通过 tool_search 获取 Schema 的扩展工具或外部 MCP 工具",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "目标扩展工具名称",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "传给目标工具的参数对象",
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
        },
        invoke_deferred_tool,
        classification="readonly",
        deferred=False if discovery is not None else None,
    )


_SAFE_DATA_EXPR_BUILTINS = {
    "len": len,
    "min": min,
    "max": max,
    "sum": sum,
    "any": any,
    "all": all,
    "sorted": sorted,
    "reversed": reversed,
    "enumerate": enumerate,
    "zip": zip,
    "dict": dict,
    "list": list,
    "set": set,
    "tuple": tuple,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "isinstance": isinstance,
    "round": round,
    "abs": abs,
}

_SAFE_DATA_EXPR_METHODS = frozenset({
    "get", "keys", "values", "items",
    "lower", "upper", "strip", "lstrip", "rstrip",
    "split", "join", "startswith", "endswith", "replace",
    "count", "index", "find",
})

_SAFE_DATA_EXPR_AST_NODES = (
    ast.Expression, ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.Name, ast.Load, ast.Store, ast.Attribute, ast.Subscript, ast.Slice,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.UnaryOp, ast.UAdd, ast.USub, ast.Not, ast.Invert,
    ast.BoolOp, ast.And, ast.Or,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.IfExp, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension,
    ast.Call, ast.Lambda, ast.arguments, ast.arg, ast.keyword,
    ast.JoinedStr, ast.FormattedValue,
)


def _safe_range(*args: int) -> range:
    r = range(*args)
    if len(r) > 100_000:
        raise ValueError("range 长度超过安全上限 100000")
    return r


def _validate_data_expr_ast(tree: ast.AST) -> None:
    node_count = 0
    for node in ast.walk(tree):
        node_count += 1
        if node_count > 250:
            raise AppError("表达式复杂度超过安全上限", "INVALID_ARGUMENT")
        if not isinstance(node, _SAFE_DATA_EXPR_AST_NODES):
            raise AppError(f"表达式包含不支持的语法节点: {type(node).__name__}", "INVALID_ARGUMENT")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr not in _SAFE_DATA_EXPR_METHODS:
                raise AppError(f"表达式禁止访问属性或方法: {node.attr}", "INVALID_ARGUMENT")
        elif isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise AppError(f"表达式禁止访问私有标识符: {node.id}", "INVALID_ARGUMENT")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id not in _SAFE_DATA_EXPR_BUILTINS and node.func.id != "range":
                    raise AppError(f"表达式禁止调用函数: {node.func.id}", "INVALID_ARGUMENT")
            elif not isinstance(node.func, ast.Attribute):
                raise AppError("表达式仅允许调用内置函数或安全方法", "INVALID_ARGUMENT")
        elif isinstance(node, ast.Lambda):
            if node.args.vararg or node.args.kwarg or node.args.posonlyargs or node.args.kwonlyargs:
                raise AppError("Lambda 仅支持普通位置参数", "INVALID_ARGUMENT")


def safe_eval_data_expr(expr: str, data: Any) -> Any:
    """Safely evaluate a read-only Python data query/filter/projection expression against `data`."""
    if not isinstance(expr, str) or not expr.strip():
        raise AppError("expr 必须为非空字符串", "INVALID_ARGUMENT")
    cleaned = expr.strip()
    if len(cleaned) > 1000:
        raise AppError("expr 长度不能超过 1000 字符", "INVALID_ARGUMENT")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError as exc:
        raise AppError(f"expr 语法错误: {exc.msg}", "INVALID_ARGUMENT") from exc
    _validate_data_expr_ast(tree)
    env = {
        **_SAFE_DATA_EXPR_BUILTINS,
        "range": _safe_range,
        "data": data,
        "True": True,
        "False": False,
        "None": None,
    }
    try:
        return eval(compile(tree, "<tool_result_expr>", "eval"), {"__builtins__": {}}, env)
    except AppError:
        raise
    except KeyError as exc:
        if isinstance(data, dict):
            keys_preview = list(data.keys())[:20]
            raise AppError(f"expr 执行失败: 键 {exc} 不存在（可用顶层 keys: {keys_preview}）", "INVALID_ARGUMENT") from exc
        raise AppError(f"expr 执行失败: {exc}", "INVALID_ARGUMENT") from exc
    except Exception as exc:
        raise AppError(f"expr 执行失败: {exc}", "INVALID_ARGUMENT") from exc


def register_tool_result_read(registry: ToolRegistry, run: dict, host) -> None:
    """Register `tool_result_read` for structured expression query, search, or paged retrieval of offloaded outputs."""

    original_run = run
    _UNTRUSTED_TOOLS = (
        "browser_snapshot",
        "browser_find",
        "browser_evaluate",
        "browser_console_messages",
        "browser_network_requests",
        "browser_network_request",
        "web_search",
        "web_fetch",
    )

    def _resolve_read_run_id(ref_val: str) -> str:
        from .scoped_worker import check_worker_resource_access

        is_worker = bool(original_run.get("parentRunId"))
        auth_refs = original_run.get("_authorizedRefs")
        own_refs = original_run.get("_ownResultRefs")
        own_set = set(own_refs) if isinstance(own_refs, (set, frozenset, list, tuple)) else set()
        if is_worker or auth_refs is not None:
            auth_set = set(auth_refs) if isinstance(auth_refs, (set, frozenset, list, tuple)) else set()
            check_worker_resource_access(ref_val, authorized_refs=auth_set, own_refs=own_set)
            return str(original_run.get("parentRunId") or original_run["runId"])
        return str(original_run["runId"])

    async def _fetch_full_offloaded(ref_val: str) -> tuple[str, str]:
        target_run_id = _resolve_read_run_id(ref_val)
        chunks: list[str] = []
        offset = 0
        tool_name = ""
        for _ in range(140):
            res = await host(
                "toolResult.read",
                {"runId": target_run_id, "ref": ref_val, "offset": offset, "limit": 16000},
                timeout=0,
            )
            if not isinstance(res, dict):
                break
            if not tool_name and isinstance(res.get("tool"), str):
                tool_name = res["tool"]
                if tool_name == "skill_read":
                    raise AppError(
                        "禁止通过 tool_result_read 分段读取 Skill 文件；Skill 必须通过 skill_read 完整读取。",
                        "INVALID_ARGUMENT",
                    )
            chunk = res.get("content")
            if isinstance(chunk, str) and chunk:
                chunks.append(chunk)
            if not res.get("hasMore"):
                break
            next_off = res.get("nextOffset")
            if not isinstance(next_off, int) or next_off <= offset:
                break
            offset = next_off
        return "".join(chunks), tool_name

    async def read_tool_result(args):
        if not isinstance(args, dict):
            raise AppError("请提供有效的结果句柄 ref", "INVALID_ARGUMENT")
        raw_ref = args.get("ref") if isinstance(args.get("ref"), str) and args["ref"].strip() else args.get("resultRef")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            raise AppError("请提供有效的结果句柄 ref", "INVALID_ARGUMENT")
        ref_val = raw_ref.strip()

        expr = args.get("expr")
        if isinstance(expr, str) and expr.strip():
            from .tool_executor import unwrap_tool_payload

            full_text, src_tool = await _fetch_full_offloaded(ref_val)
            try:
                parsed = json.loads(full_text)
            except (ValueError, TypeError):
                parsed = full_text
            unwrapped, _meta = unwrap_tool_payload(parsed, max_depth=3)
            if not isinstance(unwrapped, (dict, list)):
                raise AppError("该外存结果不是有效 JSON，无法使用 expr；请改用 query 或 offset/limit", "INVALID_ARGUMENT")
            evaluated = safe_eval_data_expr(expr, unwrapped)
            out: dict[str, Any] = {
                "ref": ref_val,
                "tool": src_tool,
                "expr": expr.strip(),
                "result": evaluated,
            }
            if src_tool in _UNTRUSTED_TOOLS:
                out["result"] = wrap_untrusted_content(json.dumps(evaluated, ensure_ascii=False))
            return out

        target_run_id = _resolve_read_run_id(ref_val)
        payload: dict[str, Any] = {"runId": target_run_id, "ref": ref_val}
        req_offset = 0
        if "offset" in args and args["offset"] is not None:
            payload["offset"] = args["offset"]
            if isinstance(args["offset"], int) and not isinstance(args["offset"], bool) and args["offset"] >= 0:
                req_offset = args["offset"]
        req_limit = 8000
        if "limit" in args and args["limit"] is not None:
            payload["limit"] = args["limit"]
            if isinstance(args["limit"], int) and not isinstance(args["limit"], bool) and args["limit"] > 0:
                req_limit = args["limit"]
        elif "query" not in args or not args.get("query"):
            payload["limit"] = 8000
        if "query" in args and args["query"] is not None:
            payload["query"] = args["query"]
        res = await host("toolResult.read", payload, timeout=0)
        if isinstance(res, dict) and res.get("tool") == "skill_read":
            raise AppError(
                "禁止通过 tool_result_read 分段读取 Skill 文件；Skill 必须通过 skill_read 完整读取。",
                "INVALID_ARGUMENT",
            )
        if isinstance(res, dict) and isinstance(res.get("content"), str) and not payload.get("query"):
            from .compact import _strip_untrusted_fence

            raw_content = _strip_untrusted_fence(res["content"])
            src_tool = res.get("tool")
            # Avoid double-escaping when the read slice/body is itself a valid JSON object/array.
            parsed_json: Any | None = None
            stripped = raw_content.strip()
            if stripped and stripped[0] in ("{", "[") and stripped[-1] in ("}", "]"):
                try:
                    candidate = json.loads(stripped)
                    if isinstance(candidate, (dict, list)):
                        parsed_json = candidate
                except (ValueError, TypeError):
                    parsed_json = None
            if parsed_json is not None:
                from .tool_executor import unwrap_tool_payload

                unwrapped_data, envelope_meta = unwrap_tool_payload(parsed_json, max_depth=3)
                if isinstance(unwrapped_data, (dict, list)):
                    if src_tool in _UNTRUSTED_TOOLS:
                        res = {
                            **res,
                            "content": wrap_untrusted_content(json.dumps(unwrapped_data, ensure_ascii=False, separators=(",", ":"))),
                        }
                    else:
                        new_res = {k: v for k, v in res.items() if k != "content"}
                        new_res["data"] = unwrapped_data
                        if envelope_meta:
                            new_res["meta"] = envelope_meta
                        res = new_res
                    return res

            # For non-JSON text, enforce serialized length budget so escaped newlines/quotes cannot blow past limit.
            max_serialized = max(512, min(11500, req_limit + 512))
            if len(json.dumps(raw_content, ensure_ascii=False)) > max_serialized:
                lo, hi = 1, len(raw_content)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if len(json.dumps(raw_content[:mid], ensure_ascii=False)) <= max_serialized:
                        lo = mid
                    else:
                        hi = mid - 1
                trimmed = raw_content[:lo]
                res = {
                    **res,
                    "content": trimmed,
                    "hasMore": True,
                    "nextOffset": req_offset + len(trimmed),
                    "serializedTrimmed": True,
                }
            elif raw_content != res["content"]:
                res = {**res, "content": raw_content}
        if (
            isinstance(res, dict)
            and res.get("tool") in _UNTRUSTED_TOOLS
            and isinstance(res.get("content"), str)
        ):
            from .compact import _strip_untrusted_fence

            res = {**res, "content": wrap_untrusted_content(_strip_untrusted_fence(res["content"]))}
        return res

    tool_result_schema = {
        "type": "object",
        "properties": {
            "ref": {"type": "string", "description": "外存工具返回的 resultRef 句柄"},
            "resultRef": {"type": "string", "description": "ref 的别名（与 ref 二选一）"},
            "expr": {
                "type": "string",
                "description": "可选：针对 JSON 数据的安全只读 Python 表达式（绑定变量 data，支持推导式、过滤、sorted、切片与字段投影，如 \"[{'id':n['id'],'y':n['bounds']['y']} for n in data.get('nodes',[]) if n.get('width',0)>200]\"）",
            },
            "query": {"type": "string", "description": "可选关键词检索，传入后返回匹配上下文片段"},
            "offset": {"type": "integer", "description": "兜底分页起始字符偏移量（默认 0）"},
            "limit": {"type": "integer", "description": "兜底分页最大读取字符数（200–16000，默认 8000）"},
        },
        "additionalProperties": False,
    }
    registry.register(
        {
            "type": "function",
            "function": {
                "name": "tool_result_read",
                "description": "按安全 Python 表达式（expr）对 JSON 外存结果做过滤/排序/投影，或按关键词检索（query）、兜底分页（offset/limit）读取外存结果",
                "parameters": tool_result_schema,
            },
        },
        read_tool_result,
        capabilities={"exploreEligible": True},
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
    if run.get("exploration"):
        return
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


def seed_discovered_tools(run: dict, chat: dict, registry: ToolRegistry) -> list[str]:
    """Inherit previously discovered deferred tools across turns in the same chat.

    Populates `run["discoveredTools"]` only (never promotes into `tools[]`) so the
    request tool schema prefix stays immutable for KV cache reuse while follow-up
    turns can immediately invoke already-searched tools without redundant `tool_search`.
    """
    existing = [n for n in (run.get("discoveredTools") or []) if isinstance(n, str) and registry.is_deferred(n)]
    seen = set(existing)
    merged = list(existing)

    def _add(name: Any) -> None:
        if isinstance(name, str) and name and name not in seen and registry.is_deferred(name):
            seen.add(name)
            merged.append(name)

    search_call_ids: set[str] = set()
    for msg in (chat.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for tc in (msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if fn.get("name") == "tool_search" and isinstance(tc.get("id"), str):
                    search_call_ids.add(tc["id"])
        elif msg.get("role") == "tool" and msg.get("tool_call_id") in search_call_ids:
            raw = msg.get("content")
            if isinstance(raw, str) and raw.lstrip().startswith("{"):
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict) and not parsed.get("error"):
                    for item in (parsed.get("found") or []):
                        if isinstance(item, dict):
                            _add(item.get("name"))
                    for name in (parsed.get("activated") or []):
                        _add(name)

    for trace in (chat.get("traces") or []):
        if not isinstance(trace, dict):
            continue
        if trace.get("invocationStatus") == "succeeded" and not trace.get("reportedError"):
            tname = trace.get("name")
            if isinstance(tname, str) and (
                trace.get("viaProxy") == "tool_invoke"
                or _browser_op_scope_for_tool(registry, tname) is not None
            ):
                _add(tname)

    if merged:
        run["discoveredTools"] = merged
    return merged


def seed_activated_tools(run: dict, chat: dict, registry: ToolRegistry) -> list[str]:
    """Restore/seed deferred tools activated in history or implied by deliverables.

    Tools discovered via pure-history `tool_search` (`run["discoveredTools"]`) are intentionally
    excluded from promotion into `tools[]` so the request tool schema prefix stays immutable.
    """
    discovered = set(run.get("discoveredTools") or [])
    names = [
        trace["name"] for trace in (chat.get("traces") or [])
        if trace.get("invocationStatus") == "succeeded" and not trace.get("reportedError")
        and trace.get("viaProxy") != "tool_invoke"
        and isinstance(trace.get("name"), str)
        and trace["name"] not in discovered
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


def _compact_tool_parameters(schema: Any) -> dict[str, Any]:
    """Return a compact parameter schema preserving required fields, types, and enums."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    compact_props: dict[str, Any] = {}
    for key, val in list(props.items())[:24]:
        if not isinstance(val, dict):
            continue
        entry: dict[str, Any] = {}
        if "type" in val:
            entry["type"] = val["type"]
        if isinstance(val.get("enum"), list):
            entry["enum"] = val["enum"][:12]
        if isinstance(val.get("items"), dict):
            items_summary: dict[str, Any] = {}
            if "type" in val["items"]:
                items_summary["type"] = val["items"]["type"]
            if isinstance(val["items"].get("enum"), list):
                items_summary["enum"] = val["items"]["enum"][:12]
            if items_summary:
                entry["items"] = items_summary
        desc = str(val.get("description") or "").strip()
        if desc:
            entry["description"] = desc[:80]
        compact_props[str(key)] = entry
    out: dict[str, Any] = {
        "type": schema.get("type") or "object",
        "properties": compact_props,
    }
    if isinstance(schema.get("required"), list) and schema["required"]:
        out["required"] = [str(r) for r in schema["required"] if isinstance(r, str)]
    return out


def archived_discovered_tool_schemas(
    chat: dict,
    run: dict,
    registry: ToolRegistry,
    *,
    allowed: Callable[[str, str], bool] | None = None,
    visible_tool_names: set[str] | frozenset[str] = frozenset(),
    max_total_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Return bounded schemas for tools discovered via tool_search before the compaction boundary.

    Only depends on compacted history (messages[:upto]), active registry permissions, and
    recently-used ordering within compacted traces so the prefix stays byte-stable between compactions.
    """
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    upto = int(compact_state.get("upto") or 0)
    messages = chat.get("messages") or []
    if upto < 0 or upto > len(messages):
        return []

    def _collect_searched_names(msg_slice: list[dict]) -> list[str]:
        search_ids: set[str] = set()
        for m in msg_slice:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if fn.get("name") == "tool_search" and tc.get("id"):
                    search_ids.add(str(tc["id"]))
        found_names: list[str] = []
        seen: set[str] = set()
        for m in msg_slice:
            if m.get("role") != "tool" or str(m.get("tool_call_id") or "") not in search_ids:
                continue
            try:
                payload = json.loads(str(m.get("content") or "{}"))
            except (ValueError, TypeError):
                continue
            for item in (payload.get("found") if isinstance(payload, dict) else None) or []:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    n = item["name"]
                    if n not in seen:
                        seen.add(n)
                        found_names.append(n)
        return found_names

    def _has_folded_tool_search(msg_slice: list[dict]) -> bool:
        search_ids: set[str] = set()
        for m in msg_slice:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if fn.get("name") == "tool_search" and tc.get("id"):
                    search_ids.add(str(tc["id"]))
        if not search_ids:
            return False
        for m in msg_slice:
            if m.get("role") != "tool" or str(m.get("tool_call_id") or "") not in search_ids:
                continue
            c = str(m.get("content") or "")
            if c.startswith("[已折叠工具结果") or c.startswith("[工具结果已清除]"):
                return True
        return False

    archived_names = _collect_searched_names(messages[:upto]) if upto > 0 else []
    visible_search_names = set(_collect_searched_names(messages[upto:]))
    discovered_list = [n for n in (run.get("discoveredTools") or []) if isinstance(n, str) and n]
    discovered_set = set(discovered_list)
    if not archived_names and discovered_list and _has_folded_tool_search(messages[upto:]):
        archived_names = [n for n in discovered_list if n not in visible_search_names]
    if not archived_names:
        return []

    # Prioritize tools actually invoked recently (by trace order) before unused discovered tools.
    archived_msg_call_ids = {
        str(m.get("tool_call_id"))
        for m in messages[:upto]
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    recent_rank: dict[str, int] = {}
    for idx, trace in enumerate(chat.get("traces") or []):
        if str(trace.get("id") or "") not in archived_msg_call_ids:
            continue
        tname = trace.get("name")
        if isinstance(tname, str) and tname:
            recent_rank[tname] = idx

    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    for order_idx, name in enumerate(archived_names):
        if name in visible_tool_names or name in visible_search_names:
            continue
        if discovered_set and name not in discovered_set:
            continue
        entry = registry.entries.get(name)
        if not entry:
            continue
        definition = entry[0]
        original_name = entry[3] if len(entry) > 3 and entry[3] else name
        if allowed is not None and not allowed(name, original_name):
            continue
        fn = definition.get("function") or {}
        compact_def = {
            "name": name,
            "description": str(fn.get("description") or "").strip()[:120],
            "parameters": _compact_tool_parameters(fn.get("parameters")),
        }
        rank = recent_rank.get(name, -1)
        candidates.append((1 if rank >= 0 else 0, rank, order_idx, compact_def))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    selected: list[dict[str, Any]] = []
    used_chars = 0
    for _used_flag, _rank, _idx, item in candidates:
        item_len = len(json.dumps(item, ensure_ascii=False))
        if selected and used_chars + item_len > max_total_chars:
            break
        selected.append(item)
        used_chars += item_len
    return selected
