"""Workspace, artifact, document, and skill capability tools."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from pathlib import Path
import re

from . import deliverables
from .artifact_receipts import restore_image_reference
from .errors import AppError
from .compact import has_active_skill_read
from .skills import read_skill
from .tool_registry import ExecutionPolicy, activate_skill_tools, default_workspace_normalize_result

logger = logging.getLogger(__name__)

_FILE_FORMATS = {
    "docx": r"(?<![a-z0-9_-])(?:docx|word)(?![a-z0-9_-])",
    "xlsx": r"(?<![a-z0-9_-])(?:xlsx|excel)(?![a-z0-9_-])|电子表格",
    "pptx": r"(?<![a-z0-9_-])(?:pptx|powerpoint|ppt)(?![a-z0-9_-])|演示文稿",
    "pdf": r"(?<![a-z0-9_-])pdf(?![a-z0-9_-])",
    "html": r"(?<![a-z0-9_-])(?:html?|网页)(?![a-z0-9_-])",
}
_DOC_FORMATS = _FILE_FORMATS
_WRITE_VERB = re.compile(r"生成|导出|输出|制作|创建|写入|撰写|写一份|写一个|写成|做一份|做一个|做一张|做个|做成|整理成|给我一份|给我一个|另存为|保存为|保存成|修改|编辑|更新|转换为|转成|\b(?:generate|export|create|write|save(?:\s+as)?|edit|modify|update|produce|convert\s+to)\b", re.I)
_NEGATION = re.compile(r"不要|不用|无需|不必|禁止|不需要|不想|\b(?:don't|do not|never|without|no need to)\b", re.I)
_READ_VERB = re.compile(r"(?:并|再|然后|同时)(?:读取|阅读|分析|查看|打开|总结|提取)|\b(?:and|then)\s+(?:read|analyze|analyse|inspect|open|summarize|extract)\b", re.I)
_FILE = re.compile(r"[\w.()（）-]+(?: [\w.()（）-]+)*\.(?:docx|xlsx|pptx|pdf|html?)(?![\w.])", re.I)
_NAMING = re.compile(r"命名为|文件名为|文件名[：:]|名为|\b(?:named|called)\b", re.I)


def _requested_file_targets(text: str) -> list[dict]:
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
        tail = re.split(r"(?:转换为|转成|另存为|保存为|导出为|输出为|(?:为|成)(?=\s*(?:PDF|Word|Excel|PPT|HTML|HTM|docx|xlsx|pptx|html?|电子表格|演示文稿|网页))|\b(?:into|as|to)\b)", tail, flags=re.I)[-1].strip()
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
        for fmt, pattern in _FILE_FORMATS.items():
            direct_format = re.search(
                rf"^(?:(?:为|成|一个|一份|一张|a |an |the |new )\s*)*(?:{pattern})"
                rf"|(?:{pattern})\s*(?:格式|文件|文档|表格|报告|页面|网页|演示文稿|format|file|document|spreadsheet|report|page|presentation)"
                rf"|(?:[（(]|格式为|\bin\s+|和\s*|及\s*|\band\s+)(?:{pattern})",
                tail, re.I,
            )
            if direct_format and not any(f.casefold().endswith(f".{fmt}") for f in files):
                targets.append({"format": fmt})
    return targets


_requested_document_targets = _requested_file_targets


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
        "resourceId": {"type": "string", "description": "统一资源 ID（不支持 skill: 前缀；技能文件请使用 skill_read）"},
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
        "code": {"type": "string", "description": "Python 源码（与 entryScript 二选一）。预装 numpy、pandas、openpyxl、xlrd、tabulate、matplotlib、seaborn、pillow、pymupdf、pdfplumber、python-docx、python-pptx、reportlab、beautifulsoup4、lxml、pyyaml、pydantic、scipy、scikit-learn 及中文字体 fonts-noto-cjk。"},
        "entryScript": {"type": "string", "description": "可选：工作区内的 Python 脚本相对路径（如 .scratch/build.py），与 code 二选一；适合用 artifact_write/edit 分段写长脚本后执行。"},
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
                    "name": {"type": "string", "description": "挂载到只读 /inputs/<name> 的相对文件名（脚本中请通过 /inputs/<name> 读取）"},
                },
            },
        },
        "outputs": {"type": "array", "maxItems": 8, "items": {"type": "string", "description": "脚本在当前工作目录（/work，即相对路径 ./<name>）生成并需导出的文件名"}},
        "timeoutMs": {"type": "integer", "minimum": 1000, "maximum": 120000},
    },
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

_RUN_INTERNAL_DIRS = frozenset({".run-files", ".deliveries"})


def _normalize_artifact_name(raw: object) -> str | None:
    """Normalize a workspace-relative artifact path; return None if invalid or unsafe."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip().replace("\\", "/")
    if not trimmed or len(trimmed) > 200 or trimmed.startswith("/") or re.match(r"^[A-Za-z]:", trimmed) or "\x00" in trimmed:
        return None
    parts = [p for p in trimmed.split("/") if p]
    if not parts:
        return None
    if parts[0].lower() in _RUN_INTERNAL_DIRS:
        return None
    for part in parts:
        if part in (".", "..") or re.search(r'[<>:"|?*\x00-\x1f]', part):
            return None
    return "/".join(parts)


def register_workspace_candidate_target(run: dict | None, raw_name: object) -> str:
    """Validate and register a candidate workspace target for ask_user confirmation.

    Candidate registration only allows confirmation via ask_user; it never grants write permission.
    """
    norm = _normalize_artifact_name(raw_name)
    if not norm:
        raise AppError("无效的工作区目标路径", "INVALID_ARGUMENT")
    target_id = f"workspace:{norm}"
    if isinstance(run, dict):
        candidates = run.setdefault("trustedCandidateTargets", [])
        if isinstance(candidates, list) and target_id not in candidates:
            candidates.append(target_id)
    return target_id


def _resolve_artifact_write_targets(args: dict) -> set[str] | None:
    """Resolve canonical workspace write target(s) from artifact_write/artifact_edit args."""
    if not isinstance(args, dict):
        return None
    norm = _normalize_artifact_name(args.get("name"))
    if not norm:
        return None
    return {norm}


_ARTIFACT_WRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "工作区内的相对文件路径（如 subdir/file.txt 或 .scratch/build.py）"},
        "content": {"type": "string", "description": "文件内容（utf8 文本或 base64）"},
        "encoding": {"type": "string", "enum": ["utf8", "base64"], "description": "内容编码，默认 utf8"},
        "append": {"type": "boolean", "description": "是否追加到已有文件末尾（适合分段写入长 HTML 或长脚本，默认 false 覆盖写入）"},
        "createOnly": {"type": "boolean", "description": "是否仅排他新建（同名文件已存在时拒绝覆盖；Worker 写入强制启用）"},
    },
    "required": ["name", "content"],
    "additionalProperties": False,
}

_ARTIFACT_EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "已有的相对文件路径（如 subdir/file.txt）"},
        "expectedVersion": {"type": "string", "description": "可选：宿主返回的可信文件版本，用于条件提交防止过期覆盖"},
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
        "file": {"type": "string", "description": "技能目录内的单个文本文件相对路径（默认 SKILL.md），始终按完整文件读取"},
        "files": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 10,
            "description": "批量读取技能目录内的多个完整文本文件（最多 10 个）；超预算时按完整文件分配并自动委派分析",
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

    def artifact_payload(**fields):
        effective_run_id = run.get("parentRunId") or run["runId"]
        return {"runId": effective_run_id, "scoped": "deliverables" in run, **fields}

    def _record_trusted_artifact_version(raw_name: str, meta: object) -> None:
        if not isinstance(meta, dict):
            return
        norm = _normalize_artifact_name(raw_name)
        if not norm:
            return
        ver = str(meta.get("version") or "").strip()
        dig = str(meta.get("digest") or "").strip()
        if not ver and not dig:
            return
        scope = str(meta.get("storageScope") or ("draft" if "deliverables" in run else "session")).strip()
        reads = run.setdefault("_trustedArtifactReads", {})
        if isinstance(reads, dict):
            reads[norm] = {
                "version": ver,
                "digest": dig,
                "storageScope": scope,
                "fallbackToSession": bool(meta.get("fallbackToSession")),
                "runId": str(run.get("parentRunId") or run.get("runId") or ""),
                "profileId": str(run.get("profileId") or ""),
                "chatId": str(run.get("chatId") or ""),
            }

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
        if not item:
            raise AppError("请提供已登记的交付项 ID", "INVALID_ARGUMENT")
        name = args.get("name")
        name = name.strip() if isinstance(name, str) and name.strip() else None
        res_ref = args.get("resourceRef") if isinstance(args.get("resourceRef"), dict) else None
        if not name and not res_ref:
            raise AppError("请提供已登记的交付项 ID 和文件相对路径或 resourceRef", "INVALID_ARGUMENT")
        receipts = run.setdefault("deliveryReceipts", {})
        prior = receipts.get(item["id"])
        if name:
            if any(
                other["sourceName"].casefold() == name.replace("\\", "/").casefold()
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

    def _register_trusted_workspace_target(raw_name: object) -> str | None:
        norm = _normalize_artifact_name(raw_name)
        if not norm:
            return None
        target_id = f"workspace:{norm}"
        trusted = run.setdefault("trustedResourceIds", [])
        if isinstance(trusted, list) and target_id not in trusted:
            trusted.append(target_id)
        return norm

    def _build_workspace_source_refs(raw_name: object, meta: object) -> list[str]:
        norm = _normalize_artifact_name(meta.get("name") if isinstance(meta, dict) and meta.get("name") else raw_name)
        if not norm:
            return []
        ver = str(meta.get("version") or meta.get("digest") or "").strip() if isinstance(meta, dict) else ""
        return [f"workspace:{norm}@{ver}"] if ver else [f"workspace:{norm}"]

    def _verify_controlled_write_meta(
        meta: object,
        *,
        expected_name: str,
        expected_scope: str,
        expected_digest: str | None = None,
    ) -> tuple[str, str]:
        """Strictly validate host write receipt for controlled writes; returns (norm_name, version)."""
        if not isinstance(meta, dict):
            raise AppError("宿主未返回有效写入验证回执", "WRITE_VERIFICATION_FAILED")
        if meta.get("verified") is not True:
            raise AppError("宿主未明确确认写入验证通过（缺少 verified=True）", "WRITE_VERIFICATION_FAILED")
        actual_digest = str(meta.get("digest") or "").strip()
        actual_version = str(meta.get("version") or "").strip()
        actual_scope = str(meta.get("storageScope") or "").strip()
        returned_name = _normalize_artifact_name(meta.get("name"))
        if not actual_digest or not actual_version or actual_scope not in ("draft", "session"):
            raise AppError("宿主写入回执缺少有效的版本、摘要或存储作用域", "WRITE_VERIFICATION_FAILED")
        if actual_scope != expected_scope:
            raise AppError(
                f"宿主返回存储作用域（{actual_scope}）与预期（{expected_scope}）不一致",
                "WRITE_VERIFICATION_FAILED",
            )
        if not returned_name or returned_name != expected_name:
            raise AppError(
                f"宿主返回目标（{returned_name or 'unknown'}）与授权目标（{expected_name}）不一致",
                "WRITE_VERIFICATION_FAILED",
            )
        if expected_digest and actual_digest != expected_digest:
            raise AppError("写后内容摘要核验失败，未认定写入完成", "WRITE_VERIFICATION_FAILED")
        return returned_name, actual_version

    async def write_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("content"), str):
            raise AppError("artifact_write 需要 name 与 content 字符串参数", "INVALID_ARGUMENT")
        encoding = args.get("encoding", "utf8")
        if encoding not in ("utf8", "base64"):
            raise AppError("encoding 仅支持 utf8 或 base64", "INVALID_ARGUMENT")
        is_worker = bool(run.get("parentRunId"))
        append = bool(args.get("append", False))
        create_only = bool(args.get("createOnly", False))
        norm_name = _normalize_artifact_name(args["name"])
        if not norm_name:
            raise AppError("无效的产物文件路径", "INVALID_ARGUMENT")
        target_scope = "draft" if "deliverables" in run else "session"
        if is_worker:
            if encoding != "utf8":
                raise AppError("Worker artifact_write 仅支持 UTF-8 文本新建", "WORKER_PERMISSION")
            if append:
                raise AppError("Worker artifact_write 禁止追加写入，仅支持排他新建", "WORKER_PERMISSION")
            create_only = True
        expected_digest = hashlib.sha256(args["content"].encode("utf-8")).hexdigest() if encoding == "utf8" else None
        meta = await host(
            "artifact.write",
            artifact_payload(
                name=args["name"],
                content=args["content"],
                encoding=encoding,
                append=append,
                createOnly=create_only,
            ),
        )
        if is_worker or create_only:
            _verify_controlled_write_meta(
                meta,
                expected_name=norm_name,
                expected_scope=target_scope,
                expected_digest=expected_digest,
            )
        _record_trusted_artifact_version(args["name"], meta)
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        if isinstance(recorded, dict):
            source_refs = _build_workspace_source_refs(args["name"], recorded)
            receipt = {
                **recorded,
                "verifiedWrite": True,
                **({"sourceRefs": source_refs} if source_refs else {}),
            }
            if encoding == "utf8":
                receipt["lineCount"] = args["content"].count("\n") + 1
                receipt["headPreview"] = "\n".join(args["content"].splitlines()[:3])[:200]
            return receipt
        return recorded

    async def edit_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str) or not isinstance(args.get("edits"), list):
            raise AppError("artifact_edit 需要 name 字符串与 edits 数组参数", "INVALID_ARGUMENT")
        is_worker = bool(run.get("parentRunId"))
        norm_name = _normalize_artifact_name(args["name"])
        if not norm_name:
            raise AppError("无效的产物文件路径", "INVALID_ARGUMENT")
        target_scope = "draft" if "deliverables" in run else "session"
        expected_version = args.get("expectedVersion")
        expected_version = expected_version.strip() if isinstance(expected_version, str) and expected_version.strip() else None
        expected_digest: str | None = None
        expected_scope: str | None = None
        if is_worker:
            trusted_map = run.get("_trustedArtifactReads") if isinstance(run.get("_trustedArtifactReads"), dict) else {}
            trusted = trusted_map.get(norm_name)
            if not isinstance(trusted, dict) or (not trusted.get("version") and not trusted.get("digest")):
                raise AppError(
                    f"Worker 编辑 {norm_name} 前必须先通过 artifact_read 获取宿主返回的可信版本",
                    "VERSION_CONFLICT",
                )
            trusted_ver = str(trusted.get("version") or "").strip()
            trusted_dig = str(trusted.get("digest") or "").strip()
            trusted_scope = str(trusted.get("storageScope") or "").strip()
            if trusted.get("fallbackToSession") is True or (trusted_scope and trusted_scope != target_scope):
                raise AppError(
                    f"目标 {norm_name} 读取自 {trusted_scope or 'session'}，与当前写入作用域 {target_scope} 不匹配（禁止跨草稿与会话原件编辑）",
                    "TARGET_SCOPE_MISMATCH",
                )
            if expected_version and trusted_ver and expected_version != trusted_ver:
                raise AppError(
                    f"提供的 expectedVersion 与已读取的可信版本不一致，请重新读取 {norm_name}",
                    "VERSION_CONFLICT",
                )
            expected_version = trusted_ver or expected_version
            expected_digest = trusted_dig or None
            expected_scope = target_scope
        payload = artifact_payload(name=args["name"], edits=args["edits"])
        if expected_version:
            payload["expectedVersion"] = expected_version
        if expected_digest:
            payload["expectedDigest"] = expected_digest
        if expected_scope:
            payload["expectedStorageScope"] = expected_scope
        meta = await host("artifact.edit", payload)
        if is_worker:
            _verify_controlled_write_meta(
                meta,
                expected_name=norm_name,
                expected_scope=target_scope,
            )
        _record_trusted_artifact_version(args["name"], meta)
        recorded = await record_artifact(meta)
        await refresh_artifacts_index(run, host)
        if isinstance(recorded, dict):
            source_refs = _build_workspace_source_refs(args["name"], recorded)
            return {
                **recorded,
                "verifiedWrite": True,
                "editsApplied": len(args["edits"]),
                **({"sourceRefs": source_refs} if source_refs else {}),
            }
        return recorded

    async def read_artifact(args):
        if not isinstance(args, dict) or not isinstance(args.get("name"), str):
            raise AppError("artifact_read 需要 name 字符串参数", "INVALID_ARGUMENT")
        res = await host(
            "artifact.read",
            {
                **artifact_payload(),
                "name": args["name"],
                "offset": args.get("offset", 0),
                "limit": args.get("limit", 8000),
            },
        )
        _record_trusted_artifact_version(args["name"], res)
        _register_trusted_workspace_target(res.get("name") if isinstance(res, dict) and res.get("name") else args["name"])
        return res

    async def list_artifacts(_args):
        res = await host("artifact.list", artifact_payload())
        raw_items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
        for item in raw_items or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                _register_trusted_workspace_target(item["name"])
            elif isinstance(item, str) and item:
                _register_trusted_workspace_target(item)
        return res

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

    def _resolve_enabled_skill(skill_ref: str) -> dict:
        if run.get("exploration"):
            ref = skill_ref.strip()
            catalog = getattr(session, "explore_catalog", None)
            if not ref or not callable(catalog) or ref not in (session.allowed_skills or set()):
                raise AppError("Reference unavailable", "EXPLORE_PERMISSION")
            selected = catalog().get(ref)
            if selected is None:
                raise AppError("Reference unavailable", "EXPLORE_PERMISSION")
            return selected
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
            raise AppError("workspace_exec 已改用 code/entryScript、inputs 和 outputs 在离线 Python 沙箱中运行", "WORKSPACE_CONTRACT_CHANGED")
        has_code = isinstance(args, dict) and isinstance(args.get("code"), str) and bool(args["code"].strip())
        has_entry = isinstance(args, dict) and isinstance(args.get("entryScript"), str) and bool(args["entryScript"].strip())
        if not has_code and not has_entry:
            raise AppError("workspace_exec 需要非空 Python code 或 entryScript", "INVALID_ARGUMENT")
        if has_code and has_entry:
            raise AppError("workspace_exec 的 code 与 entryScript 只能二选一", "INVALID_ARGUMENT")
        payload = artifact_payload(**{k: args[k] for k in ("code", "entryScript", "inputs", "outputs", "packages", "timeoutMs") if k in args})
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
        import hashlib
        from .capability_contracts import ensure_v3_metrics, extract_skill_capability_contracts, register_active_capability_contracts
        from .context_resources import register_context_resource, touch_resource_access
        from .reference_router import (
            HARD_BUDGET_CHARS,
            PER_CALL_INLINE_LIMIT,
            SOFT_BUDGET_CHARS,
            can_load_skill_file_inline,
            get_reference_budget_state,
            maybe_auto_explore_references,
            release_inline_budget,
            reserve_inline_budget,
            settle_inline_budget,
        )
        from .context_resources import is_valid_resource_summary

        if isinstance(args, dict) and any(k in args for k in ("offset", "limit", "query")):
            raise AppError(
                "skill_read 不支持 offset/limit/query 切片读取，Skill 必须按完整文件读取。请移除切片参数并调用 skill_read(id=..., file=...) 完整读取。",
                "INVALID_TOOL_ARGS",
            )

        skill_ref = str(args.get("id") or "").strip()
        selected = _resolve_enabled_skill(skill_ref)
        context = getattr(session, "context", None)
        allowed = getattr(context, "active_tool_filter", None)
        is_main_agent = not bool(run.get("parentRunId")) and not bool(run.get("exploration"))
        round_idx = int((run.get("metrics") or {}).get("toolCalls") or 0)
        task_state = run.get("taskState") if isinstance(run.get("taskState"), dict) else {}
        current_objective = str(getattr(context, "user_text", "") or task_state.get("goal") or "").strip()

        def _content_hash(text: str) -> str:
            return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]

        def _register_entry_contracts(entry_text: str, entry_ver: str) -> bool:
            activate_skill_tools(run, registry, entry_text, allowed)
            contracts = extract_skill_capability_contracts(entry_text, skill_id=selected["id"])
            if contracts:
                register_active_capability_contracts(run, contracts, source=f"skill:{selected['id']}")
                res_entry = register_context_resource(
                    run,
                    ref=f"skill:{selected['id']}:SKILL.md",
                    role="constraint",
                    importance="critical",
                    version=entry_ver,
                    last_accessed_round=round_idx,
                    summary=f"技能 {selected['id']} 能力契约（{len(contracts)} 项）",
                )
                if isinstance(res_entry, dict):
                    res_entry["contractsLoaded"] = True
                return True
            return False

        if "files" in args:
            files_arg = args["files"]
            if "file" in args or not isinstance(files_arg, list) or not 1 <= len(files_arg) <= 10:
                raise AppError("files 需要 1–10 个文件，且不能与 file 同时传入", "INVALID_TOOL_ARGS")
            if not all(isinstance(f, str) and f.strip() for f in files_arg):
                raise AppError("files 每项都需要非空文件路径", "INVALID_TOOL_ARGS")
            results: dict[str, Any] = {}
            deferred_files: list[str] = []
            deferred_versions: dict[str, str] = {}
            failed_files: list[str] = []
            deferred_chars = 0
            unique_files = list(dict.fromkeys(f.strip() for f in files_arg))
            tracker = get_reference_budget_state(run)
            inlined_chars = 0
            entry_contracts_loaded = False
            over_soft_cross_doc = is_main_agent and len(unique_files) >= 2 and int(tracker.get("totalChars") or 0) >= SOFT_BUDGET_CHARS
            for rel_path in unique_files:
                if context and any(has_active_skill_read(context.chat, ref, rel_path) for ref in {skill_ref, selected["id"]}):
                    results[rel_path] = {"deduplicated": True}
                    continue
                try:
                    file_text = await asyncio.to_thread(read_skill, selected["directory"], rel_path)
                except AppError as err:
                    results[rel_path] = {"error": str(err)}
                    failed_files.append(rel_path)
                    continue
                ver = _content_hash(file_text)
                if rel_path == "SKILL.md":
                    entry_contracts_loaded = _register_entry_contracts(file_text, ver) or entry_contracts_loaded
                    fits_entry, avail_entry, _reason_entry = can_load_skill_file_inline(
                        run,
                        len(file_text),
                        context=context,
                        is_worker=not is_main_agent,
                    )
                    if not fits_entry:
                        if not is_main_agent:
                            raise AppError(
                                f"Worker 上下文容量不足，无法完整读取 SKILL.md（{len(file_text)} 字符，可用 {avail_entry} 字符）；禁止截断或递归委派。",
                                "SKILL_CAPACITY_EXCEEDED",
                            )
                        deferred_files.append(rel_path)
                        deferred_versions[rel_path] = ver
                        deferred_chars += len(file_text)
                        continue
                    # Entry SKILL.md fits in main/worker context: load whole file without charging reference budget.
                    results[rel_path] = file_text
                    res_entry = register_context_resource(
                        run,
                        ref=f"skill:{selected['id']}:SKILL.md",
                        role="constraint",
                        importance="critical",
                        version=ver,
                        last_accessed_round=round_idx,
                    )
                    if isinstance(res_entry, dict):
                        res_entry["loadedInFull"] = True
                    continue
                if is_main_agent:
                    if over_soft_cross_doc:
                        deferred_files.append(rel_path)
                        deferred_versions[rel_path] = ver
                        deferred_chars += len(file_text)
                        continue
                    batch_remaining = max(0, PER_CALL_INLINE_LIMIT - inlined_chars)
                    fits_file, _avail_file, _reason_file = can_load_skill_file_inline(
                        run,
                        len(file_text),
                        context=context,
                        per_call_limit=batch_remaining,
                        is_worker=False,
                    )
                    if not fits_file:
                        deferred_files.append(rel_path)
                        deferred_versions[rel_path] = ver
                        deferred_chars += len(file_text)
                        continue
                    ok_res, tok, _rem = reserve_inline_budget(run, len(file_text), per_call_limit=batch_remaining)
                    if not ok_res:
                        deferred_files.append(rel_path)
                        deferred_versions[rel_path] = ver
                        deferred_chars += len(file_text)
                        continue
                    try:
                        results[rel_path] = file_text
                        inlined_chars += len(file_text)
                        settle_inline_budget(run, tok, len(file_text))
                    except Exception:
                        release_inline_budget(run, tok)
                        raise
                else:
                    fits_worker, avail_worker, _reason_w = can_load_skill_file_inline(
                        run,
                        inlined_chars + len(file_text),
                        context=context,
                        is_worker=True,
                    )
                    if not fits_worker:
                        raise AppError(
                            f"Worker 上下文容量不足，无法完整读取技能文件 {rel_path}（需 {inlined_chars + len(file_text)} 字符，可用 {avail_worker} 字符）；禁止截断或递归委派。",
                            "SKILL_CAPACITY_EXCEEDED",
                        )
                    results[rel_path] = file_text
                    inlined_chars += len(file_text)
                ref_key = f"skill:{selected['id']}:{rel_path}"
                res_entry = register_context_resource(
                    run,
                    ref=ref_key,
                    role="reference",
                    importance="normal",
                    version=ver,
                    last_accessed_round=round_idx,
                    summary=f"技能参考 {rel_path} ({len(file_text)} 字符)",
                )
                if isinstance(res_entry, dict):
                    res_entry["loadedInFull"] = True
                touch_resource_access(
                    run,
                    ref=ref_key,
                    version=ver,
                    range_pair=(0, len(file_text)),
                    round_idx=round_idx,
                    total_chars=len(file_text),
                )

            if failed_files and len(failed_files) == len(unique_files):
                first_err = results[failed_files[0]].get("error") if isinstance(results.get(failed_files[0]), dict) else "读取失败"
                raise AppError(f"技能文件读取失败：{first_err}", "SKILL_READ_FAILED")

            out: dict[str, Any] = {"id": selected["id"], "files": results}
            if failed_files:
                out["failedFiles"] = failed_files
            if entry_contracts_loaded:
                out["executionContractsLoaded"] = True
            if deferred_files:
                out["deferredFiles"] = deferred_files
                if deferred_chars > 0:
                    m = ensure_v3_metrics(run)
                    m["exploreOffloadedChars"] = int(m.get("exploreOffloadedChars") or 0) + deferred_chars
                exploration, suggestion = await maybe_auto_explore_references(
                    run=run,
                    registry=registry,
                    skill_id=selected["id"],
                    deferred_files=deferred_files,
                    deferred_versions=deferred_versions,
                    objective=current_objective,
                    round_idx=round_idx,
                )
                if exploration is not None:
                    out["exploration"] = exploration
                out["summaryGenerated"] = bool(
                    exploration
                    and exploration.get("status") in ("completed", "partial")
                    and is_valid_resource_summary(exploration.get("summary"))
                )
                out["deferredDetails"] = [
                    {
                        "ref": f"skill:{selected['id']}:{df}",
                        "file": df,
                        "reason": "isolated-exploration" if (exploration and exploration.get("status") in ("completed", "partial")) else "budget-limit",
                    }
                    for df in deferred_files
                ]
                if suggestion is not None:
                    out["exploreSuggestion"] = suggestion
                    out["exploreHint"] = (
                        f"本次批量读取已按完整文件分配预算（单次 {PER_CALL_INLINE_LIMIT} / 累计 {HARD_BUDGET_CHARS} 字符），"
                        f"剩余文件 {deferred_files} 未直接灌入主上下文；"
                        + (
                            "运行时已自动调用隔离 explore（ScopedWorker）完整读取并将分析结论返回在 exploration 字段（原始 files 未混入摘要）。"
                            if exploration and exploration.get("status") in ("completed", "partial")
                            else "请调用 explore（参考 exploreSuggestion，注意 refs 位于 tasks[i] 内部）在隔离上下文中完整读取并汇总。"
                        )
                    )
                else:
                    out["note"] = (
                        f"本次批量读取已达到主任务参考资料容量上限（单次 {PER_CALL_INLINE_LIMIT} / 累计 {HARD_BUDGET_CHARS} 字符），"
                        f"剩余完整文件 {deferred_files} 未内联。"
                    )
            return out

        target_file = str(args.get("file") or "SKILL.md").strip() or "SKILL.md"
        if context and any(has_active_skill_read(context.chat, ref, target_file) for ref in {skill_ref, selected["id"]}):
            ref_key = f"skill:{selected['id']}:{target_file}"
            acc = touch_resource_access(run, ref=ref_key, round_idx=round_idx)
            return {
                "id": selected["id"],
                "file": target_file,
                "deduplicated": True,
                "fullFileLoaded": True,
                "uncoveredRanges": acc.get("uncoveredRanges") or [],
                "note": "该技能文档已在当前活跃上下文中完整加载，无需重复读取，请直接基于已读内容推进执行。",
            }
        content = await asyncio.to_thread(read_skill, selected["directory"], target_file)
        ver = _content_hash(content)
        is_entry = target_file == "SKILL.md"
        contracts_loaded = _register_entry_contracts(content, ver) if is_entry else False

        ref_key = f"skill:{selected['id']}:{target_file}"
        tracker = get_reference_budget_state(run)
        cumulative_chars = int(tracker.get("totalChars") or 0) + int(tracker.get("reservedChars") or 0)

        fits, effective_cap, cap_reason = can_load_skill_file_inline(
            run,
            len(content),
            context=context,
            is_worker=not is_main_agent,
        )
        if not fits:
            if not is_main_agent:
                raise AppError(
                    f"Worker 上下文容量不足，无法完整读取技能文件 {target_file}（{len(content)} 字符，可用 {effective_cap} 字符）；禁止截断或递归委派。",
                    "SKILL_CAPACITY_EXCEEDED",
                )
            m = ensure_v3_metrics(run)
            m["exploreOffloadedChars"] = int(m.get("exploreOffloadedChars") or 0) + len(content)
            exploration, suggestion = await maybe_auto_explore_references(
                run=run,
                registry=registry,
                skill_id=selected["id"],
                deferred_files=[target_file],
                deferred_versions={target_file: ver},
                objective=current_objective,
                round_idx=round_idx,
            )
            summary_generated = bool(
                exploration
                and exploration.get("status") in ("completed", "partial")
                and is_valid_resource_summary(exploration.get("summary"))
            )
            out_budget: dict[str, Any] = {
                "id": selected["id"],
                "file": target_file,
                "budgetLimited": True,
                "capacityExceeded": True,
                "reason": cap_reason,
                "fullFileLoaded": False,
                "summaryGenerated": summary_generated,
                "executionContractsLoaded": contracts_loaded,
                "cumulativeReferenceChars": cumulative_chars,
                "remainingReferenceChars": effective_cap,
                "totalChars": len(content),
                "totalLines": len(content.splitlines()),
                "note": (
                    f"{target_file}（{len(content)} 字符）超过主任务当前可用容量（可用 {effective_cap} 字符），"
                    "Skill 禁止切片或截断；"
                    + (
                        "运行时已自动委派 ScopedWorker 完整读取并返回结构化结论（见 exploration）。"
                        if summary_generated
                        else "请通过 explore / parallel_tasks 委派 ScopedWorker 完整读取分析。"
                    )
                ),
            }
            if exploration is not None:
                out_budget["exploration"] = exploration
            if suggestion is not None:
                out_budget["exploreSuggestion"] = suggestion
            return out_budget

        if is_entry:
            res_entry = register_context_resource(
                run,
                ref=ref_key,
                role="constraint",
                importance="critical",
                version=ver,
                last_accessed_round=round_idx,
            )
            if isinstance(res_entry, dict):
                res_entry["loadedInFull"] = True
            return content

        if is_main_agent:
            ok_res, tok, _rem = reserve_inline_budget(run, len(content), per_call_limit=HARD_BUDGET_CHARS)
            if ok_res:
                settle_inline_budget(run, tok, len(content))

        res_entry = register_context_resource(
            run,
            ref=ref_key,
            role="reference",
            importance="normal",
            version=ver,
            last_accessed_round=round_idx,
            summary=f"技能参考 {target_file} ({len(content)} 字符)",
        )
        if isinstance(res_entry, dict):
            res_entry["loadedInFull"] = True
        touch_resource_access(
            run,
            ref=ref_key,
            version=ver,
            range_pair=(0, len(content)),
            round_idx=round_idx,
            total_chars=len(content),
        )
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

    async def read_resource(args):
        if not isinstance(args, dict) or not isinstance(args.get("resourceId"), str) or not args["resourceId"].strip():
            raise AppError("resource_read 需要非空 resourceId", "INVALID_ARGUMENT")
        rid = args["resourceId"].strip()
        if rid.startswith("skill:"):
            skill_part = rid[len("skill:"):].lstrip("/")
            skill_id, _, rel_path = skill_part.partition("/")
            target_file = rel_path or "SKILL.md"
            raise AppError(
                f"resource_read 仅用于读取统一资源 ID，不支持 skill: 前缀；请改用 skill_read(id={skill_id!r}, file={target_file!r})",
                "INVALID_ARGUMENT",
            )
        return await host(
            "resource.read",
            {
                **artifact_payload(),
                "resourceId": rid,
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
        ("resource_read", read_resource, "按统一资源引用（resourceId + 可选 version）分页或按关键词检索读取资源内容（不支持 skill: 前缀）", _RESOURCE_READ_SCHEMA),
        ("resource_list", list_resources, "列出当前会话与身份作用域内可访问的统一资源清单", _RESOURCE_LIST_SCHEMA),
        ("artifact_write", write_artifact, "向当前会话受控工作区写入文本/Web 文件（支持 utf8/base64 与 append 分段追加，返回 artifact:// 预览地址与 sizeBytes、lineCount、headPreview 回执）；临时脚本请放 .scratch/ 子目录", _ARTIFACT_WRITE_SCHEMA),
        ("artifact_edit", edit_artifact, "对已有文本文件执行精确局部字符串替换，无需全量重写", _ARTIFACT_EDIT_SCHEMA),
        ("artifact_submit", submit_artifact, "将本轮产物目录中的文件或统一资源引用提交给已登记的交付项，返回宿主核验回执。", {"type": "object", "required": ["id"], "additionalProperties": False, "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "resourceRef": _RESOURCE_REF_SCHEMA}}),
        ("artifact_read", read_artifact, "分段读取当前会话工作区中的文本文件", _ARTIFACT_READ_SCHEMA),
        ("artifact_list", list_artifacts, "列出当前会话工作区中已写入的文件", {"type": "object", "properties": {}, "additionalProperties": False}),
        ("doc_read", read_doc, "结构化读取 PDF、Word(.docx)、Excel(.xlsx) 或 PPT(.pptx) 文档内容", _DOC_READ_SCHEMA),
        ("workspace_exec", exec_workspace, "在隔离离线 Python 沙箱运行代码（支持 code 或工作区 entryScript；无外网，每次执行新建工作目录 /work，前序产物若需复用请通过 inputs 挂载并从 /inputs/<name> 读取，本轮输出文件请写到当前目录 ./<name> 并声明 outputs）。适用于数据分析、画图以及生成 Word/PPT/Excel/PDF/数据驱动 HTML。", _WORKSPACE_EXEC_SCHEMA),
        ("skill_read", skill, "按需读取已启用技能的 SKILL.md 或已知的精确文本文件；需跨多篇候选文档做选型摸底或大范围查阅时，优先委派 explore 子代理避免挤占主上下文", _SKILL_READ_SCHEMA),
        ("skill_image_read", read_skill_image, "读取已启用技能目录内的图片样例资源并注册为可引用图片 ID", _SKILL_IMAGE_READ_SCHEMA),
        ("image_crop", crop_image_tool, "按像素或归一化坐标裁剪已加载的参考图/截图局部区域，返回带原图版本与坐标溯源的新 imageId", _IMAGE_CROP_SCHEMA),
    ):
        extra = {"execution": ExecutionPolicy("host")}
        if name in {"skill_read", "resource_read", "resource_list", "artifact_read", "artifact_list", "doc_read"}:
            extra["capabilities"] = {"exploreEligible": True}
        if name in {"artifact_write", "artifact_edit"}:
            extra["capabilities"] = {
                "access": "write",
                "workerWriteDelegatable": True,
                "conditionalWrite": True,
                "resourceNamespace": "workspace",
            }
            extra["effect_type"] = "artifact"
            extra["resolve_write_targets"] = _resolve_artifact_write_targets
        if name == "doc_read":
            extra["execution"] = read_policy
        if name in {"skill_read", "skill_image_read", "image_crop"}:
            extra["execution"] = ExecutionPolicy()
        if name == "skill_read":
            extra["locator_fields"] = ("id", "file", "files")
        if name == "workspace_exec":
            extra["execution"] = ExecutionPolicy("host", track_uncertain_effects=False)
            extra["normalize_result"] = default_workspace_normalize_result
        elif name == "artifact_submit":
            extra["visibility_check"] = lambda r: bool(r.get("deliverables"))
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler, **extra)
