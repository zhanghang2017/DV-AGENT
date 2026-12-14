from pathlib import Path
import uuid
import yaml
from .errors import AppError


def _suggest_skill_files(root: Path, requested: str, base_root: Path | None = None, limit: int = 5):
    """Return likely relative file paths inside the skill directory for self-recovery."""
    rel_base = base_root or root
    target_name = Path(requested).name.lower() if requested else ""
    exact_name_matches = []
    partial_matches = []
    fallback_files = []
    try:
        for idx, path in enumerate(root.rglob("*")):
            if idx >= 400:
                break
            if not path.is_file() or any(part.startswith(".") for part in path.relative_to(rel_base).parts):
                continue
            rel = path.relative_to(rel_base).as_posix()
            if target_name and path.name.lower() == target_name:
                exact_name_matches.append(rel)
            elif target_name and target_name in rel.lower():
                partial_matches.append(rel)
            elif len(fallback_files) < limit:
                fallback_files.append(rel)
    except OSError:
        return []
    combined = exact_name_matches + partial_matches + (fallback_files if not (exact_name_matches or partial_matches) else [])
    return combined[:limit]


def read_skill(directory, file="SKILL.md"):
    try:
        root = Path(directory).resolve(strict=True)
    except OSError:
        raise AppError("技能目录不存在或无法访问") from None
    try:
        candidate = root / str(file or "SKILL.md")
        resolved_candidate = candidate.resolve(strict=False)
    except (OSError, ValueError, TypeError):
        raise AppError(f"技能资源路径无效: {file}") from None
    if not resolved_candidate.is_relative_to(root):
        raise AppError("只能读取技能目录内的文本资源")
    try:
        target = candidate.resolve(strict=True)
    except FileNotFoundError:
        suggestions = _suggest_skill_files(root, str(file or ""))
        hint = f"；可尝试: {', '.join(suggestions)}" if suggestions else ""
        raise AppError(f"技能资源不存在: {file}{hint}") from None
    except (OSError, ValueError, TypeError):
        raise AppError(f"技能资源路径无效: {file}") from None
    if not target.is_relative_to(root):
        raise AppError("只能读取技能目录内的文本资源")
    if target.is_dir():
        suggestions = _suggest_skill_files(target, "", base_root=root)
        hint = f"；目录下可用资源: {', '.join(suggestions)}" if suggestions else ""
        raise AppError(f"目标是目录而非文件: {file}{hint}") from None
    if target.stat().st_size > 100000:
        raise AppError("技能文件超过 100 KB，请拆分内容")
    try:
        text = target.read_text(encoding="utf-8-sig")
    except UnicodeError:
        raise AppError(f"技能文件文本编码不是有效的 UTF-8: {file}") from None
    except OSError:
        raise AppError(f"技能文件无法读取: {file}") from None
    if "\0" in text:
        raise AppError("只支持文本资源")
    return text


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
