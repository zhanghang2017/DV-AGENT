"""Workspace, artifact, document, and skill capability tools."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re

from . import deliverables
from .doc_tools import _iter_section_images, read_document, write_document_bytes
from .errors import AppError
from .compact import has_active_skill_read
from .skills import read_skill
from .tool_registry import NormalizedToolOutcome, activate_skill_tools

logger = logging.getLogger(__name__)

_DOC_FORMAT_KEYWORDS = {
    "docx": ("docx", "word文档", "word 文档", "word"),
    "xlsx": ("xlsx", "excel", "电子表格"),
    "pptx": ("pptx", "powerpoint", "ppt", "演示文稿"),
    "pdf": ("pdf",),
}
_EXPLICIT_DOC_FILE_RE = re.compile(r"([A-Za-z0-9_.\-\u4e00-\u9fff]+\.(?:docx|xlsx|pptx|pdf))", re.IGNORECASE)


async def refresh_artifacts_index(run: dict, host) -> dict | None:
    """Refresh visible workspace artifact index (max 10 names) without failing writes on list errors."""
    if not callable(host):
        return run.get("_artifactsIndex")
    try:
        res = await host("artifact.list", {"runId": run["runId"], "scoped": "deliverables" in run})
        raw_items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
        names: list[str] = []
        for item in raw_items or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
            elif isinstance(item, str) and item:
                names.append(item)
        index = {
            "names": names[:10],
            "total": len(names),
            "truncated": len(names) > 10,
        }
        run["_artifactsIndex"] = index
        run["_artifactsIndexLoaded"] = True
        return index
    except Exception as err:
        logger.warning("artifact.list index refresh failed: %s", err)
        return run.get("_artifactsIndex")


def _detect_formats_in_text(text: str) -> set[str]:
    lowered = text.lower()
    matched: set[str] = set()
    for fmt, keywords in _DOC_FORMAT_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            matched.add(fmt)
    return matched


def _collect_ask_user_answer_text(ans: dict) -> str:
    """Collect selected labels, IDs, and custom text across single- and multi-question ask_user payloads."""
    parts: list[str] = []

    def append_item(item: dict) -> None:
        custom = item.get("customText")
        if isinstance(custom, str) and custom.strip():
            parts.append(custom.strip())
        for key in ("selectedLabels", "selectedIds"):
            vals = item.get(key)
            if isinstance(vals, list):
                parts.extend(str(x) for x in vals if x is not None)

    append_item(ans)
    nested = ans.get("answers")
    if isinstance(nested, list):
        for item in nested:
            if isinstance(item, dict):
                append_item(item)
    return " ".join(parts)


def _authorize_doc_write(run: dict, session, name: str, fmt: str) -> None:
    if fmt not in ("docx", "xlsx", "pptx", "pdf"):
        return  # Let write_document_bytes raise its normal format error
    target_ext = f".{fmt}"
    norm_name = name.strip().replace("\\", "/").lstrip("/").casefold()
    plan = run.get("plan") or {}
    delivs = run.get("deliverables") or []

    # 1. Human-confirmed plan deliverables
    if plan.get("status") == "approved" and plan.get("approvalSource") == "user" and delivs:
        doc_delivs = [
            d for d in delivs
            if isinstance(d, dict) and (
                str(d.get("extension") or "").strip().lower().lstrip(".") in ("docx", "xlsx", "pptx", "pdf")
                or any(str(d.get("filename") or d.get("path") or "").strip().lower().endswith(f".{ext}") for ext in ("docx", "xlsx", "pptx", "pdf"))
            )
        ]
        if doc_delivs:
            for d in doc_delivs:
                d_ext = str(d.get("extension") or "").strip().lower().lstrip(".")
                d_file = str(d.get("filename") or d.get("path") or "").strip().replace("\\", "/").lstrip("/").casefold()
                if d_file and d_file.endswith(target_ext) and (d_file == norm_name or d_file.rsplit("/", 1)[-1] == norm_name.rsplit("/", 1)[-1]):
                    return
                if not d_file and d_ext == fmt:
                    return
            raise AppError(
                f"已人工确认的交付项格式或文件名与 {name} 不匹配，禁止越权写入；如需变更格式请先通过 ask_user 确认",
                "DOC_WRITE_NOT_AUTHORIZED",
            )

    # 2. Structured ask_user confirmation in this run
    chat = getattr(getattr(session, "context", None), "chat", None)
    msgs = chat.get("messages") if isinstance(chat, dict) else []
    run_id = run.get("runId")
    start_idx = run.get("messageStartIndex") if isinstance(run.get("messageStartIndex"), int) else 0
    for msg in msgs[start_idx:]:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and '"answered": true' in msg["content"]:
            try:
                ans = json.loads(msg["content"])
            except Exception:
                ans = None
            if isinstance(ans, dict) and ans.get("answered"):
                joined = _collect_ask_user_answer_text(ans)
                ans_fmts = _detect_formats_in_text(joined)
                if fmt in ans_fmts:
                    return
                if ans_fmts:
                    raise AppError(
                        f"用户已结构化确认的文档格式（{', '.join(sorted(ans_fmts))}）与 {name} 不匹配",
                        "DOC_WRITE_NOT_AUTHORIZED",
                    )

    # 3. Explicit filename or unambiguous format in current user prompt
    user_texts = [
        str(m.get("content") or "")
        for m in msgs[start_idx:]
        if m.get("role") == "user" and (not run_id or not m.get("runId") or m.get("runId") == run_id)
    ]
    if user_texts:
        combined = "\n".join(user_texts)
        explicit_files = _EXPLICIT_DOC_FILE_RE.findall(combined)
        if explicit_files:
            for ef in explicit_files:
                ef_norm = ef.strip().casefold()
                if ef_norm.endswith(target_ext) and (ef_norm == norm_name or ef_norm == norm_name.rsplit("/", 1)[-1]):
                    return
            raise AppError(
                f"用户已指定目标文档文件名（{', '.join(explicit_files)}），与 {name} 不匹配",
                "DOC_WRITE_NOT_AUTHORIZED",
            )
        prompt_fmts = _detect_formats_in_text(combined)
        if fmt in prompt_fmts:
            return
        if prompt_fmts:
            raise AppError(
                f"当前用户请求明确要求导出 {', '.join(sorted(prompt_fmts))}，与 {name} 不匹配",
                "DOC_WRITE_NOT_AUTHORIZED",
            )

    raise AppError(
        "doc_write 需要用户已确认的交付项、ask_user 结构化确认，或用户请求中明确的文档格式/文件名；请先调用 ask_user 确认具体交付项",
        "DOC_WRITE_NOT_AUTHORIZED",
    )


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

    async def record_artifact(meta, *, mark_written: bool = True):
        if isinstance(meta, dict) and not is_internal_artifact(meta):
            if "deliverables" not in run:
                run["artifacts"] = [a for a in run.get("artifacts", []) if a.get("name") != meta.get("name")] + [meta]
                await session.checkpoint()
            if mark_written:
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
        await refresh_artifacts_index(run, host)
        await session.checkpoint()
        return receipt

    async def write_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("content"), str):
            raise AppError("artifact_write 需要 name 与 content 字符串参数", "INVALID_ARGUMENT")
        encoding = args.get("encoding", "utf8")
        if encoding not in ("utf8", "base64"):
            raise AppError("encoding 仅支持 utf8 或 base64", "INVALID_ARGUMENT")
        meta = await host("artifact.write", artifact_payload(name=args["name"], content=args["content"], encoding=encoding))
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        if isinstance(recorded, dict):
            receipt = {**recorded, "verifiedWrite": True}
            if encoding == "utf8":
                receipt["lineCount"] = args["content"].count("\n") + 1
                receipt["headPreview"] = "\n".join(args["content"].splitlines()[:3])[:200]
            return receipt
        return recorded

    async def edit_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("edits"), list):
            raise AppError("artifact_edit 需要 name 字符串与 edits 数组参数", "INVALID_ARGUMENT")
        meta = await host("artifact.edit", artifact_payload(name=args["name"], edits=args["edits"]))
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        if isinstance(recorded, dict):
            return {**recorded, "verifiedWrite": True, "editsApplied": len(args["edits"])}
        return recorded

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
        _authorize_doc_write(run, session, name, fmt)
        image_cache: dict[str, bytes] = {}
        content = args["content"]
        containers = [content, *(s for s in (content.get("sections") or []) if isinstance(s, dict))]
        for container in containers:
            for img in _iter_section_images(container):
                art = img["artifact"]
                if art in image_cache:
                    continue
                resolved = await host("doc.resolve", {**artifact_payload(), "artifactName": art})
                file_path = resolved["path"] if isinstance(resolved, dict) else None
                if not isinstance(file_path, str) or not file_path:
                    raise AppError(f"无法读取工作区图片 {art}", "FILE_NOT_FOUND")
                from pathlib import Path
                image_cache[art] = Path(file_path).read_bytes()
        raw_bytes = await asyncio.to_thread(write_document_bytes, fmt, content, image_resolver=image_cache.get)
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        meta = await host(
            "artifact.write",
            {**artifact_payload(), "name": name, "content": encoded, "encoding": "base64"},
        )
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        return recorded

    async def exec_workspace(args):
        if isinstance(args, dict) and ("command" in args or "cwd" in args):
            raise AppError("workspace_exec 已改用 code、inputs 和 outputs 在离线 Python 沙箱中运行", "WORKSPACE_CONTRACT_CHANGED")
        if not isinstance(args, dict) or not isinstance(args.get("code"), str) or not args["code"].strip():
            raise AppError("workspace_exec 需要非空 Python code", "INVALID_ARGUMENT")
        payload = artifact_payload(**{k: args[k] for k in ("code", "inputs", "outputs", "packages", "timeoutMs") if k in args})
        ledger = getattr(session, "execution", None)
        if ledger and ledger.limits["maxActiveMs"]:
            remaining = int(ledger.limits["maxActiveMs"] * 0.95) - ledger.active_ms()
            if remaining < 1000:
                raise AppError("剩余执行时间不足以启动分析", "TOOL_BUDGET")
            if isinstance(payload.get("timeoutMs", 30000), int):
                payload["timeoutMs"] = min(payload.get("timeoutMs", 30000), remaining)
        result = await host("workspace.exec", payload, timeout=0)
        for artifact in result.get("artifacts", []):
            await record_artifact(artifact, mark_written=False)
        if result.get("artifacts"):
            await refresh_artifacts_index(run, host)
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
            "code": {"type": "string", "description": "Python 源码。预装 numpy、pandas、openpyxl、xlrd、tabulate、matplotlib、seaborn、pillow、pymupdf、pdfplumber、python-docx、python-pptx、reportlab、beautifulsoup4、lxml、pyyaml、pydantic、scipy、scikit-learn 及中文字体 fonts-noto-cjk。"},
            "packages": {
                "type": "array",
                "maxItems": 8,
                "items": {"type": "string", "description": "仅在预装包不满足时按需临时安装的额外 PyPI 包名（可选 ==version）"},
            },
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
                "description": "结构化文档内容：docx/pdf 支持 {title, sections:[{heading, paragraphs, images:[{artifact, caption, widthInches}], table}], paragraphs, images}；xlsx 支持 {sheets:[{name, rows}]}；pptx 支持 {slides:[{title, bullets, notes}]}",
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
            "id": {"type": "string", "description": "已启用技能的 ID 或唯一技能名称"},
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
        ("artifact_write", write_artifact, "向当前会话受控工作区写入文本文件（支持 utf8/base64）并返回已核实的写入回执（含 sizeBytes、lineCount、headPreview），写入后无需再调用 artifact_read 自证；临时脚本请放 .scratch/ 子目录", artifact_write_schema),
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
