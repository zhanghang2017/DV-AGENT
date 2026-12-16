"""Workspace, artifact, document, and skill capability tools."""

from __future__ import annotations

import asyncio
import base64

from . import deliverables
from .doc_tools import read_document, write_document_bytes
from .errors import AppError
from .compact import has_active_skill_read
from .skills import read_skill
from .tool_registry import NormalizedToolOutcome, activate_skill_tools


def register_workspace_tools(registry, session, run: dict, host, config) -> None:
    """Register artifact, document, workspace execution, and skill reading tools."""

    def artifact_payload(**fields):
        return {"runId": run["runId"], "scoped": "deliverables" in run, **fields}

    def is_internal_artifact(meta):
        if not isinstance(meta, dict):
            return True
        raw_name = meta.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return True
        parts = [p for p in raw_name.replace("\\", "/").lstrip("/").split("/") if p]
        return any(p.startswith(".") or p in {"__pycache__", "node_modules"} for p in parts)

    async def record_artifact(meta):
        if isinstance(meta, dict) and not is_internal_artifact(meta):
            if "deliverables" not in run:
                run["artifacts"] = [a for a in run.get("artifacts", []) if a.get("name") != meta.get("name")] + [meta]
                await session.checkpoint()
            ledger = getattr(session, "execution", None)
            if ledger is not None and hasattr(ledger, "mark_artifact_written"):
                ledger.mark_artifact_written()
        return meta

    async def submit_artifact(args):
        item = next((item for item in run.get("deliverables", []) if item["id"] == args.get("id")), None)
        name = args.get("name")
        if not item or not isinstance(name, str) or not name.strip():
            raise AppError("请提供已登记的交付项 ID 和文件相对路径", "INVALID_ARGUMENT")
        receipts = run.setdefault("deliveryReceipts", {})
        prior = receipts.get(item["id"])
        if any(
            other["sourceName"].casefold() == name.strip().replace("\\", "/").casefold()
            for key, other in receipts.items()
            if key != item["id"]
        ):
            raise AppError("该文件已绑定其他交付项", "INVALID_ARGUMENT")
        receipt = await host(
            "artifact.submit",
            artifact_payload(name=name, filename=item.get("filename"), extension=item.get("extension"), prior=prior),
        )
        if not isinstance(receipt, dict) or not receipt.get("digest") or not receipt.get("previewUrl"):
            raise AppError("宿主未返回有效交付回执", "INVALID_STATE")
        if any(other["id"] == receipt["id"] for key, other in receipts.items() if key != item["id"]):
            raise AppError("该文件已绑定其他交付项", "INVALID_ARGUMENT")
        receipts[item["id"]] = receipt
        run["artifacts"] = list(receipts.values())
        run["deliverySummary"] = deliverables.summary(run)
        ledger = getattr(session, "execution", None)
        if ledger is not None and hasattr(ledger, "mark_artifact_written"):
            ledger.mark_artifact_written()
        await session.checkpoint()
        return receipt

    async def write_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("content"), str):
            raise AppError("artifact_write 需要 name 与 content 字符串参数", "INVALID_ARGUMENT")
        encoding = args.get("encoding", "utf8")
        if encoding not in ("utf8", "base64"):
            raise AppError("encoding 仅支持 utf8 或 base64", "INVALID_ARGUMENT")
        meta = await host("artifact.write", artifact_payload(name=args["name"], content=args["content"], encoding=encoding))
        return await record_artifact(meta)

    async def edit_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("edits"), list):
            raise AppError("artifact_edit 需要 name 字符串与 edits 数组参数", "INVALID_ARGUMENT")
        meta = await host("artifact.edit", artifact_payload(name=args["name"], edits=args["edits"]))
        return await record_artifact(meta)

    async def read_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str):
            raise AppError("artifact_read 需要 name 字符串参数", "INVALID_ARGUMENT")
        return await host(
            "artifact.read",
            {
                **artifact_payload(),
                "name": args["name"],
                "offset": args.get("offset", 0),
                "limit": args.get("limit", 8000),
            },
        )

    async def list_artifacts(_args):
        return await host("artifact.list", artifact_payload())

    async def read_doc(args):
        if not isinstance(args, dict):
            raise AppError("doc_read 参数必须为对象", "INVALID_ARGUMENT")
        resolved = await host(
            "doc.resolve",
            {**artifact_payload(), "artifactName": args.get("artifactName"), "path": args.get("path")},
        )
        file_path = resolved["path"] if isinstance(resolved, dict) else None
        if not isinstance(file_path, str) or not file_path:
            raise AppError("未能解析文档路径", "FILE_NOT_FOUND")
        return await asyncio.to_thread(
            read_document,
            file_path,
            page_start=args.get("pageStart", 1),
            max_pages=args.get("maxPages", 20),
            sheet=args.get("sheet"),
            max_rows=args.get("maxRows", 200),
        )

    async def write_doc(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("content"), dict):
            raise AppError("doc_write 需要 name 字符串与结构化 content 对象", "INVALID_ARGUMENT")
        name = args["name"].strip()
        fmt = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        raw_bytes = await asyncio.to_thread(write_document_bytes, fmt, args["content"])
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        meta = await host(
            "artifact.write",
            {**artifact_payload(), "name": name, "content": encoded, "encoding": "base64"},
        )
        return await record_artifact(meta)

    async def exec_workspace(args):
        if isinstance(args, dict) and ("command" in args or "cwd" in args):
            raise AppError("workspace_exec 已改用 code、inputs 和 outputs 在离线 Python 沙箱中运行", "WORKSPACE_CONTRACT_CHANGED")
        if not isinstance(args, dict) or not isinstance(args.get("code"), str) or not args["code"].strip():
            raise AppError("workspace_exec 需要非空 Python code", "INVALID_ARGUMENT")
        payload = artifact_payload(**{k: args[k] for k in ("code", "inputs", "outputs", "timeoutMs") if k in args})
        ledger = getattr(session, "execution", None)
        if ledger and ledger.limits["maxActiveMs"]:
            remaining = int(ledger.limits["maxActiveMs"] * 0.95) - ledger.active_ms()
            if remaining < 1000:
                raise AppError("剩余执行时间不足以启动分析", "TOOL_BUDGET")
            if isinstance(payload.get("timeoutMs", 30000), int):
                payload["timeoutMs"] = min(payload.get("timeoutMs", 30000), remaining)
        result = await host("workspace.exec", payload, timeout=0)
        for artifact in result.get("artifacts", []):
            await record_artifact(artifact)
        return result

    async def skill(args):
        enabled_skills = [item for item in config.settings["skills"] if item.get("enabled")]
        skill_ref = str(args.get("id") or "").strip()
        if not skill_ref:
            if len(enabled_skills) == 1:
                selected = enabled_skills[0]
            else:
                available = ", ".join(f"{item.get('name', '')}({item['id']})" for item in enabled_skills[:10])
                hint = f"；当前已启用技能: {available}" if available else "；当前没有已启用技能"
                raise AppError(f"缺少必填参数 id{hint}")
        else:
            selected = next((item for item in enabled_skills if item["id"] == skill_ref), None)
            if not selected:
                ref_lower = skill_ref.lower()
                name_matches = [item for item in enabled_skills if str(item.get("name") or "").strip().lower() == ref_lower]
                if len(name_matches) == 1:
                    selected = name_matches[0]
                elif len(name_matches) > 1:
                    choices = ", ".join(f"{item.get('name', '')}({item['id']})" for item in name_matches[:10])
                    raise AppError(f"技能名称存在歧义: {skill_ref}；请改用具体 id: {choices}")
                else:
                    available = ", ".join(f"{item.get('name', '')}({item['id']})" for item in enabled_skills[:10])
                    hint = f"；当前已启用技能: {available}" if available else ""
                    raise AppError(f"技能不存在或已停用: {skill_ref}{hint}")
        context = getattr(session, "context", None)
        allowed = getattr(context, "active_tool_filter", None)
        if "files" in args:
            files_arg = args["files"]
            if "file" in args or not isinstance(files_arg, list) or not 1 <= len(files_arg) <= 10:
                raise AppError("files 需要 1–10 个文件，且不能与 file 同时传入", "INVALID_TOOL_ARGS")
            if not all(isinstance(f, str) and f.strip() for f in files_arg):
                raise AppError("files 每项都需要非空文件路径", "INVALID_TOOL_ARGS")
            results = {}
            for rel_path in dict.fromkeys(f.strip() for f in files_arg):
                if context and any(has_active_skill_read(context.chat, ref, rel_path) for ref in {skill_ref, selected["id"]}):
                    results[rel_path] = {"deduplicated": True}
                    continue
                try:
                    results[rel_path] = await asyncio.to_thread(read_skill, selected["directory"], rel_path)
                except AppError as err:
                    results[rel_path] = {"error": str(err)}
            activate_skill_tools(run, registry, results.get("SKILL.md"), allowed)
            return {"id": selected["id"], "files": results}
        target_file = args.get("file", "SKILL.md")
        content = await asyncio.to_thread(read_skill, selected["directory"], target_file)
        if str(target_file or "SKILL.md") == "SKILL.md":
            activate_skill_tools(run, registry, content, allowed)
        return content

    workspace_exec_schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python 源码。预装 pandas、openpyxl 和 matplotlib。"},
            "inputs": {
                "type": "array",
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "required": ["name"],
                    "additionalProperties": False,
                    "properties": {
                        "artifact": {"type": "string", "description": "当前会话产物名，与 attachmentId 二选一"},
                        "attachmentId": {"type": "string", "description": "当前会话附件 ID"},
                        "name": {"type": "string", "description": "复制到只读 /inputs 下的相对文件名"},
                    },
                },
            },
            "outputs": {"type": "array", "maxItems": 8, "items": {"type": "string", "description": "成功后从 /work 导出的相对文件名"}},
            "timeoutMs": {"type": "integer", "minimum": 1000, "maximum": 120000},
        },
        "required": ["code"],
        "additionalProperties": False,
    }
    doc_read_schema = {
        "type": "object",
        "properties": {
            "artifactName": {"type": "string", "description": "当前会话产物目录中的文档名（与 path 二选一）"},
            "path": {"type": "string", "description": "本地文档绝对路径（需授权，与 artifactName 二选一）"},
            "pageStart": {"type": "integer", "minimum": 1, "description": "PDF/PPT 起始页码，默认 1"},
            "maxPages": {"type": "integer", "minimum": 1, "maximum": 50, "description": "最多读取页数，默认 20"},
            "sheet": {"type": "string", "description": "Excel 工作表名称（不传则读取首个）"},
            "maxRows": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Excel 最多读取行数，默认 200"},
        },
        "additionalProperties": False,
    }
    doc_write_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "输出文件名，后缀须为 .docx、.xlsx、.pptx 或 .pdf"},
            "content": {
                "type": "object",
                "description": "结构化文档内容：docx/pdf 支持 {title, sections:[{heading, paragraphs, table}], paragraphs}；xlsx 支持 {sheets:[{name, rows}]}；pptx 支持 {slides:[{title, bullets, notes}]}",
            },
        },
        "required": ["name", "content"],
        "additionalProperties": False,
    }
    artifact_write_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "工作区内的相对文件路径（如 subdir/file.txt）"},
            "content": {"type": "string", "description": "文件内容（utf8 文本或 base64）"},
            "encoding": {"type": "string", "enum": ["utf8", "base64"], "description": "内容编码，默认 utf8"},
        },
        "required": ["name", "content"],
        "additionalProperties": False,
    }
    artifact_edit_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "已有的相对文件路径（如 subdir/file.txt）"},
            "edits": {
                "type": "array",
                "minItems": 1,
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "原文中精确且唯一匹配的文本片段"},
                        "replacement": {"type": "string", "description": "替换后的文本"},
                    },
                    "required": ["target", "replacement"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["name", "edits"],
        "additionalProperties": False,
    }
    artifact_read_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "产物文件名"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 24000},
        },
        "required": ["name"],
        "additionalProperties": False,
    }
    skill_read_schema = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "技能 ID 或唯一技能名称（如 skill-dataview）"},
            "file": {"type": "string"},
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 10,
                "description": "批量读取技能目录内的多个文本资源路径（最多 10 个），减少轮次",
            },
        },
        "required": ["id"],
        "additionalProperties": False,
    }

    def _workspace_pre_dispatch(*, run, chat, args, **_kw):
        if isinstance(args, dict) and "command" in args:
            deliverables.check_workspace_retry(chat["traces"], run["runId"], args)

    def _workspace_normalize_result(_tool_name, result):
        if isinstance(result, dict) and (result.get("ok") is False or result.get("timedOut") is True):
            timed_out = result.get("timedOut") is True
            if timed_out:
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
            return NormalizedToolOutcome(
                status="failed",
                effect_certainty="not_applied",
                reported_error=True,
                error_message=f"workspace_exec 执行失败（退出码 {result.get('exitCode')}）",
                result=result,
            )
        return NormalizedToolOutcome(status="succeeded", effect_certainty="certain", reported_error=False, result=result)

    for name, handler, description, parameters in (
        ("artifact_write", write_artifact, "向当前会话受控工作区写入文本文件（支持 utf8/base64）；临时脚本请放 .scratch/ 子目录", artifact_write_schema),
        ("artifact_edit", edit_artifact, "对已有文本文件执行精确局部字符串替换，无需全量重写", artifact_edit_schema),
        ("artifact_submit", submit_artifact, "将本轮产物目录中的文件提交给已登记的交付项，返回宿主核验回执。name 为工具输出文件的相对路径。", {"type": "object", "required": ["id", "name"], "additionalProperties": False, "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}),
        ("artifact_read", read_artifact, "分段读取当前会话工作区中的文本文件", artifact_read_schema),
        ("artifact_list", list_artifacts, "列出当前会话工作区中已写入的文件", {"type": "object", "properties": {}, "additionalProperties": False}),
        ("doc_read", read_doc, "结构化读取 PDF、Word(.docx)、Excel(.xlsx) 或 PPT(.pptx) 文档内容", doc_read_schema),
        ("doc_write", write_doc, "生成结构化 Word(.docx)、Excel(.xlsx)、PPT(.pptx) 或 PDF(.pdf) 文档并写入受控产物目录", doc_write_schema),
        ("workspace_exec", exec_workspace, "在按需启用的 Modal 沙箱运行 Python。适用于清洗已取得的数据、计算指标及生成图表或文件。返回 stdout、stderr 和声明的输出产物。", workspace_exec_schema),
        ("skill_read", skill, "按需读取已启用技能的 SKILL.md 或目录内文本资源", skill_read_schema),
    ):
        extra = {}
        if name == "workspace_exec":
            extra["pre_dispatch"] = _workspace_pre_dispatch
            extra["normalize_result"] = _workspace_normalize_result
        elif name == "artifact_submit":
            extra["visibility_check"] = lambda r: bool(r.get("deliverables"))
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler, **extra)
