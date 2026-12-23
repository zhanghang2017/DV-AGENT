"""Workspace, artifact, document, and skill capability tools."""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
import re

from . import deliverables
from .artifact_receipts import restore_image_reference
from .doc_tools import _iter_section_images
from .errors import AppError
from .compact import has_active_skill_read
from .skills import read_skill
from .tool_registry import ExecutionPolicy, activate_skill_tools, default_workspace_normalize_result

logger = logging.getLogger(__name__)

_DOC_FORMATS = {
    "docx": r"(?<![a-z0-9_-])(?:docx|word)(?![a-z0-9_-])",
    "xlsx": r"(?<![a-z0-9_-])(?:xlsx|excel)(?![a-z0-9_-])|电子表格",
    "pptx": r"(?<![a-z0-9_-])(?:pptx|powerpoint|ppt)(?![a-z0-9_-])|演示文稿",
    "pdf": r"(?<![a-z0-9_-])pdf(?![a-z0-9_-])",
}
_WRITE_VERB = re.compile(r"生成|导出|输出|制作|创建|写入|撰写|写一份|写一个|写成|做一份|做一个|做一张|做个|做成|整理成|给我一份|给我一个|另存为|保存为|保存成|修改|编辑|更新|转换为|转成|\b(?:generate|export|create|write|save(?:\s+as)?|edit|modify|update|produce|convert\s+to)\b", re.I)
_NEGATION = re.compile(r"不要|不用|无需|不必|禁止|不需要|不想|\b(?:don't|do not|never|without|no need to)\b", re.I)
_READ_VERB = re.compile(r"(?:并|再|然后|同时)(?:读取|阅读|分析|查看|打开|总结|提取)|\b(?:and|then)\s+(?:read|analyze|analyse|inspect|open|summarize|extract)\b", re.I)
_FILE = re.compile(r"[\w.()（）-]+(?: [\w.()（）-]+)*\.(?:docx|xlsx|pptx|pdf)(?![\w.])", re.I)
_NAMING = re.compile(r"命名为|文件名为|文件名[：:]|名为|\b(?:named|called)\b", re.I)


def _requested_document_targets(text: str) -> list[dict]:
    """Recognize explicit output targets conservatively; ambiguous requests require confirmation."""
    targets = []
    writing = False
    for clause in re.split(r"[，。；！？,;!?\n]|\.(?=\s|$)", text):
        if _NEGATION.search(clause) or re.search(r"如何|怎么|\bhow to\b", clause, re.I):
            writing = False
            continue
        verb = _WRITE_VERB.search(clause)
        naming = _NAMING.search(clause)
        format_spec = re.search(r"格式(?:为|是|[：:])|\bformat(?: is|:)", clause, re.I)
        spec = verb or naming or format_spec
        if not spec or (not verb and not writing):
            writing = False
            continue
        writing = True
        tail = clause[spec.end():].strip()
        tail = _READ_VERB.split(tail, maxsplit=1)[0]
        # Destination specifiers separate the output from source document mentions.
        tail = re.split(r"(?:转换为|转成|另存为|保存为|导出为|输出为|(?:为|成)(?=\s*(?:PDF|Word|Excel|PPT|docx|xlsx|pptx|电子表格|演示文稿))|\b(?:into|as|to)\b)", tail, flags=re.I)[-1].strip()
        # Input/source qualifiers can mention a format without requesting that output.
        tail = re.sub(r"(?:基于|根据|关于|使用|来自|参考|\bbased on\b|\busing\b|\babout\b|\bfrom\b|\bshowing\b)\s*[^，。；,;]*?(?:的|\b(?:in|as)\b|$)", "", tail, flags=re.I)
        filename_clause = _NAMING.split(tail)[-1]
        files = []
        for match in _FILE.finditer(filename_clause):
            filename = re.sub(r"^(?:一个|一份|一张|以及|和|及|为|成|a |an |the |and )", "", match.group(), flags=re.I).strip()
            fmt = filename.rsplit(".", 1)[-1].casefold()
            if naming or _NAMING.search(tail):
                targets = [target for target in targets if target["format"] != fmt or target.get("filename")]
            files.append(filename)
            targets.append({"format": fmt, "filename": filename})
        for fmt, pattern in _DOC_FORMATS.items():
            direct_format = re.search(
                rf"^(?:(?:为|成|一个|一份|一张|a |an |the |new )\s*)*(?:{pattern})"
                rf"|(?:{pattern})\s*(?:格式|文件|文档|表格|报告|演示文稿|format|file|document|spreadsheet|report|presentation)"
                rf"|(?:[（(]|格式为|\bin\s+|和\s*|及\s*|\band\s+)(?:{pattern})",
                tail, re.I,
            )
            if direct_format and not any(f.casefold().endswith(f".{fmt}") for f in files):
                targets.append({"format": fmt})
    return targets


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


def _authorize_doc_write(run: dict, session, name: str, fmt: str) -> None:
    if fmt not in _DOC_FORMATS:
        return  # Let write_document_bytes raise its normal format error
    norm_name = name.strip().replace("\\", "/").casefold()
    plan = run.get("plan") or {}
    # A structured confirmation explicitly grants its displayed target, including automatic naming.
    for target in run.get("confirmedDocumentTargets") or []:
        filename = target.get("filename")
        if target.get("format") == fmt and (not filename or filename.casefold() == norm_name):
            return
    targets = []
    if plan.get("status") == "approved" and plan.get("approvalSource") == "user":
        for item in plan.get("deliverables") or []:
            filename = item.get("filename")
            extension = item.get("extension") or (filename.rsplit(".", 1)[-1] if filename else "")
            targets.append({"format": extension.lstrip(".").casefold(), "filename": filename})
    text = getattr(getattr(session, "context", None), "user_text", "") or ""
    targets.extend(_requested_document_targets(text))
    matching = [target for target in targets if target.get("format") == fmt]
    filenames = {target["filename"].casefold() for target in matching if target.get("filename")}
    if matching and (not filenames or norm_name in filenames):
        return
    raise AppError(
        f"未获得写入 {name} 的授权，请通过 ask_user 的 documentTarget 选项确认文档格式及文件名。",
        "DOC_WRITE_NOT_AUTHORIZED",
    )


_RESOURCE_REF_SCHEMA = {
    "type": "object",
    "properties": {
        "resourceId": {"type": "string", "description": "宿主登记的统一资源 ID"},
        "version": {"type": "integer", "minimum": 1, "description": "可选的不可变版本号；省略时解析最新版本"},
    },
    "required": ["resourceId"],
    "additionalProperties": False,
}

_RESOURCE_READ_SCHEMA = {
    "type": "object",
    "properties": {
        "resourceId": {"type": "string", "description": "统一资源 ID"},
        "version": {"type": "integer", "minimum": 1, "description": "可选版本号"},
        "offset": {"type": "integer", "minimum": 0, "description": "文本起始字符偏移"},
        "limit": {"type": "integer", "minimum": 200, "maximum": 16000, "description": "单次读取字符数"},
        "query": {"type": "string", "description": "可选关键词检索词"},
        "refresh": {"type": "boolean", "description": "是否强制从来源刷新"},
    },
    "required": ["resourceId"],
    "additionalProperties": False,
}

_RESOURCE_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "provider": {"type": "string", "enum": ["workspace", "tool_result", "chat_image", "playwright_output", "external_mcp"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "additionalProperties": False,
}

_WORKSPACE_EXEC_SCHEMA = {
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
                    "resourceRef": _RESOURCE_REF_SCHEMA,
                    "artifact": {"type": "string", "description": "当前会话产物名（与 resourceRef、attachmentId、skillId+skillFile 四选一）"},
                    "attachmentId": {"type": "string", "description": "当前会话附件 ID（与 resourceRef、artifact、skillId+skillFile 四选一）"},
                    "skillId": {"type": "string", "description": "已启用技能的 ID 或唯一名称（需与 skillFile 同时提供，用于将技能包内的 scripts/*.py 等文件只读挂载到 /inputs）"},
                    "skillFile": {"type": "string", "description": "技能目录内的相对文件路径（如 scripts/visual_diff.py），需与 skillId 同时提供"},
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

_DOC_READ_SCHEMA = {
    "type": "object",
    "properties": {
        "resourceRef": _RESOURCE_REF_SCHEMA,
        "artifactName": {"type": "string", "description": "当前会话产物目录中的文档名（与 resourceRef、path 三选一）"},
        "path": {"type": "string", "description": "本地文档绝对路径（需授权，与 resourceRef、artifactName 三选一）"},
        "pageStart": {"type": "integer", "minimum": 1, "description": "PDF/PPT 起始页码，默认 1"},
        "maxPages": {"type": "integer", "minimum": 1, "maximum": 50, "description": "最多读取页数，默认 20"},
        "sheet": {"type": "string", "description": "Excel 工作表名称（不传则读取首个）"},
        "maxRows": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Excel 最多读取行数，默认 200"},
    },
    "additionalProperties": False,
}

_DOC_WRITE_SCHEMA = {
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

_ARTIFACT_WRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "工作区内的相对文件路径（如 subdir/file.txt）"},
        "content": {"type": "string", "description": "文件内容（utf8 文本或 base64）"},
        "encoding": {"type": "string", "enum": ["utf8", "base64"], "description": "内容编码，默认 utf8"},
    },
    "required": ["name", "content"],
    "additionalProperties": False,
}

_ARTIFACT_EDIT_SCHEMA = {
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

_ARTIFACT_READ_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "产物文件名"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 24000},
    },
    "required": ["name"],
    "additionalProperties": False,
}

_SKILL_READ_SCHEMA = {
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

_SKILL_IMAGE_READ_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "已启用技能的 ID 或唯一技能名称"},
        "file": {"type": "string", "description": "技能目录内图片相对路径（支持 .png/.jpg/.jpeg/.webp）"},
    },
    "required": ["id", "file"],
    "additionalProperties": False,
}

_IMAGE_CROP_SCHEMA = {
    "type": "object",
    "properties": {
        "imageId": {"type": "string", "description": "已加载的参考图或截图 ID"},
        "coordinateSpace": {
            "type": "string",
            "enum": ["pixel", "normalized", "source"],
            "description": "坐标空间：pixel（当前图片实际像素，默认）、normalized（0~1 相对坐标）或 source（原始资源坐标，按 transform 元数据换算）",
        },
        "x": {"type": "number", "description": "裁剪区域左上角 x"},
        "y": {"type": "number", "description": "裁剪区域左上角 y"},
        "width": {"type": "number", "description": "裁剪宽度"},
        "height": {"type": "number", "description": "裁剪高度"},
        "scale": {"type": "number", "exclusiveMinimum": 0, "description": "可选：coordinateSpace='source' 且源图缺少等比缩放元数据时显式指定缩放倍率"},
        "scaleX": {"type": "number", "exclusiveMinimum": 0, "description": "可选：coordinateSpace='source' 时的水平缩放倍率（支持非等比缩放）"},
        "scaleY": {"type": "number", "exclusiveMinimum": 0, "description": "可选：coordinateSpace='source' 时的垂直缩放倍率（支持非等比缩放）"},
        "normalized": {"type": "boolean", "description": "兼容旧参：true 等价于 coordinateSpace='normalized'"},
        "label": {"type": "string", "description": "可选：裁剪区域标签名（如 left-top-panel）"},
    },
    "required": ["imageId", "x", "y", "width", "height"],
    "additionalProperties": False,
}


def register_workspace_tools(registry, session, run: dict, host, config) -> None:
    """Register artifact, document, workspace execution, and skill reading tools."""

    read_policy = ExecutionPolicy("isolated", 30, "document.read")
    write_policy = ExecutionPolicy("isolated", 60, "document.render")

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
        name = args.get("name")
        res_ref = args.get("resourceRef") if isinstance(args.get("resourceRef"), dict) else None
        if not name and not res_ref:
            raise AppError("artifact_submit 需要 name 或 resourceRef", "INVALID_ARGUMENT")
        if name:
            if any(
                other["sourceName"].casefold() == name.strip().replace("\\", "/").casefold()
                for key, other in receipts.items()
                if key != item["id"]
            ):
                raise AppError("该文件已绑定其他交付项", "INVALID_ARGUMENT")
        receipt = await host(
            "artifact.submit",
            artifact_payload(
                name=name,
                resourceRef=res_ref,
                filename=item.get("filename"),
                extension=item.get("extension"),
                prior=prior,
            ),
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
            {
                **artifact_payload(),
                "resourceRef": args.get("resourceRef"),
                "artifactName": args.get("artifactName"),
                "path": args.get("path"),
            },
        )
        file_path = resolved["path"] if isinstance(resolved, dict) else None
        if not isinstance(file_path, str) or not file_path:
            raise AppError("未能解析文档路径", "FILE_NOT_FOUND")
        return {
            "file_path": file_path, "page_start": args.get("pageStart", 1),
            "max_pages": args.get("maxPages", 20), "sheet": args.get("sheet"),
            "max_rows": args.get("maxRows", 200),
        }

    async def write_doc(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("content"), dict):
            raise AppError("doc_write 需要 name 字符串与结构化 content 对象", "INVALID_ARGUMENT")
        name = args["name"].strip()
        fmt = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        _authorize_doc_write(run, session, name, fmt)
        image_cache: dict[str, str] = {}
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
                image_cache[art] = file_path
        return {"fmt": fmt, "content": content, "images": image_cache}

    async def commit_document(args, encoded):
        name = args["name"].strip()
        meta = await host(
            "artifact.write",
            {**artifact_payload(), "name": name, "content": encoded, "encoding": "base64"},
        )
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        return recorded

    def _resolve_enabled_skill(skill_ref: str) -> dict:
        enabled_skills = [item for item in config.settings["skills"] if item.get("enabled")]
        allowed_skill_ids = getattr(session, "allowed_skills", None)
        if allowed_skill_ids is not None:
            enabled_skills = [item for item in enabled_skills if item.get("id") in allowed_skill_ids]
        ref = skill_ref.strip()
        if not ref:
            if len(enabled_skills) == 1:
                return enabled_skills[0]
            available = ", ".join(f"{item.get('name', '')}({item['id']})" for item in enabled_skills[:10])
            hint = f"；当前已启用技能: {available}" if available else "；当前没有已启用技能"
            raise AppError(f"缺少必填参数 id{hint}")
        selected = next((item for item in enabled_skills if item["id"] == ref), None)
        if selected:
            return selected
        ref_lower = ref.lower()
        name_matches = [item for item in enabled_skills if str(item.get("name") or "").strip().lower() == ref_lower]
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            choices = ", ".join(f"{item.get('name', '')}({item['id']})" for item in name_matches[:10])
            raise AppError(f"技能名称存在歧义: {ref}；请改用具体 id: {choices}")
        available = ", ".join(f"{item.get('name', '')}({item['id']})" for item in enabled_skills[:10])
        hint = f"；当前已启用技能: {available}" if available else ""
        raise AppError(f"技能不存在或已停用: {ref}{hint}")

    async def exec_workspace(args):
        if isinstance(args, dict) and ("command" in args or "cwd" in args):
            raise AppError("workspace_exec 已改用 code、inputs 和 outputs 在离线 Python 沙箱中运行", "WORKSPACE_CONTRACT_CHANGED")
        if not isinstance(args, dict) or not isinstance(args.get("code"), str) or not args["code"].strip():
            raise AppError("workspace_exec 需要非空 Python code", "INVALID_ARGUMENT")
        payload = artifact_payload(**{k: args[k] for k in ("code", "inputs", "outputs", "packages", "timeoutMs") if k in args})
        if isinstance(payload.get("inputs"), list):
            resolved_inputs = []
            for item in payload["inputs"]:
                if isinstance(item, dict) and ("skillId" in item or "skillFile" in item):
                    if item.get("artifact") or item.get("attachmentId"):
                        raise AppError("workspace_exec 每个输入只能在 artifact、attachmentId、skillId+skillFile 中三选一", "INVALID_ARGUMENT")
                    sid = str(item.get("skillId") or "").strip()
                    sfile = str(item.get("skillFile") or "").strip()
                    if not sid or not sfile:
                        raise AppError("挂载技能文件需要同时提供非空的 skillId 和 skillFile", "INVALID_ARGUMENT")
                    selected = _resolve_enabled_skill(sid)
                    content_text = await asyncio.to_thread(read_skill, selected["directory"], sfile)
                    raw_bytes = content_text.encode("utf-8")
                    if len(raw_bytes) > 1024 * 1024:
                        raise AppError(f"技能文件过大（超过 1 MiB）: {sfile}", "INVALID_ARGUMENT")
                    resolved_inputs.append({
                        "name": item.get("name"),
                        "contentBase64": base64.b64encode(raw_bytes).decode("ascii"),
                    })
                elif isinstance(item, dict) and isinstance(item.get("attachmentId"), str) and item.get("attachmentId").strip():
                    att_id = item["attachmentId"].strip()
                    media = getattr(session, "media", None)
                    resolved_b64 = None
                    if media is not None and hasattr(media, "_resolve_source_entry"):
                        try:
                            _rid, entry = media._resolve_source_entry(att_id)
                            if isinstance(entry, dict) and isinstance(entry.get("b64"), str) and entry["b64"]:
                                resolved_b64 = entry["b64"]
                        except AppError:
                            resolved_b64 = None
                    if resolved_b64:
                        resolved_inputs.append({
                            "name": item.get("name"),
                            "contentBase64": resolved_b64,
                        })
                    else:
                        resolved_inputs.append(item)
                else:
                    resolved_inputs.append(item)
            payload["inputs"] = resolved_inputs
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
        skill_ref = str(args.get("id") or "").strip()
        selected = _resolve_enabled_skill(skill_ref)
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

    async def read_skill_image(args):
        skill_ref = str(args.get("id") or "").strip()
        rel_file = str(args.get("file") or "").strip()
        if not rel_file:
            raise AppError("请提供技能目录内的图片相对路径", "INVALID_TOOL_ARGS")
        selected = _resolve_enabled_skill(skill_ref)
        root = Path(selected["directory"]).resolve()
        candidate = (root / rel_file).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as err:
            raise AppError("禁止读取技能目录之外的文件", "INVALID_TOOL_ARGS") from err
        ext = candidate.suffix.lower()
        mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
        if ext not in mime_map:
            raise AppError("仅支持读取 .png / .jpg / .jpeg / .webp 技能图片资源", "INVALID_TOOL_ARGS")
        if not candidate.is_file():
            raise AppError(f"技能图片文件不存在：{rel_file}", "NOT_FOUND")
        raw = await asyncio.to_thread(candidate.read_bytes)
        if len(raw) > 8 * 1024 * 1024:
            raise AppError("技能图片文件超过 8MB 限制", "INVALID_TOOL_ARGS")
        b64 = base64.b64encode(raw).decode("ascii")
        img_id = f"skill_img:{selected['id']}:{rel_file}"
        return {
            "id": selected["id"],
            "file": rel_file,
            "imageId": img_id,
            "path": str(candidate),
            "isReference": False,
            "meta": {"id": img_id, "name": candidate.name, "path": str(candidate)},
            "content": [{"type": "image", "mimeType": mime_map[ext], "data": b64}],
        }

    async def crop_image_tool(args):
        await restore_image_reference(session, run, host, str(args["imageId"]))
        media = getattr(session, "media", None)
        if media is None or not hasattr(media, "crop_image"):
            raise AppError("当前会话不支持图片裁剪", "INVALID_STATE")
        return media.crop_image(
            str(args["imageId"]),
            x=float(args["x"]),
            y=float(args["y"]),
            width=float(args["width"]),
            height=float(args["height"]),
            normalized=bool(args.get("normalized", False)),
            coordinate_space=args.get("coordinateSpace"),
            scale=float(args["scale"]) if args.get("scale") is not None else None,
            scale_x=float(args["scaleX"]) if args.get("scaleX") is not None else None,
            scale_y=float(args["scaleY"]) if args.get("scaleY") is not None else None,
            label=str(args.get("label") or ""),
            round_idx=int((run.get("metrics") or {}).get("toolCalls") or 0),
        )

    def _workspace_pre_dispatch(*, run, chat, args, **_kw):
        if isinstance(args, dict) and "command" in args:
            deliverables.check_workspace_retry(chat["traces"], run["runId"], args)

    async def read_resource(args):
        if not isinstance(args, dict) or not isinstance(args.get("resourceId"), str) or not args["resourceId"].strip():
            raise AppError("resource_read 需要非空 resourceId", "INVALID_ARGUMENT")
        return await host(
            "resource.read",
            {
                **artifact_payload(),
                "resourceId": args["resourceId"].strip(),
                **({"version": args["version"]} if "version" in args else {}),
                **({"offset": args["offset"]} if "offset" in args else {}),
                **({"limit": args["limit"]} if "limit" in args else {}),
                **({"query": args["query"]} if "query" in args else {}),
                **({"refresh": bool(args["refresh"])} if "refresh" in args else {}),
            },
        )

    async def list_resources(args):
        payload = artifact_payload()
        if isinstance(args, dict):
            if "provider" in args:
                payload["provider"] = args["provider"]
            if "limit" in args:
                payload["limit"] = args["limit"]
        return await host("resource.list", payload)

    for name, handler, description, parameters in (
        ("resource_read", read_resource, "按统一资源引用（resourceId + 可选 version）分页或按关键词检索读取资源内容", _RESOURCE_READ_SCHEMA),
        ("resource_list", list_resources, "列出当前会话与身份作用域内可访问的统一资源清单", _RESOURCE_LIST_SCHEMA),
        ("artifact_write", write_artifact, "向当前会话受控工作区写入文本文件（支持 utf8/base64）并返回已核实的写入回执（含 sizeBytes、lineCount、headPreview），写入后无需再调用 artifact_read 自证；临时脚本请放 .scratch/ 子目录", _ARTIFACT_WRITE_SCHEMA),
        ("artifact_edit", edit_artifact, "对已有文本文件执行精确局部字符串替换，无需全量重写", _ARTIFACT_EDIT_SCHEMA),
        ("artifact_submit", submit_artifact, "将本轮产物目录中的文件或统一资源引用提交给已登记的交付项，返回宿主核验回执。", {"type": "object", "required": ["id"], "additionalProperties": False, "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "resourceRef": _RESOURCE_REF_SCHEMA}}),
        ("artifact_read", read_artifact, "分段读取当前会话工作区中的文本文件", _ARTIFACT_READ_SCHEMA),
        ("artifact_list", list_artifacts, "列出当前会话工作区中已写入的文件", {"type": "object", "properties": {}, "additionalProperties": False}),
        ("doc_read", read_doc, "结构化读取 PDF、Word(.docx)、Excel(.xlsx) 或 PPT(.pptx) 文档内容", _DOC_READ_SCHEMA),
        ("doc_write", write_doc, "生成结构化 Word(.docx)、Excel(.xlsx)、PPT(.pptx) 或 PDF(.pdf) 文档并写入受控产物目录", _DOC_WRITE_SCHEMA),
        ("workspace_exec", exec_workspace, "在按需启用的隔离离线 Python 沙箱运行代码（无外网访问能力，无法直接访问宿主机本地路径，所需文件请通过 inputs 的 resourceRef/artifact/attachmentId 挂载到 /inputs 或内联数据传入）。适用于清洗已取得的数据、计算指标及生成图表或文件。返回 stdout、stderr 和声明的输出产物。", _WORKSPACE_EXEC_SCHEMA),
        ("skill_read", skill, "按需读取已启用技能的 SKILL.md 或目录内文本资源", _SKILL_READ_SCHEMA),
        ("skill_image_read", read_skill_image, "读取已启用技能目录内的图片样例资源并注册为可引用图片 ID", _SKILL_IMAGE_READ_SCHEMA),
        ("image_crop", crop_image_tool, "按像素或归一化坐标裁剪已加载的参考图/截图局部区域，返回带原图版本与坐标溯源的新 imageId", _IMAGE_CROP_SCHEMA),
    ):
        extra = {"execution": ExecutionPolicy("host")}
        if name in ("doc_read", "doc_write"):
            extra["execution"] = read_policy if name == "doc_read" else write_policy
        if name == "doc_write":
            extra["commit"] = commit_document
        if name in {"skill_read", "skill_image_read", "image_crop"}:
            extra["execution"] = ExecutionPolicy()
        if name == "skill_read":
            extra["clear_policy"] = "protected"
        if name == "workspace_exec":
            extra["execution"] = ExecutionPolicy("host", track_uncertain_effects=False)
            extra["pre_dispatch"] = _workspace_pre_dispatch
            extra["normalize_result"] = default_workspace_normalize_result
        elif name == "artifact_submit":
            extra["visibility_check"] = lambda r: bool(r.get("deliverables"))
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler, **extra)
