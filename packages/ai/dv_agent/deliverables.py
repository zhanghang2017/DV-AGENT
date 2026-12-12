"""Run-scoped file requirements and completion checks."""

import re

from .errors import AppError

SCHEMA = {
    "type": "array", "maxItems": 20,
    "items": {
        "type": "object", "required": ["id", "requirement", "required"], "additionalProperties": False,
        "properties": {
            "id": {"type": "string"},
            "requirement": {"type": "string", "description": "用户要求交付的文件内容或用途"},
            "required": {"type": "boolean"},
            "filename": {"type": "string", "description": "仅在用户指定文件名时填写"},
            "extension": {"type": "string", "description": "仅在用户指定格式时填写文件后缀（含点）"},
        },
    },
}


def validate(items):
    if not isinstance(items, list) or len(items) > 20:
        raise AppError("deliverables 必须是最多 20 项的数组", "INVALID_ARGUMENT")
    result = []
    ids = set()
    for item in items:
        if not isinstance(item, dict):
            raise AppError("交付项必须是对象", "INVALID_ARGUMENT")
        key, requirement = item.get("id"), item.get("requirement")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) or key in ids:
            raise AppError("交付项需要唯一且有效的 ID", "INVALID_ARGUMENT")
        if not isinstance(requirement, str) or not requirement.strip() or len(requirement) > 500:
            raise AppError("请提供 1 到 500 字的交付要求", "INVALID_ARGUMENT")
        if type(item.get("required")) is not bool:
            raise AppError("交付项缺少 required 布尔值", "INVALID_ARGUMENT")
        entry = {"id": key, "requirement": requirement.strip(), "required": item["required"]}
        if "filename" in item:
            name = item["filename"]
            if not isinstance(name, str) or not name.strip() or len(name) > 150 or "\\" in name or "/" in name:
                raise AppError("filename 必须是文件名", "INVALID_ARGUMENT")
            entry["filename"] = name.strip()
        if "extension" in item:
            ext = item["extension"]
            if not isinstance(ext, str) or not re.fullmatch(r"\.[\w.-]{1,30}", ext):
                raise AppError("extension 必须是含点的文件后缀", "INVALID_ARGUMENT")
            entry["extension"] = ext.casefold()
        ids.add(key)
        result.append(entry)
    return result


def apply(run, items, *, require_clarification=False):
    previous = {item["id"]: item for item in run.get("deliverables", [])}
    revised = {item["id"]: item for item in items}
    clarification = run.get("askUserCount", 0)
    if require_clarification and clarification <= run.get("deliveryClarification", 0) and any(
        item["required"] and revised.get(key) != item for key, item in previous.items()
    ):
        raise AppError("请先确认用户修改了必选交付要求", "INVALID_STATE")
    receipts = run.get("deliveryReceipts", {})
    if not items and "deliverables" not in run:
        return
    run["deliverables"] = items
    run["deliveryClarification"] = clarification
    run["deliveryReceipts"] = {
        item["id"]: receipts[item["id"]]
        for item in items if item["id"] in receipts and previous.get(item["id"]) == item
    }
    run["artifacts"] = list(run["deliveryReceipts"].values())
    run["deliverySummary"] = summary(run)


def snapshot(run):
    receipts = run.get("deliveryReceipts", {})
    return [{**item, "submitted": item["id"] in receipts} for item in run["deliverables"]]


def summary(run):
    if not run.get("deliverables"):
        return None
    receipts = run.get("deliveryReceipts", {})
    missing = [item["requirement"] for item in run["deliverables"] if item["required"] and item["id"] not in receipts]
    return {"published": len(receipts), "missing": missing}


def check_workspace_retry(traces, run_id, args):
    command = str(args.get("command") or "").strip()
    cwd = str(args.get("cwd") or "").strip()
    cwd = "" if cwd in ("artifacts", ".") else cwd
    check_after = -1
    for index, trace in enumerate(traces):
        previous = trace.get("arguments") or {}
        if trace.get("runId") != run_id or trace.get("name") != "workspace_exec" or trace.get("resultState") != "unknown":
            continue
        previous_cwd = str(previous.get("cwd") or "").strip()
        previous_cwd = "" if previous_cwd in ("artifacts", ".") else previous_cwd
        if command == str(previous.get("command") or "").strip() and cwd == previous_cwd:
            check_after = index
    if check_after == -1:
        return
    references = args.get("recoveryReferences")
    if not isinstance(references, list) or not any(
        trace.get("runId") == run_id and trace.get("verifiedRead") and trace["id"] in references
        for trace in traces[check_after + 1:]
    ):
        raise AppError("该命令已超时且结果未知。重试前请核实目标状态，并通过 recoveryReferences 引用本轮后续成功的只读调用。", "TOOL_RECOVERY_REQUIRED")
