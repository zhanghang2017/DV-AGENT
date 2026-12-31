"""Business-fact level information gain, fact lifecycle, and semantic repetition detection.

Complements exact call-fingerprint and periodic cycle detection in ExecutionLedger
without replacing them. Normalizes structured observations into business facts with
explicit evidence roles (environment | location | symptom | cause | verification),
manages fact lifecycle (active | superseded | disputed) across document/instance
boundaries, resolves conflicts on authoritative confirmation, and drives escalating
zero-gain signals (1 -> record, 2 -> reuse/gaps, 3 -> switch strategy, 4 -> re-evaluate).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from .capability_contracts import ensure_v3_metrics

FACT_KINDS = frozenset({
    "new_fact",
    "fact_changed",
    "corroboration",
    "conflict",
    "conflict_resolved",
    "duplicate_observation",
    "unknown_result",
})

EVIDENCE_ROLES = frozenset({
    "environment",
    "location",
    "symptom",
    "cause",
    "verification",
})

FACT_STATUSES = frozenset({
    "active",
    "superseded",
    "disputed",
})

_RESULT_SECTION_RE = re.compile(
    r"(?:^|\n)###\s+Result\s*\n(.*?)(?=\n###\s+|\Z)",
    re.DOTALL,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n([\[{].*?[\]}])\s*\n```", re.DOTALL)

_DIAGNOSTIC_KEYS = frozenset({
    "selector",
    "target",
    "targetId",
    "targets",
    "tagName",
    "id",
    "visible",
    "display",
    "position",
    "width",
    "height",
    "color",
    "backgroundColor",
    "fontSize",
    "zIndex",
    "opacity",
    "overflow",
    "computedStyles",
    "declaredStyles",
    "styles",
    "matchedRules",
    "styleSources",
    "box",
    "geometry",
    "parentLayout",
    "rect",
    "boundingRect",
    "ancestors",
    "elements",
    "error",
    "errors",
    "status",
    "statusCode",
    "url",
    "title",
    "count",
    "text",
    "value",
    "props",
    "state",
    "binding",
    "data",
    "ok",
    "matched",
    "verification",
    "calculation",
    "rootCause",
    "cause",
})

_VOLATILE_KEYS = frozenset({
    "timestamp",
    "ts",
    "durationMs",
    "wallMs",
    "authorizationMs",
    "callId",
    "runId",
    "probeMs",
    "observationMs",
    "requestId",
})

_NON_EVIDENCE_META_TOOLS = frozenset({
    "tool_search",
    "browser_navigate",
    "browser_navigate_back",
    "browser_tabs",
    "browser_wait_for",
    "browser_wait",
    "todo_update",
    "task_state_update",
    "task_state_read",
    "plan_submit",
})

_CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}

_SYMPTOM_ATTRS = frozenset({
    "box",
    "geometry",
    "rect",
    "boundingRect",
    "ancestors",
    "parentLayout",
    "visibility",
    "visible",
    "width",
    "height",
    "x",
    "y",
    "top",
    "left",
    "right",
    "bottom",
    "inViewport",
    "visual_observation",
})

_CAUSE_ATTRS = frozenset({
    "matchedRules",
    "styleSources",
    "computedStyles",
    "declaredStyles",
    "styles",
    "console_messages",
    "network_requests",
    "network_request",
    "error",
    "errors",
    "binding",
    "props",
    "state",
    "rootCause",
    "cause",
    "display",
    "position",
    "margin",
    "marginLeft",
    "marginRight",
    "margin-left",
    "margin-right",
    "justifyContent",
    "justify-content",
    "alignItems",
    "align-items",
    "textAlign",
    "text-align",
    "zIndex",
    "z-index",
    "overflow",
    "opacity",
    "pointerEvents",
    "pointer-events",
    "transform",
    "color",
    "backgroundColor",
})

_VERIFICATION_ATTRS = frozenset({
    "verification",
    "calculation",
    "crossCheck",
    "verified",
    "geometryCheck",
})


def normalize_target_id(raw: str) -> str:
    """Canonicalize target expressions like 'id cfg', 'id=cfg', 'id=\"cfg\"', '#cfg' -> '#cfg'."""
    text = str(raw or "").strip().strip("`「」\"'").strip()
    if not text:
        return "page"
    lower = text.lower()
    if lower in {"page", "document", "window", "body"}:
        return "page"
    m_id = re.match(r"^(?:id\s*(?:=|:|为|是)\s*|id\s+)['\"`]?([A-Za-z0-9_-]{1,80})['\"`]?$", text, re.IGNORECASE)
    if m_id:
        return f"#{m_id.group(1).lower()}"
    m_cls = re.match(r"^(?:class\s*(?:=|:|为|是)\s*|class\s+)['\"`]?([A-Za-z0-9_-]{1,80})['\"`]?$", text, re.IGNORECASE)
    if m_cls:
        return f".{m_cls.group(1).lower()}"
    if text.startswith("#") or text.startswith("."):
        return text.lower()
    return text


def infer_evidence_role(attribute: str, *, source: str = "", target: str = "page") -> str:
    """Classify a fact into one of the 5 evidence roles."""
    attr = str(attribute or "").strip()
    attr_lower = attr.lower()
    src_lower = str(source or "").strip().lower()

    if src_lower in {"browser_snapshot", "browser_find", "skill_read", "read_file", "read_text_file", "resource_read", "tool_result_read", "web_search"}:
        return "environment"
    if attr_lower in {"url", "viewport", "accessibility_tree", "title", "limitations"} or attr_lower.startswith("find:") or attr_lower.startswith("content"):
        return "environment"
    if attr_lower in {"matched", "dom", "element_instance"}:
        return "location"
    if attr in _VERIFICATION_ATTRS or attr_lower.startswith("verify.") or attr_lower.startswith("calc."):
        return "verification"
    if attr.startswith("style.") or attr.startswith("computed.") or attr.startswith("declared.") or attr in _CAUSE_ATTRS:
        return "cause"
    if attr in _SYMPTOM_ATTRS or attr_lower.startswith("parent.") or attr_lower.startswith("box."):
        return "symptom"
    if target == "page":
        return "environment"
    return "symptom"


def _hash_value(value: Any) -> str:
    if value is None:
        return "null"
    try:
        raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        raw = str(value)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:20]


def _strip_untrusted(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("<untrusted_page_content"):
        gt = stripped.find(">")
        end = stripped.rfind("</untrusted_page_content>")
        if gt != -1:
            return (stripped[gt + 1 : end] if end > gt else stripped[gt + 1 :]).strip()
    return stripped


def _extract_json_payload(result: Any) -> Any | None:
    if isinstance(result, dict):
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        if any(k in result for k in ("elements", "page", "evidence", "diffPct", "passed", "tabs", "results")):
            return result
        content = result.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    parsed = _parse_json_from_text(part["text"])
                    if parsed is not None:
                        return parsed
        if isinstance(result.get("text"), str):
            parsed = _parse_json_from_text(result["text"])
            if parsed is not None:
                return parsed
        return result
    if isinstance(result, list):
        return result
    if isinstance(result, str):
        return _parse_json_from_text(result)
    return None


def _parse_json_from_text(text: str) -> Any | None:
    stripped = _strip_untrusted(text)
    if not stripped:
        return None
    if stripped[0] in ("{", "[") and stripped[-1] in ("}", "]"):
        try:
            return json.loads(stripped)
        except (ValueError, TypeError):
            pass
    sec = _RESULT_SECTION_RE.search(stripped)
    if sec:
        cand = sec.group(1).strip()
        if cand and cand[0] in ("{", "["):
            try:
                return json.loads(cand)
            except (ValueError, TypeError):
                pass
    fence = _FENCED_JSON_RE.search(stripped)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except (ValueError, TypeError):
            pass
    return None


def _clean_value(val: Any, *, max_str: int = 240) -> Any:
    if isinstance(val, dict):
        return {
            str(k): _clean_value(v, max_str=max_str)
            for k, v in list(val.items())[:24]
            if str(k) not in _VOLATILE_KEYS
        }
    if isinstance(val, list):
        return [_clean_value(item, max_str=max_str) for item in val[:24]]
    if isinstance(val, str):
        return val[:max_str]
    return val


def _make_fact(
    *,
    target: str,
    operation: str,
    attribute: str,
    value: Any,
    source: str,
    page_version: int | str,
    call_id: str,
    opaque: bool = False,
    confidence: str = "high",
    evidence_role: str | None = None,
    observation_scope: dict[str, Any] | None = None,
    covered_targets: list[str] | None = None,
) -> dict[str, Any]:
    clean_target = normalize_target_id(str(target or "page")[:160])
    clean_attr = str(attribute or "state").strip()[:120] or "state"
    cleaned = None if opaque else _clean_value(value)
    role = evidence_role if evidence_role in EVIDENCE_ROLES else infer_evidence_role(clean_attr, source=source, target=clean_target)
    scope = dict(observation_scope or {})
    scope.setdefault("pageVersion", str(page_version if page_version is not None else 0))
    norm_covered = [normalize_target_id(t) for t in (covered_targets or []) if isinstance(t, str) and t.strip()]
    return {
        "target": clean_target,
        "targetId": clean_target,
        "operation": str(operation or "read").strip()[:64],
        "attribute": clean_attr,
        "value": cleaned,
        "valueHash": "opaque" if opaque else _hash_value(cleaned),
        "source": str(source or "tool").strip()[:80],
        "pageVersion": str(page_version if page_version is not None else 0),
        "observationScope": scope,
        "observedAt": int(time.time() * 1000),
        "callId": str(call_id or ""),
        "opaque": bool(opaque),
        "confidence": confidence,
        "evidenceRole": role,
        **({"coveredTargets": norm_covered} if norm_covered else {}),
    }


def _extract_browser_inspect_facts(
    payload: dict[str, Any],
    *,
    source: str,
    page_version: int | str,
    call_id: str,
) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    seen_target_attrs: set[tuple[str, str]] = set()
    page = payload.get("page") if isinstance(payload.get("page"), dict) else {}
    page_url = str(page.get("url") or "")
    eff_page_pv = page.get("pageRevision", page_version)
    base_scope: dict[str, Any] = {
        "pageVersion": str(eff_page_pv if eff_page_pv is not None else 0),
        **({"url": page_url} if page_url else {}),
        **({"tabId": str(page.get("tabId"))} if page.get("tabId") else {}),
    }

    # Direct runtime-consumable evidence array emitted by browser_inspect.
    raw_evidence = payload.get("evidence")
    if isinstance(raw_evidence, list) and raw_evidence:
        for item in raw_evidence[:80]:
            if not isinstance(item, dict):
                continue
            target = normalize_target_id(str(item.get("target") or item.get("targetId") or item.get("selector") or "page"))
            attr = str(item.get("attribute") or item.get("property") or "state")
            seen_target_attrs.add((target, attr))
            ev_scope = dict(base_scope)
            if item.get("elementInstance"):
                ev_scope["elementInstance"] = str(item["elementInstance"])
            if item.get("frameId"):
                ev_scope["frameId"] = str(item["frameId"])
            facts.append(_make_fact(
                target=target,
                operation="inspect",
                attribute=attr,
                value=item.get("value"),
                source=str(item.get("source") or source),
                page_version=item.get("pageVersion", eff_page_pv),
                call_id=call_id,
                confidence=str(item.get("confidence") or "high"),
                evidence_role=str(item.get("evidenceRole") or "") or None,
                observation_scope=ev_scope,
                covered_targets=item.get("coveredTargets") if isinstance(item.get("coveredTargets"), list) else None,
            ))

    if page:
        if page.get("url") and ("page", "url") not in seen_target_attrs:
            seen_target_attrs.add(("page", "url"))
            facts.append(_make_fact(
                target="page",
                operation="inspect",
                attribute="url",
                value=page["url"],
                source=source,
                page_version=eff_page_pv,
                call_id=call_id,
                evidence_role="environment",
                observation_scope=base_scope,
            ))
        if isinstance(page.get("viewport"), dict) and ("page", "viewport") not in seen_target_attrs:
            seen_target_attrs.add(("page", "viewport"))
            facts.append(_make_fact(
                target="page",
                operation="inspect",
                attribute="viewport",
                value=page["viewport"],
                source=source,
                page_version=eff_page_pv,
                call_id=call_id,
                evidence_role="environment",
                observation_scope=base_scope,
            ))

    elements = payload.get("elements")
    if isinstance(elements, list):
        for idx, el in enumerate(elements[:16]):
            if not isinstance(el, dict):
                continue
            target = normalize_target_id(str(el.get("selector") or el.get("targetId") or f"element:{idx}"))
            el_scope = dict(base_scope)
            if el.get("elementInstance"):
                el_scope["elementInstance"] = str(el["elementInstance"])
            if el.get("frameId"):
                el_scope["frameId"] = str(el["frameId"])
            matched_flag = bool(el.get("matched"))
            if (target, "matched") not in seen_target_attrs:
                seen_target_attrs.add((target, "matched"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="matched",
                    value={"matched": matched_flag, "matchCount": el.get("matchCount", 0)},
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="location",
                    observation_scope=el_scope,
                ))
            if not matched_flag:
                # matched: false only proves target was not found; never emit symptom/cause facts for it.
                continue
            if isinstance(el.get("dom"), dict) and (target, "dom") not in seen_target_attrs:
                seen_target_attrs.add((target, "dom"))
                dom = el["dom"]
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="dom",
                    value={
                        k: dom.get(k)
                        for k in ("tagName", "id", "classList", "visible", "hiddenReason", "role", "textPreview")
                        if k in dom
                    },
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="location",
                    observation_scope=el_scope,
                ))
            if isinstance(el.get("box"), dict) and (target, "box") not in seen_target_attrs:
                seen_target_attrs.add((target, "box"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="box",
                    value=el["box"],
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="symptom",
                    observation_scope=el_scope,
                ))
            if isinstance(el.get("parentLayout"), dict) and (target, "parentLayout") not in seen_target_attrs:
                seen_target_attrs.add((target, "parentLayout"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="parentLayout",
                    value=el["parentLayout"],
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="symptom",
                    observation_scope=el_scope,
                ))
            if isinstance(el.get("computedStyles"), dict) and el["computedStyles"]:
                for prop, val in list(el["computedStyles"].items())[:24]:
                    attr_name = f"style.{prop}"
                    if (target, attr_name) in seen_target_attrs:
                        continue
                    seen_target_attrs.add((target, attr_name))
                    facts.append(_make_fact(
                        target=target,
                        operation="inspect",
                        attribute=attr_name,
                        value=val,
                        source=source,
                        page_version=eff_page_pv,
                        call_id=call_id,
                        evidence_role="cause",
                        observation_scope=el_scope,
                    ))
            if isinstance(el.get("matchedRules"), list) and el["matchedRules"] and (target, "matchedRules") not in seen_target_attrs:
                seen_target_attrs.add((target, "matchedRules"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="matchedRules",
                    value=[
                        {
                            "selector": r.get("selector"),
                            "origin": r.get("origin"),
                            "source": r.get("source"),
                            "properties": r.get("properties"),
                        }
                        for r in el["matchedRules"][:12]
                        if isinstance(r, dict)
                    ],
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="cause",
                    observation_scope=el_scope,
                ))
            if isinstance(el.get("ancestors"), list) and el["ancestors"] and (target, "ancestors") not in seen_target_attrs:
                seen_target_attrs.add((target, "ancestors"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="ancestors",
                    value=el["ancestors"][:8],
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="symptom",
                    observation_scope=el_scope,
                ))
            if isinstance(el.get("limitations"), list) and el["limitations"] and (target, "limitations") not in seen_target_attrs:
                seen_target_attrs.add((target, "limitations"))
                facts.append(_make_fact(
                    target=target,
                    operation="inspect",
                    attribute="limitations",
                    value=el["limitations"],
                    source=source,
                    page_version=eff_page_pv,
                    call_id=call_id,
                    evidence_role="environment",
                    observation_scope=el_scope,
                ))
    return facts


def normalize_tool_facts(
    tool_name: str,
    args: Any,
    result: Any,
    *,
    call_id: str,
    page_version: int | str = 0,
    failed: bool = False,
    error_code: str | None = None,
    page_url: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize a tool invocation's result into business-level facts with evidence roles.

    Arbitrary unparseable JavaScript results from browser_evaluate are explicitly
    marked opaque (classified as unknown_result) so they are never falsely treated
    as semantic duplicates.
    """
    if tool_name in _NON_EVIDENCE_META_TOOLS:
        return []
    norm_args = args if isinstance(args, dict) else {}
    target_hint = normalize_target_id(str(
        norm_args.get("selector")
        or norm_args.get("ref")
        or norm_args.get("url")
        or norm_args.get("path")
        or norm_args.get("name")
        or norm_args.get("targetId")
        or norm_args.get("query")
        or norm_args.get("tabId")
        or "page"
    )[:160])
    base_scope: dict[str, Any] = {
        "pageVersion": str(page_version if page_version is not None else 0),
        **({"url": str(page_url)} if page_url else {}),
    }

    if failed:
        return [_make_fact(
            target=target_hint,
            operation=tool_name,
            attribute="error",
            value={"errorCode": error_code or "TOOL_ERROR"},
            source=tool_name,
            page_version=page_version,
            call_id=call_id,
            opaque=True,
            confidence="low",
            evidence_role="environment",
            observation_scope=base_scope,
        )]

    # 1. browser_inspect structured diagnostic output
    if tool_name == "browser_inspect":
        payload = _extract_json_payload(result)
        if isinstance(payload, dict):
            facts = _extract_browser_inspect_facts(
                payload,
                source="browser_inspect",
                page_version=page_version,
                call_id=call_id,
            )
            if facts:
                return facts
        return [_make_fact(
            target=target_hint,
            operation="inspect",
            attribute="raw",
            value=None,
            source="browser_inspect",
            page_version=page_version,
            call_id=call_id,
            opaque=True,
            evidence_role="environment",
            observation_scope=base_scope,
        )]

    # 2. browser_evaluate / browser_eval — careful handling of arbitrary JS
    if tool_name in {"browser_evaluate", "browser_eval"}:
        payload = _extract_json_payload(result)
        if isinstance(payload, dict) and set(payload.keys()) <= {"value", "source", "tool", "tabId", "pageRevision", "executionState", "contentHash"} and "value" in payload:
            payload = payload["value"]
        if isinstance(payload, dict):
            non_envelope = {
                k: v for k, v in payload.items()
                if k not in ("source", "tool", "runId", "profileId", "tabId", "pageRevision", "executionState", "content", "contentHash", "playwrightOutputs", "outputDir")
                and k not in _VOLATILE_KEYS
            }
            if non_envelope and (
                bool(set(non_envelope.keys()) & _DIAGNOSTIC_KEYS)
                or (len(non_envelope) <= 20 and all(isinstance(v, (str, int, float, bool, type(None))) for v in non_envelope.values()))
            ):
                el_target = normalize_target_id(str(non_envelope.get("selector") or non_envelope.get("target") or non_envelope.get("targetId") or target_hint))
                covered = non_envelope.get("coveredTargets") if isinstance(non_envelope.get("coveredTargets"), list) else None
                eval_scope = dict(base_scope)
                if non_envelope.get("elementInstance"):
                    eval_scope["elementInstance"] = str(non_envelope["elementInstance"])
                if non_envelope.get("frameId"):
                    eval_scope["frameId"] = str(non_envelope["frameId"])
                facts: list[dict[str, Any]] = []
                for k, v in list(non_envelope.items())[:24]:
                    if k in ("selector", "target", "targetId", "coveredTargets", "elementInstance", "frameId"):
                        continue
                    if k in ("computedStyles", "styles") and isinstance(v, dict):
                        for sp, sv in list(v.items())[:20]:
                            facts.append(_make_fact(
                                target=el_target,
                                operation="evaluate",
                                attribute=f"style.{sp}",
                                value=sv,
                                source="browser_evaluate",
                                page_version=page_version,
                                call_id=call_id,
                                confidence="medium",
                                evidence_role="cause",
                                observation_scope=eval_scope,
                                covered_targets=covered,
                            ))
                    elif k == "declaredStyles" and isinstance(v, dict):
                        # Separate semantic namespace for declared vs computed styles (P1-1).
                        for sp, sv in list(v.items())[:20]:
                            facts.append(_make_fact(
                                target=el_target,
                                operation="evaluate",
                                attribute=f"declared.{sp}",
                                value=sv,
                                source="browser_evaluate",
                                page_version=page_version,
                                call_id=call_id,
                                confidence="medium",
                                evidence_role="cause",
                                observation_scope=eval_scope,
                                covered_targets=covered,
                            ))
                    else:
                        facts.append(_make_fact(
                            target=el_target,
                            operation="evaluate",
                            attribute=str(k),
                            value=v,
                            source="browser_evaluate",
                            page_version=page_version,
                            call_id=call_id,
                            confidence="medium",
                            observation_scope=eval_scope,
                            covered_targets=covered,
                        ))
                if facts:
                    return facts
        return [_make_fact(
            target=target_hint,
            operation="evaluate",
            attribute="js_result",
            value=None,
            source="browser_evaluate",
            page_version=page_version,
            call_id=call_id,
            opaque=True,
            confidence="low",
            evidence_role="environment",
            observation_scope=base_scope,
        )]

    # 3. browser_snapshot / browser_find -> strictly environment facts
    if tool_name in {"browser_snapshot", "browser_find"}:
        content_hash = result.get("contentHash") if isinstance(result, dict) else None
        text_repr = ""
        if isinstance(result, dict):
            if isinstance(result.get("content"), list):
                text_repr = "\n".join(
                    str(p.get("text") or "")
                    for p in result["content"]
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            elif isinstance(result.get("text"), str):
                text_repr = result["text"]
        elif isinstance(result, str):
            text_repr = result
        digest = str(content_hash or _hash_value(text_repr.strip()))
        attr = f"find:{norm_args.get('query') or norm_args.get('text') or 'all'}" if tool_name == "browser_find" else "accessibility_tree"
        return [_make_fact(
            target="page",
            operation=tool_name,
            attribute=attr,
            value={"digest": digest, "chars": len(text_repr)},
            source=tool_name,
            page_version=page_version,
            call_id=call_id,
            evidence_role="environment",
            observation_scope=base_scope,
        )]

    # 4. browser_console_messages / browser_network_requests / browser_network_request
    if tool_name in {"browser_console_messages", "browser_network_requests", "browser_network_request"}:
        payload = _extract_json_payload(result)
        return [_make_fact(
            target=str(norm_args.get("url") or norm_args.get("requestId") or "page"),
            operation=tool_name,
            attribute=tool_name.replace("browser_", ""),
            value=payload if payload is not None else str(result)[:400],
            source=tool_name,
            page_version=page_version,
            call_id=call_id,
            evidence_role="cause",
            observation_scope=base_scope,
        )]

    # 5. browser_take_screenshot / browser_visual_compare / image_compare
    if tool_name in {"browser_take_screenshot", "browser_visual_compare", "image_compare"}:
        if isinstance(result, dict):
            summary_val = {
                k: result.get(k)
                for k in ("contentHash", "attachmentId", "diffPct", "exceedingCellCount", "passed", "width", "height")
                if k in result
            }
            if summary_val:
                return [_make_fact(
                    target=str(norm_args.get("selector") or norm_args.get("targetId") or norm_args.get("region") or "page"),
                    operation=tool_name,
                    attribute="visual_observation",
                    value=summary_val,
                    source=tool_name,
                    page_version=page_version,
                    call_id=call_id,
                    evidence_role="verification" if tool_name in {"browser_visual_compare", "image_compare"} else "symptom",
                    observation_scope=base_scope,
                )]

    # 6. Read tools (skill_read, read_file, web_fetch, etc.) -> environment facts
    if tool_name in {"web_fetch", "web_search", "artifact_read", "resource_read", "tool_result_read", "skill_read", "read_file", "read_text_file"}:
        range_suffix = ""
        if "offset" in norm_args or "limit" in norm_args:
            range_suffix = f":{norm_args.get('offset', 0)}:{norm_args.get('limit', '')}"
        elif "expr" in norm_args:
            range_suffix = f":expr:{_hash_value(norm_args.get('expr'))[:8]}"
        return [_make_fact(
            target=target_hint,
            operation=tool_name,
            attribute=f"content{range_suffix}",
            value=_hash_value(result),
            source=tool_name,
            page_version=page_version,
            call_id=call_id,
            evidence_role="environment",
            observation_scope=base_scope,
        )]

    # 7. Generic structured dict fallback
    if isinstance(result, dict):
        cleaned = {
            k: v for k, v in result.items()
            if k not in _VOLATILE_KEYS
        }
        if cleaned:
            generic_target = target_hint if target_hint != "page" else f"tool:{tool_name}"
            arg_suffix = f":{_hash_value(norm_args)[:10]}" if norm_args else ""
            return [_make_fact(
                target=generic_target,
                operation=tool_name,
                attribute=f"result{arg_suffix}",
                value=_hash_value(cleaned),
                source=tool_name,
                page_version=page_version,
                call_id=call_id,
                confidence="medium",
                evidence_role="symptom",
                observation_scope=base_scope,
            )]

    return [_make_fact(
        target=target_hint,
        operation=tool_name,
        attribute="raw",
        value=None,
        source=tool_name,
        page_version=page_version,
        call_id=call_id,
        opaque=True,
        confidence="low",
        evidence_role="environment",
        observation_scope=base_scope,
    )]


def extract_execution_progress(result: Any, *, trusted: bool = False) -> dict[str, Any] | None:
    """Extract structured executionProgress ONLY from tools explicitly declaring support.

    Ordinary tools returning business fields like 'page', 'progress', or 'cursor' are
    never automatically trusted as Agent execution progress (V3 Section 4.2).
    """
    if not trusted or not isinstance(result, dict):
        return None
    ep = result.get("executionProgress")
    if not isinstance(ep, dict):
        return None
    scope = str(ep.get("scope") or "").strip()[:120]
    if not scope:
        return None
    raw_processed = ep.get("processed")
    processed = raw_processed if isinstance(raw_processed, (int, float)) and not isinstance(raw_processed, bool) else None
    raw_total = ep.get("total")
    total = raw_total if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) else None
    raw_cursor = ep.get("cursor")
    cursor = str(raw_cursor).strip()[:160] if isinstance(raw_cursor, (str, int, float)) and not isinstance(raw_cursor, bool) and str(raw_cursor).strip() else None
    if processed is None and cursor is None:
        return None
    return {
        "scope": scope,
        **({"processed": processed} if processed is not None else {}),
        **({"total": total} if total is not None else {}),
        **({"cursor": cursor} if cursor is not None else {}),
    }


INFO_GAIN_STATE_VERSION = 4

PROGRESS_STATES = frozenset({
    "waiting",
    "advanced",
    "stalled",
    "unknown",
})


def ensure_info_gain_state(run: dict) -> dict[str, Any]:
    state = run.get("infoGainState")
    if not isinstance(state, dict):
        state = {
            "version": INFO_GAIN_STATE_VERSION,
            "consecutiveNoGainRounds": 0,
            "maxConsecutiveNoGainRounds": 0,
            "repeatedExplorationCount": 0,
            "totalFacts": 0,
            "newFactsCount": 0,
            "changedFactsCount": 0,
            "corroborationCount": 0,
            "conflictCount": 0,
            "conflictResolvedCount": 0,
            "duplicateCount": 0,
            "unknownCount": 0,
            "seenTargets": [],
            "lastPageVersion": None,
            "lastUrl": None,
            "lastAction": None,
            "lastProgress": None,
            "lastFailureSignature": None,
            "consecutiveSameFailure": 0,
            "failedStrategies": [],
            "progressByScope": {},
            "recentStateHashes": [],
            "strategySwitchCount": 0,
            "lastGoalAdvanced": False,
            "lastObservationChanged": False,
            "explorationRounds": 0,
            "explorationReviewPending": False,
            "explorationPostReviewRounds": 0,
            "explorationReviewSnapshot": None,
        }
        run["infoGainState"] = state
    else:
        # Migrate legacy infoGainState on resume: discard unattributed stall streaks and
        # removed heuristic fields while preserving verified evidence and progress history.
        if int(state.get("version") or 0) < INFO_GAIN_STATE_VERSION or "opaqueGraceUsed" in state or "openDiscoveryDone" in state:
            state["version"] = INFO_GAIN_STATE_VERSION
            state["consecutiveNoGainRounds"] = 0
            state["lastAction"] = None
            state["lastProgress"] = None
            state["explorationRounds"] = 0
            state["explorationReviewPending"] = False
            state["explorationPostReviewRounds"] = 0
            state["explorationReviewSnapshot"] = None
            state.pop("opaqueGraceUsed", None)
            state.pop("openDiscoveryDone", None)
            state.pop("initialSetupSeen", None)
        state.setdefault("version", INFO_GAIN_STATE_VERSION)
        state.setdefault("conflictResolvedCount", 0)
        state.setdefault("lastUrl", None)
        state.setdefault("lastProgress", None)
        state.setdefault("lastFailureSignature", None)
        state.setdefault("consecutiveSameFailure", 0)
        state.setdefault("failedStrategies", [])
        state.setdefault("progressByScope", {})
        state.setdefault("recentStateHashes", [])
        state.setdefault("strategySwitchCount", 0)
        state.setdefault("lastGoalAdvanced", False)
        state.setdefault("lastObservationChanged", False)
        state.setdefault("explorationRounds", 0)
        state.setdefault("explorationReviewPending", False)
        state.setdefault("explorationPostReviewRounds", 0)
        state.setdefault("explorationReviewSnapshot", None)
    return state


def _collect_open_and_resolved_questions(run: dict) -> tuple[list[str], dict[str, set[str]]]:
    task_state = run.get("taskState") if isinstance(run, dict) and isinstance(run.get("taskState"), dict) else {}
    open_qs: list[str] = []
    resolved_qs: dict[str, set[str]] = {}
    for item in task_state.get("openQuestions") or []:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        if not q_text:
            continue
        if item.get("status", "open") == "resolved":
            resolved_qs[q_text] = {r for r in item.get("references") or [] if isinstance(r, str)}
        else:
            if q_text not in open_qs:
                open_qs.append(q_text)
    return open_qs, resolved_qs


def _collect_run_evidence_refs(run: dict) -> set[str]:
    refs: set[str] = set()
    ledger = run.get("factLedger") if isinstance(run, dict) and isinstance(run.get("factLedger"), dict) else {}
    for entry in ledger.values():
        if not isinstance(entry, dict) or entry.get("status", "active") != "active":
            continue
        for ref in entry.get("evidenceRefs") or []:
            if isinstance(ref, str) and ref.strip():
                refs.add(ref.strip())
    for rec in (run.get("evidenceRecords") or []) if isinstance(run, dict) else []:
        if isinstance(rec, dict):
            val = rec.get("sourceCallId")
            if isinstance(val, str) and val.strip():
                refs.add(val.strip())
    facts = run.get("executionFacts") if isinstance(run, dict) and isinstance(run.get("executionFacts"), dict) else {}
    for ref in facts.get("verifiedRefs") or []:
        if isinstance(ref, str) and ref.strip():
            refs.add(ref.strip())
    return refs


def reset_exploration_state(ig_state: dict[str, Any]) -> None:
    """Clear exploration counters and temporary review snapshot upon verified progress or clarification."""
    ig_state["explorationRounds"] = 0
    ig_state["explorationReviewPending"] = False
    ig_state["explorationPostReviewRounds"] = 0
    ig_state["explorationReviewSnapshot"] = None


def invalidate_stale_facts(
    run: dict,
    *,
    reason: str,
    target_id: str | None = None,
    new_page_version: str | None = None,
) -> int:
    """Mark active facts in run['factLedger'] as superseded on reload, mutation, or instance replacement."""
    ledger_map = run.get("factLedger")
    if not isinstance(ledger_map, dict):
        return 0
    norm_tgt = normalize_target_id(target_id) if target_id else None
    count = 0
    for entry in ledger_map.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("status", "active") != "active":
            continue
        if norm_tgt and normalize_target_id(str(entry.get("targetId") or entry.get("target") or "")) != norm_tgt:
            continue
        if new_page_version is not None and str(entry.get("pageVersion") or "") == str(new_page_version):
            continue
        entry["status"] = "superseded"
        entry["supersededReason"] = reason
        count += 1
    return count


def _resolve_open_conflicts_for_key(
    conflicts_list: list[dict[str, Any]],
    *,
    target: str,
    attribute: str,
    resolved_value: Any,
    call_id: str,
    reason: str,
) -> int:
    resolved_count = 0
    for c in conflicts_list:
        if not isinstance(c, dict) or c.get("resolved"):
            continue
        if normalize_target_id(str(c.get("target") or "")) == target and str(c.get("attribute") or "") == attribute:
            c["resolved"] = True
            c["resolvedValue"] = resolved_value
            c["resolvedBy"] = call_id
            c["resolutionReason"] = reason
            if call_id and call_id not in c.setdefault("evidenceRefs", []):
                c["evidenceRefs"].append(call_id)
            resolved_count += 1
    return resolved_count


def _is_authoritative_resolution(
    existing: dict[str, Any],
    incoming_fact: dict[str, Any],
) -> bool:
    """Determine whether an incoming observation is authoritative enough to resolve a conflict.

    Authoritative confirmation occurs when:
    - Incoming source is higher-confidence structured tool (e.g. browser_inspect / high > medium), OR
    - Incoming value matches an existing corroborated value or is confirmed by a 2nd independent source.
    """
    inc_conf = _CONFIDENCE_RANK.get(str(incoming_fact.get("confidence") or "medium"), 2)
    ex_conf = _CONFIDENCE_RANK.get(str(existing.get("confidence") or "medium"), 2)
    inc_src = str(incoming_fact.get("source") or "")
    if inc_src == "browser_inspect" and inc_conf >= ex_conf:
        return True
    if inc_conf > ex_conf:
        return True
    # Confirming the previously established value from a third independent observation also resolves dispute
    if incoming_fact.get("valueHash") == existing.get("valueHash") and inc_src not in (existing.get("sources") or []):
        return True
    return False


def evaluate_batch_info_gain(
    run: dict,
    batch_facts: list[dict[str, Any]],
    *,
    mutated_page: bool = False,
    wrote_state: bool = False,
    confirmed_write: bool = False,
    user_clarified: bool = False,
    is_waiting: bool = False,
    is_passive_only: bool = False,
    page_version: int | str | None = None,
    page_url: str | None = None,
    progress_signals: list[dict[str, Any]] | None = None,
    target_ids: list[str] | None = None,
    has_open_criteria: bool = False,
    verified_deliverable: bool = False,
    loop_signal: str | None = None,
    batch_failed: bool = False,
    failure_signature: str | None = None,
) -> dict[str, Any]:
    """Evaluate normalized facts from a completed tool batch into four progress states.

    States (strict priority: waiting > advanced > stalled > unknown):
    - waiting:  external wait / user authorization; pauses stagnation counter.
    - advanced: explicit requirement verified, trusted work scope advanced,
                verified deliverable, or conflict resolved; resets stagnation counter.
    - stalled:  repeated operation/result, repeated identical failure, state oscillation,
                or explicit progress stagnation; increments stagnation counter.
    - unknown:  new information of undetermined business value; neither increments
                nor resets stagnation counter.
    """
    _ = (target_ids, has_open_criteria)
    ig_state = ensure_info_gain_state(run)
    ledger_map = run.setdefault("factLedger", {})
    if not isinstance(ledger_map, dict):
        ledger_map = {}
        run["factLedger"] = ledger_map
    conflicts_list = run.setdefault("factConflicts", [])
    if not isinstance(conflicts_list, list):
        conflicts_list = []
        run["factConflicts"] = conflicts_list

    prev_pv = ig_state.get("lastPageVersion")
    cur_pv = str(page_version) if page_version is not None else prev_pv
    page_version_changed = bool(prev_pv is not None and cur_pv is not None and cur_pv != prev_pv)
    if cur_pv is not None:
        ig_state["lastPageVersion"] = cur_pv

    prev_url = ig_state.get("lastUrl")
    cur_url = str(page_url).strip() if page_url else prev_url
    url_changed = bool(prev_url and cur_url and cur_url != prev_url)
    if cur_url:
        ig_state["lastUrl"] = cur_url

    # Lifecycle invalidation on document reload / navigation / page mutation (P1-1).
    invalidated_count = 0
    if page_version_changed or url_changed:
        invalidated_count += invalidate_stale_facts(
            run,
            reason="document_reload" if page_version_changed else "navigation",
            new_page_version=cur_pv,
        )
    elif mutated_page or wrote_state:
        invalidated_count += invalidate_stale_facts(run, reason="post_mutation")

    seen_targets: list[str] = list(ig_state.get("seenTargets") or [])
    seen_targets_set = set(seen_targets)

    counts = {
        "new_fact": 0,
        "fact_changed": 0,
        "corroboration": 0,
        "conflict": 0,
        "conflict_resolved": 0,
        "duplicate_observation": 0,
        "unknown_result": 0,
    }
    new_targets_in_batch: list[str] = []
    batch_conflicts: list[dict[str, Any]] = []
    classified_facts: list[dict[str, Any]] = []
    now_ms = int(time.time() * 1000)

    for fact in batch_facts or ():
        if not isinstance(fact, dict):
            continue
        target = normalize_target_id(str(fact.get("targetId") or fact.get("target") or "page"))
        attr = str(fact.get("attribute") or "state")
        source = str(fact.get("source") or "tool")
        pv = str(fact.get("pageVersion") or cur_pv or "0")
        call_id = str(fact.get("callId") or "")
        val_hash = str(fact.get("valueHash") or "opaque")
        is_opaque = bool(fact.get("opaque"))
        role = str(fact.get("evidenceRole") or infer_evidence_role(attr, source=source, target=target))
        confidence = str(fact.get("confidence") or "high")
        obs_scope = dict(fact.get("observationScope") or {})
        obs_scope.setdefault("pageVersion", pv)
        if cur_url and "url" not in obs_scope:
            obs_scope["url"] = cur_url
        covered_targets = [
            normalize_target_id(t)
            for t in (fact.get("coveredTargets") or [])
            if isinstance(t, str) and t.strip()
        ]

        if target and target not in seen_targets_set and target != "page":
            seen_targets_set.add(target)
            seen_targets.append(target)
            new_targets_in_batch.append(target)

        if is_opaque:
            counts["unknown_result"] += 1
            classified_facts.append({**fact, "gainKind": "unknown_result"})
            continue

        # Element instance replacement check: if elementInstance changed for this target,
        # supersede old instance facts for this target before recording the new observation.
        inc_inst = str(obs_scope.get("elementInstance") or "")
        if inc_inst:
            for e_entry in ledger_map.values():
                if not isinstance(e_entry, dict) or e_entry.get("status", "active") != "active":
                    continue
                if normalize_target_id(str(e_entry.get("targetId") or e_entry.get("target") or "")) != target:
                    continue
                ex_inst = str((e_entry.get("observationScope") or {}).get("elementInstance") or "")
                if ex_inst and ex_inst != inc_inst:
                    e_entry["status"] = "superseded"
                    e_entry["supersededReason"] = "instance_replaced"

        key = f"{target}::{attr}"
        existing = ledger_map.get(key)
        if not isinstance(existing, dict) or existing.get("status") == "superseded":
            prev_hist = list(existing.get("history") or []) if isinstance(existing, dict) else []
            if isinstance(existing, dict):
                prev_hist.append({
                    "value": existing.get("value"),
                    "valueHash": existing.get("valueHash"),
                    "pageVersion": existing.get("pageVersion"),
                    "status": "superseded",
                    "reason": existing.get("supersededReason") or "replaced",
                })
                prev_hist = prev_hist[-8:]
            ledger_map[key] = {
                "target": target,
                "targetId": target,
                "attribute": attr,
                "value": fact.get("value"),
                "valueHash": val_hash,
                "sources": [source],
                "pageVersion": pv,
                "observationScope": obs_scope,
                "observedAt": fact.get("observedAt") or now_ms,
                "evidenceRefs": [call_id] if call_id else [],
                "evidenceRole": role,
                "confidence": confidence,
                "status": "active",
                **({"coveredTargets": covered_targets} if covered_targets else {}),
                "history": prev_hist,
            }
            if isinstance(existing, dict):
                # Re-observing after supersession is a fresh fact change on the new scope/instance.
                counts["fact_changed"] += 1
                classified_facts.append({**fact, "gainKind": "fact_changed"})
            else:
                counts["new_fact"] += 1
                classified_facts.append({**fact, "gainKind": "new_fact"})
            continue

        # If existing entry is currently disputed, check whether incoming fact resolves it.
        if existing.get("status") == "disputed":
            if _is_authoritative_resolution(existing, fact):
                existing.setdefault("history", []).append({
                    "value": existing.get("value"),
                    "valueHash": existing.get("valueHash"),
                    "pageVersion": existing.get("pageVersion"),
                    "status": "disputed",
                })
                existing["history"] = existing["history"][-8:]
                existing["value"] = fact.get("value")
                existing["valueHash"] = val_hash
                existing["pageVersion"] = pv
                existing["observationScope"] = obs_scope
                existing["observedAt"] = fact.get("observedAt") or now_ms
                existing["confidence"] = confidence
                existing["status"] = "active"
                if source not in existing.setdefault("sources", []):
                    existing["sources"].append(source)
                if call_id and call_id not in existing.setdefault("evidenceRefs", []):
                    existing["evidenceRefs"].append(call_id)
                _resolve_open_conflicts_for_key(
                    conflicts_list,
                    target=target,
                    attribute=attr,
                    resolved_value=fact.get("value"),
                    call_id=call_id,
                    reason="authoritative_confirmation",
                )
                counts["conflict_resolved"] += 1
                classified_facts.append({**fact, "gainKind": "conflict_resolved"})
                continue

        if existing.get("valueHash") == val_hash:
            prev_sources = existing.get("sources") if isinstance(existing.get("sources"), list) else []
            if covered_targets:
                merged_cov = list(dict.fromkeys([*(existing.get("coveredTargets") or []), *covered_targets]))
                existing["coveredTargets"] = merged_cov
            if source not in prev_sources:
                prev_sources.append(source)
                existing["sources"] = prev_sources
                if call_id and call_id not in existing.setdefault("evidenceRefs", []):
                    existing["evidenceRefs"].append(call_id)
                existing["observedAt"] = fact.get("observedAt") or now_ms
                counts["corroboration"] += 1
                classified_facts.append({**fact, "gainKind": "corroboration"})
            elif existing.get("pageVersion") != pv:
                existing["pageVersion"] = pv
                existing["observationScope"] = obs_scope
                existing["observedAt"] = fact.get("observedAt") or now_ms
                if call_id and call_id not in existing.setdefault("evidenceRefs", []):
                    existing["evidenceRefs"].append(call_id)
                counts["corroboration"] += 1
                classified_facts.append({**fact, "gainKind": "corroboration"})
            else:
                counts["duplicate_observation"] += 1
                classified_facts.append({**fact, "gainKind": "duplicate_observation"})
            continue

        # Different value for same active (target, attribute)
        ex_inst = str((existing.get("observationScope") or {}).get("elementInstance") or "")
        inst_changed = bool(ex_inst and inc_inst and ex_inst != inc_inst)
        is_generic_tool_stream = target.startswith("tool:")
        if existing.get("pageVersion") != pv or mutated_page or wrote_state or page_version_changed or inst_changed or is_generic_tool_stream or role == "environment":
            existing.setdefault("history", []).append({
                "value": existing.get("value"),
                "valueHash": existing.get("valueHash"),
                "pageVersion": existing.get("pageVersion"),
                "status": "superseded",
            })
            if len(existing["history"]) > 8:
                existing["history"] = existing["history"][-8:]
            existing["value"] = fact.get("value")
            existing["valueHash"] = val_hash
            existing["pageVersion"] = pv
            existing["observationScope"] = obs_scope
            existing["observedAt"] = fact.get("observedAt") or now_ms
            existing["status"] = "active"
            if source not in existing.setdefault("sources", []):
                existing["sources"].append(source)
            if call_id and call_id not in existing.setdefault("evidenceRefs", []):
                existing["evidenceRefs"].append(call_id)
            counts["fact_changed"] += 1
            classified_facts.append({**fact, "gainKind": "fact_changed"})
        else:
            # Same instance, same semantic, contradictory value -> dispute!
            existing["status"] = "disputed"
            conflict_entry = {
                "id": f"conflict:{len(conflicts_list) + 1}:{key[:40]}",
                "target": target,
                "attribute": attr,
                "previousValue": existing.get("value"),
                "newValue": fact.get("value"),
                "sources": list(dict.fromkeys([*(existing.get("sources") or []), source])),
                "evidenceRefs": list(dict.fromkeys([*(existing.get("evidenceRefs") or []), *([call_id] if call_id else [])])),
                "pageVersion": pv,
                "resolved": False,
            }
            conflicts_list.append(conflict_entry)
            if len(conflicts_list) > 30:
                del conflicts_list[:-30]
            batch_conflicts.append(conflict_entry)
            counts["conflict"] += 1
            classified_facts.append({**fact, "gainKind": "conflict"})

    if len(ledger_map) > 300:
        keys_to_drop = list(ledger_map.keys())[:-300]
        for k in keys_to_drop:
            ledger_map.pop(k, None)

    ig_state["seenTargets"] = seen_targets[-80:]
    ig_state["totalFacts"] = sum(
        1 for e in ledger_map.values()
        if isinstance(e, dict) and e.get("status", "active") == "active"
    )
    ig_state["newFactsCount"] = int(ig_state.get("newFactsCount") or 0) + counts["new_fact"]
    ig_state["changedFactsCount"] = int(ig_state.get("changedFactsCount") or 0) + counts["fact_changed"]
    ig_state["corroborationCount"] = int(ig_state.get("corroborationCount") or 0) + counts["corroboration"]
    ig_state["conflictCount"] = int(ig_state.get("conflictCount") or 0) + counts["conflict"]
    ig_state["conflictResolvedCount"] = int(ig_state.get("conflictResolvedCount") or 0) + counts["conflict_resolved"]
    ig_state["duplicateCount"] = int(ig_state.get("duplicateCount") or 0) + counts["duplicate_observation"]
    ig_state["unknownCount"] = int(ig_state.get("unknownCount") or 0) + counts["unknown_result"]

    # 1. Trusted work_scope_advanced with high-water mark (only from tools declaring supportsExecutionProgress)
    work_scope_advanced = False
    valid_progress_signal_seen = False
    progress_by_scope = ig_state.setdefault("progressByScope", {})
    for sig in progress_signals or ():
        if not isinstance(sig, dict):
            continue
        scope = str(sig.get("scope") or "").strip()
        if not scope:
            continue
        valid_progress_signal_seen = True
        prev = progress_by_scope.get(scope) if isinstance(progress_by_scope.get(scope), dict) else {}
        proc = sig.get("processed")
        cur = sig.get("cursor")
        seen_cursors = list(prev.get("seenCursors") or [])
        advanced_this = False
        if isinstance(proc, (int, float)) and not isinstance(proc, bool):
            prev_proc = prev.get("processed")
            proc = max(proc, prev_proc or 0)
            advanced_this = proc > (prev_proc or 0)
        if isinstance(cur, str) and cur:
            if cur not in seen_cursors:
                # A changing cursor cannot override a stagnant processed count.
                if proc is None and prev.get("processed") is None:
                    advanced_this = True
                seen_cursors.append(cur)
                if len(seen_cursors) > 200:
                    seen_cursors = seen_cursors[-200:]
        if advanced_this:
            work_scope_advanced = True
        progress_by_scope[scope] = {
            **prev,
            **({"processed": proc} if proc is not None else {}),
            **({"total": sig.get("total")} if sig.get("total") is not None else {}),
            **({"cursor": cur} if cur is not None else {}),
            "seenCursors": seen_cursors,
        }
    explicit_progress_stalled = bool(valid_progress_signal_seen and not work_scope_advanced)

    # 2. Separate observation_changed vs verified_progress (four-state progress model)
    environment_changed = page_version_changed or url_changed
    non_error_unknown_count = sum(
        1 for f in classified_facts
        if isinstance(f, dict) and f.get("opaque") and f.get("attribute") != "error"
    )
    error_facts = [
        f for f in classified_facts
        if isinstance(f, dict) and f.get("attribute") == "error"
    ]
    observation_changed = (
        not is_passive_only
        and (
            counts["new_fact"] > 0
            or counts["fact_changed"] > 0
            or non_error_unknown_count > 0
            or environment_changed
            or bool(new_targets_in_batch)
        )
    )

    # State oscillation & identical-state detection (source-agnostic: catches A->B->A->B
    # and different tools producing the exact same objective state).
    state_sig_items = sorted(
        f"{f.get('targetId') or f.get('target')}:{f.get('attribute')}:{f.get('valueHash')}"
        for f in classified_facts
        if isinstance(f, dict) and not f.get("opaque")
    )
    batch_state_hash = _hash_value(state_sig_items) if state_sig_items else ""
    recent_hashes: list[str] = list(ig_state.get("recentStateHashes") or [])
    # Only flag identical/oscillating state when the batch contains no opaque new observation.
    is_oscillating = bool(
        not is_waiting
        and not is_passive_only
        and batch_state_hash
        and non_error_unknown_count == 0
        and batch_state_hash in recent_hashes
    )
    if batch_state_hash and not is_oscillating:
        recent_hashes.append(batch_state_hash)
        ig_state["recentStateHashes"] = recent_hashes[-16:]

    # Count each verified explicit requirement once, even across retries and restored runs.
    verified = {
        str(req["id"]) for req in run.get("taskRequirements") or []
        if isinstance(req, dict) and req.get("id") and req.get("status") == "fulfilled"
        and req.get("evidenceRefs") and not req.get("evidenceStale")
    }
    seen = set(ig_state.get("verifiedRequirements") or [])
    newly_verified_reqs = bool(verified - seen)
    if newly_verified_reqs:
        ig_state["verifiedRequirements"] = sorted(seen | verified)

    verified_progress = bool(
        newly_verified_reqs
        or counts["conflict_resolved"] > 0
        or work_scope_advanced
        or verified_deliverable
    )

    # Mixed-batch protection: if a batch yields substantive new observations alongside
    # a repeated read, do not classify the entire batch as repeated_result.
    has_substantive_new_observation = bool(
        counts["new_fact"] > 0
        or counts["fact_changed"] > 0
        or non_error_unknown_count > 0
        or environment_changed
        or (counts["corroboration"] > 0 and not is_oscillating)
    )

    repeated_result = bool(
        not is_waiting
        and not is_passive_only
        and not has_substantive_new_observation
        and (
            counts["duplicate_observation"] > 0
            or loop_signal in {"same_result_nudge", "replan", "loop_blocked"}
        )
    )

    # Repeated identical failure detection
    is_all_error_batch = bool(
        not is_waiting
        and not is_passive_only
        and not has_substantive_new_observation
        and (batch_failed or (error_facts and len(error_facts) == len(classified_facts)))
    )
    repeated_failure = False
    if is_all_error_batch:
        fail_sig = str(failure_signature or "").strip() or _hash_value(
            sorted(
                f"{f.get('source')}:{f.get('target')}:{f.get('valueHash')}:{f.get('value')}"
                for f in error_facts
            )
            or ["batch_failed"]
        )
        if fail_sig == ig_state.get("lastFailureSignature"):
            ig_state["consecutiveSameFailure"] = int(ig_state.get("consecutiveSameFailure") or 0) + 1
        else:
            ig_state["lastFailureSignature"] = fail_sig
            ig_state["consecutiveSameFailure"] = 1
        repeated_failure = int(ig_state["consecutiveSameFailure"]) >= 2
    elif not is_waiting and not is_passive_only:
        ig_state["lastFailureSignature"] = None
        ig_state["consecutiveSameFailure"] = 0

    # Strict four-state priority: waiting > advanced > stalled > unknown
    if is_waiting:
        progress = "waiting"
    elif verified_progress:
        progress = "advanced"
    elif repeated_result or repeated_failure or is_oscillating or explicit_progress_stalled:
        progress = "stalled"
    else:
        progress = "unknown"

    ig_state["lastProgress"] = progress
    ig_state["lastGoalAdvanced"] = progress == "advanced"
    ig_state["lastObservationChanged"] = observation_changed

    if progress == "stalled":
        ig_state["consecutiveNoGainRounds"] = int(ig_state.get("consecutiveNoGainRounds") or 0) + 1
        if repeated_result or is_oscillating:
            ig_state["repeatedExplorationCount"] = int(ig_state.get("repeatedExplorationCount") or 0) + 1
        dup_sources = sorted({
            str(f.get("source") or "")
            for f in classified_facts
            if isinstance(f, dict) and f.get("source")
        })
        if dup_sources:
            failed_strats: list[str] = list(ig_state.get("failedStrategies") or [])
            tag_prefix = "fail" if repeated_failure else "repeat"
            strat_tag = f"{tag_prefix}:{','.join(dup_sources)}"
            if strat_tag not in failed_strats:
                failed_strats.append(strat_tag)
            ig_state["failedStrategies"] = failed_strats[-12:]
    elif progress == "advanced":
        ig_state["consecutiveNoGainRounds"] = 0
        ig_state["strategySwitchCount"] = 0
    # progress in ("waiting", "unknown"): neither increment nor reset stagnation counter.

    # Lightweight observability counter for consecutive non-mutating batches.
    # Never triggers a hard stop on its own; convergence relies on objective stagnation
    # (`consecutiveNoGainRounds`) and execution budgets (`ExecutionLedger`).
    if progress == "advanced" or confirmed_write or user_clarified:
        reset_exploration_state(ig_state)
    elif progress == "waiting" or is_passive_only:
        pass  # Waiting pauses counting; passive note updates keep counter unchanged.
    elif progress == "unknown":
        ig_state["explorationRounds"] = int(ig_state.get("explorationRounds") or 0) + 1

    exploration_rounds = int(ig_state.get("explorationRounds") or 0)
    exploration_review_pending = False
    exploration_post_review_rounds = 0

    streak = int(ig_state.get("consecutiveNoGainRounds") or 0)
    if streak > int(ig_state.get("maxConsecutiveNoGainRounds") or 0):
        ig_state["maxConsecutiveNoGainRounds"] = streak

    # Trigger intervention ONLY when the current batch confirms objective stagnation.
    action: str | None = None
    if progress == "stalled":
        if streak >= 4:
            action = "force_convergence_eval"
        elif streak == 3:
            action = "switch_path"
        elif streak == 2:
            action = "reuse_evidence"
    ig_state["lastAction"] = action

    metrics = ensure_v3_metrics(run)
    metrics["consecutiveNoGainCount"] = streak
    metrics["maxConsecutiveNoGainCount"] = int(ig_state["maxConsecutiveNoGainRounds"])
    metrics["repeatedExplorationCount"] = int(ig_state["repeatedExplorationCount"])

    return {
        "counts": counts,
        "progress": progress,
        "progressKind": progress,
        "hasGain": progress == "advanced",
        "goalAdvanced": progress == "advanced",
        "observationChanged": observation_changed,
        "workScopeAdvanced": work_scope_advanced,
        "oscillating": is_oscillating,
        "repeatedResult": repeated_result,
        "repeatedFailure": repeated_failure,
        "explicitProgressStalled": explicit_progress_stalled,
        "consecutiveNoGainRounds": streak,
        "explorationRounds": exploration_rounds,
        "explorationReviewPending": exploration_review_pending,
        "explorationPostReviewRounds": exploration_post_review_rounds,
        "action": action,
        "conflicts": batch_conflicts,
        "invalidatedFacts": invalidated_count,
        "newTargets": new_targets_in_batch,
        "classifiedFacts": classified_facts,
    }


def build_no_gain_feedback(action: str | None, run: dict) -> str | None:
    """Return concise, domain-agnostic guidance for confirmed stagnation streaks (2 / 3 / 4)."""
    if not action:
        return None
    ig_state = run.get("infoGainState") if isinstance(run.get("infoGainState"), dict) else {}
    conv = run.get("convergenceState") if isinstance(run.get("convergenceState"), dict) else {}
    total_facts = int(ig_state.get("totalFacts") or 0)
    open_items = [str(x) for x in (conv.get("openItems") or []) if x][:4]
    failed_strats = [str(x) for x in (ig_state.get("failedStrategies") or []) if x][-3:]
    gap_hint = f"（未完成要求：{'；'.join(open_items)}）" if open_items else ""
    repeat_hint = f"（已确认重复/失败模式：{', '.join(failed_strats)}）" if failed_strats else ""
    if action == "reuse_evidence":
        return (
            f"[重复操作提示] 已连续 2 轮确认客观停滞（已有观察事实 {total_facts} 条）{repeat_hint}{gap_hint}。"
            "请复用已有证据，避免重复相同操作或相同参数，仅针对缺失信息采取新动作。"
        )
    if action == "switch_path":
        return (
            f"[路径调整建议] 已连续 3 轮确认客观停滞（已有观察事实 {total_facts} 条）{repeat_hint}{gap_hint}。"
            "建议调整执行路径、更换数据源/参数，或基于已有证据整理结论。"
        )
    if action == "force_convergence_eval":
        return (
            f"[收敛提示] 已连续 4 轮确认客观停滞{repeat_hint}{gap_hint}，运行时已结束无效循环；"
            "请基于已证实证据输出结论，并明确列出任何未确认缺口。"
        )
    return None
