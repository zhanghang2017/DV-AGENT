from pathlib import Path
import uuid
import yaml
from .errors import AppError


def read_skill(directory, file="SKILL.md"):
    try:
        root = Path(directory).resolve(strict=True)
        target = (root / file).resolve(strict=True)
        if not target.is_relative_to(root):
            raise AppError("只能读取技能目录内的文本资源")
        if target.stat().st_size > 100000:
            raise AppError("技能文件超过 100 KB，请拆分内容")
        text = target.read_text(encoding="utf-8-sig")
        if "\0" in text:
            raise AppError("只支持文本资源")
        return text
    except (OSError, UnicodeError, ValueError, TypeError):
        raise AppError("技能文件无法读取，请检查目录和文本编码") from None


def import_skill(directory):
    text = read_skill(directory)
    meta, _ = parse_skill_document(text)
    root = Path(directory).resolve()
    return {"id": str(uuid.uuid4()), "directory": str(root), "name": str(meta.get("name") or root.name), "description": str(meta.get("description") or "本地技能")[:1000], "enabled": True}


def parse_skill_document(text):
    meta = {}
    lines = text.splitlines(keepends=True)
    if lines and lines[0].rstrip("\r\n") == "---":
        try:
            end = next(index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == "---")
            meta = yaml.safe_load("".join(lines[1:end])) or {}
            if not isinstance(meta, dict):
                raise ValueError()
        except (yaml.YAMLError, ValueError, StopIteration, RecursionError):
            raise AppError("SKILL.md 元数据格式无效") from None
        return meta, "".join(lines[end + 1:]).strip()
    return meta, text.strip()
