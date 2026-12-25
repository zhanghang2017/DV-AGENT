"""Structured conversation intent classification and toolless research planning."""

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


def extract_explicit_urls(text: str) -> list[str]:
    """Extract explicit HTTP(S) URLs mentioned by the user."""
    if not isinstance(text, str) or not text:
        return []
    urls = []
    for match in re.findall(r"https?://[^\s<>\"'\]\)]+", text, re.I):
        cleaned = match.rstrip(".,;:!?。，；：！？")
        if cleaned not in urls:
            urls.append(cleaned)
    return urls


_RESEARCH_EXPLICIT_RE = re.compile(
    r"(?:deep\s*research|附上来源|附来源|附带来源|带引用|注明来源|附官方出处|官方出处|with\s+sources?|with\s+citations?)",
    re.I,
)
_RESEARCH_LOOKUP_RE = re.compile(r"(?:查一下|查阅|调研|深挖|官方|公报|\bresearch\b|\blook\s+up\b|https?://)", re.I)
_RESEARCH_SYNTHESIS_RE = re.compile(r"(?:对比|比较|区别|差异|变化|对比表|\bcompare\b|\bdifference\b)", re.I)


def should_classify_intent(user_text: str) -> bool:
    """Fast structural filter: only invoke the intent classifier when external-research signals are present."""
    if not isinstance(user_text, str):
        return False
    text = user_text.strip()
    if not text or text.startswith("/"):
        return False
    if _RESEARCH_EXPLICIT_RE.search(text):
        return True
    return bool(_RESEARCH_LOOKUP_RE.search(text) and _RESEARCH_SYNTHESIS_RE.search(text))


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


def _extract_json_object(raw: str) -> dict | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = extract_fenced_json(raw)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, json.JSONDecodeError):
        pass
    text = raw.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


async def _complete_json(model_client: Any, model: dict, api_key: str, messages: list[dict]) -> Any:
    async def ignore(_):
        pass

    try:
        return await model_client.complete(
            model,
            api_key,
            messages,
            [],
            ignore,
            response_format={"type": "json_object"},
        )
    except TypeError:
        return await model_client.complete(model, api_key, messages, [], ignore)


async def classify_conversation_intent(
    model_client: Any,
    model: dict,
    api_key: str,
    user_text: str,
    tab_url: str | None = None,
) -> dict[str, Any]:
    """Classify a normal conversation turn into current_page, qa_or_quick, or public_research."""
    explicit_urls = extract_explicit_urls(user_text)
    messages = [
        {
            "role": "system",
            "content": (
                "你是任务路由分类器。请根据用户输入和当前标签页 URL，判断应进入哪种执行路径，仅输出 JSON 对象：\n"
                "Use open_site for an explicit request to display a website and external_lookup for ordinary external data gathering.\n"
                '{"intent":"current_page|qa_or_quick|public_research|external_lookup|open_site","reason":"简短原因"}\n'
                "判定规则：\n"
                "1. current_page：用户明确针对当前打开的网页提问、总结、提取、整理笔记或操作当前页面。\n"
                "2. public_research：用户要求查阅外部公开网站、官方资料或多来源信息，并进行对比、综合分析、整理对照或要求附上来源引用。\n"
                "3. qa_or_quick：纯知识问答、概念解释、代码编写或无需联网深度调研的快速回答。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "userText": user_text,
                    "currentTabUrl": tab_url or "",
                    "explicitUrls": explicit_urls,
                },
                ensure_ascii=False,
            ),
        },
    ]

    try:
        result = await _complete_json(model_client, model, api_key, messages)
        parsed = _extract_json_object(str(result.get("content") or ""))
        intent = (parsed or {}).get("intent")
        if intent in ("current_page", "qa_or_quick", "public_research", "external_lookup", "open_site"):
            return {
                "intent": intent,
                "explicitUrls": explicit_urls,
                "reason": str((parsed or {}).get("reason") or ""),
            }
    except Exception:
        pass
    return {"intent": "qa_or_quick", "explicitUrls": explicit_urls, "reason": "fallback"}


async def draft_research_plan(
    model_client: Any,
    model: dict,
    api_key: str,
    user_text: str,
    explicit_urls: list[str] | None = None,
    feedback: str = "",
) -> dict[str, Any]:
    """Generate a research plan and candidate public origins without any bound tools."""
    explicit_origins: list[str] = []
    for u in explicit_urls or []:
        origin = normalize_public_origin(u)
        if origin and origin not in explicit_origins:
            explicit_origins.append(origin)

    messages = [
        {
            "role": "system",
            "content": (
                "你是公开网页调研规划器（当前不联网，不可调用任何工具）。"
                "请根据用户问题提出待确认的调研计划与候选公开网站来源（1 到 12 个标准端口 HTTP(S) 源站）。\n"
                "若用户已指定具体页面或站点，必须包含对应源站；若无法形成任何有效公开网站来源，请设置 needsUserSources=true。\n"
                "仅输出 JSON 对象：\n"
                '{"summary":"调研目标一句话总结","steps":["步骤1","步骤2"],"researchOrigins":["<https://origin>"],"needsUserSources":false,"message":""}'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "userText": user_text,
                    "explicitUrls": explicit_urls or [],
                    "explicitOrigins": explicit_origins,
                    **({"feedback": feedback} if feedback else {}),
                },
                ensure_ascii=False,
            ),
        },
    ]

    result = await _complete_json(model_client, model, api_key, messages)
    parsed = _extract_json_object(str(result.get("content") or "")) or {}
    if parsed.get("needsUserSources") and not explicit_origins:
        return {
            "needsUserSources": True,
            "message": str(parsed.get("message") or "请补充要查阅的公开网站或具体页面链接，以便我为您确认来源后开始调研。"),
        }

    origins: list[str] = list(explicit_origins)
    raw_origins = parsed.get("researchOrigins")
    if isinstance(raw_origins, list):
        for item in raw_origins:
            origin = normalize_public_origin(item)
            if origin and origin not in origins:
                origins.append(origin)
    origins = origins[:12]
    if not origins:
        return {
            "needsUserSources": True,
            "message": "未能确定可核查的公开网站来源，请补充目标站点或具体页面链接后再试。",
        }

    raw_steps = parsed.get("steps")
    steps: list[dict[str, str]] = []
    if isinstance(raw_steps, list):
        for s in raw_steps[:12]:
            title = s.get("title") if isinstance(s, dict) else s
            if isinstance(title, str) and title.strip():
                steps.append({"id": str(len(steps) + 1), "title": title.strip()})
    if not steps:
        steps = [
            {"id": "1", "title": "在已确认来源站点检索并读取目标页面正文"},
            {"id": "2", "title": "核对关键事实与差异，整理带来源引用的报告"},
        ]

    summary = str(parsed.get("summary") or "").strip() or f"围绕「{user_text[:60]}」开展公开网页调研"
    return {
        "needsUserSources": False,
        "summary": summary,
        "steps": steps,
        "researchOrigins": origins,
    }
