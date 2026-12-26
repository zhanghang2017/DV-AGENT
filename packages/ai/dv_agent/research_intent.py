"""Lightweight URL normalization, browser environment routing, and fenced JSON extraction."""

import json
import re
from typing import Any
from urllib.parse import urlsplit


def normalize_public_origin(raw: Any) -> str | None:
    """Validate and normalize a standard-port public HTTP(S) origin."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > 2048:
        return None
    if not re.match(r"^https?://", candidate, re.I):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").strip().lower()
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or "." not in host
            or host.endswith(".")
            or parsed.username
            or parsed.password
            or parsed.port is not None
            or re.search(r"\.(?:local|localhost|internal|test|invalid|home\.arpa)$", host, re.I)
            or re.match(r"^\d+\.\d+\.\d+\.\d+$", host)
        ):
            return None
        ascii_host = host.encode("idna").decode("ascii")
        return f"{parsed.scheme.lower()}://{ascii_host}"
    except (TypeError, ValueError, AttributeError, UnicodeError):
        return None


def browser_environment(text: str) -> str:
    if re.search(r"当前页|本页|这个页面|当前标签|this (?:page|tab)|current (?:page|tab)", text, re.I):
        return "user"
    if re.search(r"^(?:请|帮我|请帮我)?(?:打开|访问)|^(?:please )?open\b", text.strip(), re.I):
        return "open"
    return "work"


def extract_fenced_json(raw: str) -> Any:
    """Parse JSON from raw text or a fenced ```json code block; raises ValueError if invalid."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty output")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.I)
    if fenced:
        return json.loads(fenced.group(1).strip())
    raise ValueError("output is not valid JSON")
