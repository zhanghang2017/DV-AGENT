"""Load declarative skills and resolve the inputs to their MCP workflows."""
from dataclasses import dataclass, field
import json
import re
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit

from .errors import AppError
from .skills import parse_skill_document, read_skill


LINK = re.compile(r"https?://[^\s<>`\[\]()\"'，。！？；：、（）【】《》“”‘’]+", re.I)
REQUEST_LINK = re.compile(rf"\[[^\]\n]*\]\(\s*<?{LINK.pattern}>?\s*\)|{LINK.pattern}", re.I)
TRIGGER_FIELDS = ("question", "subject", "detail", "current_tab", "exclude")


@dataclass
class SkillDefinition:
    record: dict
    text: str | None = None
    body: str = ""
    workflow: dict | None = None
    triggers: dict = field(default_factory=dict)
    error: str = ""

    def summary(self):
        keys = ("id", "directory", "name", "description", "command", "serviceId", "requiresCredentials")
        return {**{key: self.record[key] for key in keys if key in self.record}, "error": self.error}

    def require_valid(self):
        if self.error:
            raise AppError(self.error)


@dataclass
class WorkflowCall:
    tool: str
    args: dict
    max_pages: int | None = None
    lookup: dict | None = None
    target_name: str | None = None


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def require_fields(value, fields, label):
    if not isinstance(value, dict) or not all(nonempty(value.get(key)) for key in fields):
        raise AppError(f"{label} 声明无效")


def workflow_args(value, label):
    if not isinstance(value, dict) or not all(nonempty(key) for key in value):
        raise AppError(f"{label} 必须是对象")
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise AppError(f"{label} 必须是有效的 JSON 值") from None


def parse_workflow(value, policy):
    require_fields(value, ("server", "tool"), "workflow")
    workflow_args(value.get("args", {}), "workflow.args")
    url = value.get("url")
    if url is not None:
        require_fields(url, ("argument",), "workflow.url")
        for key in ("origins", "path_prefixes"):
            items = url.get(key, [])
            if not isinstance(items, list) or not all(nonempty(item) for item in items):
                raise AppError(f"workflow.url.{key} 必须是字符串列表")
        if "missing" in url and not nonempty(url["missing"]):
            raise AppError("workflow.url.missing 必须是文本")
    selection = value.get("select")
    if selection is not None:
        require_fields(selection, ("query", "tool"), "workflow.select")
        if url is None:
            raise AppError("workflow.select 需要声明 URL 来源")
        workflow_args(selection.get("args", {}), "workflow.select.args")
        if "max_pages" in selection and (type(selection["max_pages"]) is not int or not 1 <= selection["max_pages"] <= 500):
            raise AppError("workflow.select.max_pages 必须是 1–500 的整数")
    detail = value.get("detail")
    if detail is not None:
        require_fields(detail, ("tool", "intent", "node_id", "linked_node", "node_argument", "items", "root", "name", "id"), "workflow.detail")
        if selection is None:
            raise AppError("workflow.detail 需要声明节点选择工具")
        patterns = detail.get("names")
        if not isinstance(patterns, list) or not patterns or not all(nonempty(pattern) for pattern in patterns):
            raise AppError("workflow.detail.names 必须是正则表达式列表")
        for key in ("intent", "linked_node"):
            re.compile(detail[key], re.I)
        if "exclude_names" in detail:
            if not nonempty(detail["exclude_names"]):
                raise AppError("workflow.detail.exclude_names 必须是正则表达式")
            re.compile(detail["exclude_names"], re.I)
        if "id" not in re.compile(detail["node_id"], re.I).groupindex or any(
            "name" not in re.compile(pattern, re.I).groupindex for pattern in patterns
        ):
            raise AppError("workflow.detail 必须声明 id 和 name 捕获组")
    pagination = value.get("pagination")
    if pagination is not None:
        require_fields(pagination, ("argument", "next"), "workflow.pagination")
        if "truncated" in pagination and not nonempty(pagination["truncated"]):
            raise AppError("workflow.pagination.truncated 必须是字段名")
        if url and pagination["argument"] == url["argument"]:
            raise AppError("分页参数与 URL 参数不能同名")
    names = [value["tool"], *([selection["tool"]] if selection else []), *([detail["tool"]] if detail else [])]
    if detail and (pagination is None or detail["node_argument"] in (url["argument"], pagination["argument"])):
        raise AppError("workflow.detail 需要独立的节点参数和分页配置")
    if policy and (value["server"] != policy["server"] or any(name not in policy["tools"] for name in names)):
        raise AppError("workflow 声明了此内置技能不允许使用的工具")
    return value


def load_skill(record, text=None):
    skill = SkillDefinition(record.copy())
    try:
        skill.text = read_skill(record["directory"]) if text is None else text
        meta, skill.body = parse_skill_document(skill.text)
        if record.get("builtin"):
            require_fields(meta, ("name", "description", "command"), "技能")
            command = meta["command"]
            if not re.fullmatch(r"/[a-z][a-z0-9_-]{0,39}", command, re.I | re.ASCII):
                raise AppError("command 必须是有效的斜杠命令")
            skill.record.update({key: meta[key] for key in ("name", "description", "command")})
        if "workflow" in meta or record.get("policy"):
            skill.workflow = parse_workflow(meta.get("workflow"), record.get("policy"))
            if not skill.body:
                raise AppError("工作流技能需要 SKILL.md 正文")
        if record.get("builtin") and "triggers" in meta:
            triggers = meta["triggers"]
            require_fields(triggers, TRIGGER_FIELDS, "triggers")
            if not skill.workflow or not skill.workflow.get("url"):
                raise AppError("自动触发需要声明工作流 URL 来源")
            skill.triggers = {key: re.compile(triggers[key], re.I) for key in TRIGGER_FIELDS}
    except AppError as error:
        skill.error = f'{skill.record["name"]}不可用：{error}'
    except (re.error, OverflowError, RecursionError):
        skill.error = f'{skill.record["name"]}不可用：触发条件不是有效的正则表达式'
    return skill


def matching_url(value, rule):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if not url.hostname or url.username is not None or url.password is not None:
            return None
        origin = f"{url.scheme}://{url.netloc.lower()}"
        origins, prefixes = rule.get("origins", []), rule.get("path_prefixes", [])
        if (url.scheme in ("https", "http") and (not origins or origin in origins)
                and (not prefixes or any(url.path.lower().startswith(prefix.lower()) and len(url.path) > len(prefix) for prefix in prefixes))):
            return value
    except ValueError:
        pass
    return None


def link_inputs(text, tab_url, rule):
    candidates = LINK.findall(text)
    url = next((match for value in candidates
                if (match := matching_url(value.rstrip(".,!?;:").replace(r"\&", "&"), rule))), None)
    current = matching_url(tab_url, rule) if not candidates else None
    return url, current


def request_text(text):
    request = re.sub(r"^\s*/[a-z][\w-]*(?:\s+|$)", "", REQUEST_LINK.sub("", text), flags=re.I)
    return request.strip(" \t\r\n[]()<>：:")


def skill_excludes_request(skill, text):
    exclude = skill.triggers.get("exclude")
    return bool(exclude and exclude.search(request_text(text)))


def matches_skill(skill, text, tab_url):
    if skill_excludes_request(skill, text):
        return False
    command = skill.record.get("command")
    if command and re.match(re.escape(command) + r"(?:\s|$)", text.strip(), re.I):
        return True
    triggers = skill.triggers
    if skill.error or not triggers:
        return False
    request = request_text(text)
    url, current = link_inputs(text, tab_url, skill.workflow["url"])
    detail = triggers["detail"].search(request)
    current_request = current and (detail or triggers["current_tab"].fullmatch(request))
    read_request = triggers["question"].search(request) or (url and detail)
    return bool(read_request and (url or triggers["subject"].search(request) or current_request))


def workflow_call(workflow, text, tab_url):
    call = WorkflowCall(workflow["tool"], dict(workflow.get("args", {})))
    rule = workflow.get("url")
    if not rule:
        return call
    url, current = link_inputs(text, tab_url, rule)
    url = url or current
    if not url:
        raise AppError(rule.get("missing", "请提供工作流所需的链接"))
    call.args[rule["argument"]] = url
    selection = workflow.get("select")
    has_node = selection and parse_qs(urlsplit(url).query).get(selection["query"])
    detail = workflow.get("detail")
    request = request_text(text)
    if detail and re.search(detail["intent"], request, re.I):
        ids = {match["id"] for match in re.finditer(detail["node_id"], request, re.I) if match["id"]}
        if len(ids) == 1:
            return WorkflowCall(detail["tool"], {**call.args, detail["node_argument"]: ids.pop()})
        if has_node and not ids:
            if re.search(detail["linked_node"], request, re.I):
                return WorkflowCall(detail["tool"], call.args)
            for pattern in detail["names"]:
                match = re.search(pattern, request, re.I)
                if not match or not match["name"]:
                    continue
                target = match["name"].strip(" \t\"'“”‘’「」『』【】")
                if target and not re.fullmatch(detail.get("exclude_names", r"(?!)"), target, re.I):
                    call.lookup, call.target_name = detail, target
                    break
    if has_node:
        call.tool, call.max_pages = selection["tool"], selection.get("max_pages")
        call.args = {**selection.get("args", {}), **call.args}
    return call


def workflow_targets(lookup, target_name, pages):
    def normalize_name(value):
        return " ".join(normalize("NFKC", value).split()).casefold()

    normalized = normalize_name(target_name)
    ids = set()
    for page in pages:
        items = page.get(lookup["items"]) if isinstance(page, dict) else None
        root = page.get(lookup["root"]) if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise AppError("工作流定位工具未返回节点列表")
        for item in [root, *items]:
            if not isinstance(item, dict):
                continue
            name, identifier = item.get(lookup["name"]), item.get(lookup["id"])
            if isinstance(name, str) and nonempty(identifier) and normalize_name(name) == normalized:
                ids.add(identifier)
    return ids


def resolved_workflow_call(workflow, call, target_id):
    url_argument = workflow["url"]["argument"]
    args = {**workflow.get("args", {}), url_argument: call.args[url_argument], call.lookup["node_argument"]: target_id}
    return WorkflowCall(call.lookup["tool"], args)


class SkillWorkflowService:
    """Stateless skill matching, preloading, pagination, targeting, and budget-scoped workflow runner."""

    @staticmethod
    def skill_record(*, builtin_skills: dict, settings: dict, identifier, require_enabled: bool):
        if isinstance(identifier, str) and identifier in builtin_skills:
            return builtin_skills[identifier].record
        record = next((skill for skill in settings["skills"] if skill["id"] == identifier), None)
        if not record:
            raise AppError("所选技能已移除，请重新选择")
        if require_enabled and not record.get("enabled"):
            raise AppError("所选技能已停用，请重新选择或前往设置启用")
        return record

    def resolve_skill(self, *, builtin_skills: dict, settings: dict, selection, text: str, tab_url):
        if selection is not None:
            if not isinstance(selection, dict) or not isinstance(selection.get("text"), str):
                raise AppError("无效的技能选择")
            record = self.skill_record(builtin_skills=builtin_skills, settings=settings, identifier=selection.get("id"), require_enabled=True)
            skill = load_skill(record, selection["text"])
            return None if skill_excludes_request(skill, text) else skill
        return next((skill for skill in builtin_skills.values() if matches_skill(skill, text, tab_url)), None)

    @staticmethod
    def record_skill(context) -> None:
        from uuid import uuid4
        skill, run, chat = context.skill, context.run, context.chat
        call_id = "skill_" + uuid4().hex
        arguments = json.dumps({"id": skill.record["id"], "file": "SKILL.md"}, ensure_ascii=False)
        chat["messages"].extend([
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": call_id, "type": "function", "function": {"name": "skill_read", "arguments": arguments}
            }]},
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps(
                {"text": skill.body if skill.workflow else skill.text}, ensure_ascii=False
            )},
        ])
        from .context import now
        ts = now()
        chat["traces"].append({
            "id": call_id, "runId": run["runId"], "name": "skill_read", "target": run["tabId"],
            "status": "已完成", "detail": "已读取技能的 SKILL.md", "source": "system_preload",
            "invocationStatus": "succeeded", "reportedError": False, "arguments": arguments,
            "startedAt": ts, "endedAt": ts, "durationMs": 0, "wallMs": 0,
        })
        run["metrics"]["systemPreloads"] += 1

    async def run_workflow(self, context, workflow: dict, *, session, config, mcp, host, mcp_service) -> str:
        from .model import DEFAULT_CONTEXT_WINDOW

        call = workflow_call(workflow, context.user_text, context.tab_url)
        reference = workflow["server"]
        server_cfg = mcp.config(reference) if context.skill.record.get("policy") else mcp.workflow_server(reference)
        await mcp.require_enabled(server_cfg)
        server = server_cfg["id"]
        await mcp.connect(server)
        budget = (context.model.get("contextWindow") or DEFAULT_CONTEXT_WINDOW) // 2
        pagination = workflow.get("pagination")
        pages, coverage, remaining = await self._run_pages(
            context, server, call, pagination, budget,
            session=session, config=config, mcp=mcp, host=host, mcp_service=mcp_service,
        )
        if not call.lookup:
            return coverage
        if coverage:
            return coverage + " 定位范围不完整，无法确认目标唯一。请让用户提供该模块的节点链接或节点 ID。"
        targets = workflow_targets(call.lookup, call.target_name, pages)
        if len(targets) != 1:
            reason = "有多个同名节点" if targets else "未找到该名称的节点"
            return f"布局中{reason}。请让用户确认目标并提供模块节点链接或节点 ID。"
        if remaining <= 0:
            return "已定位目标，但本轮上下文预算不足以深读。请说明范围并请用户用模块节点链接继续。"
        detail = resolved_workflow_call(workflow, call, targets.pop())
        _, coverage, _ = await self._run_pages(
            context, server, detail, pagination, remaining,
            session=session, config=config, mcp=mcp, host=host, mcp_service=mcp_service,
        )
        return coverage

    async def _run_pages(self, context, server: str, call, pagination, budget: int, *, session, config, mcp, host, mcp_service):
        from .tool_registry import tool_limit

        name, args = call.tool, dict(call.args)
        entry = next((item for item in mcp.tools() if item["server"] == server and item["original"] == name), None)
        if not entry:
            raise AppError(f"MCP 服务未提供工作流所需的工具 {name}")
        if entry.get("classification") != "readonly":
            raise AppError("技能工作流仅可调用已确认的只读工具", "TOOL_NOT_ALLOWED")
        limit = tool_limit(config.settings, entry["limitKey"], entry["original"])
        if call.max_pages is not None:
            limit = min(limit, call.max_pages)
        cursors: set[str] = set()
        pages = []
        for _ in range(limit):
            payload, length = await self._run_tool(
                context, server, name, args, authorize=True,
                session=session, mcp=mcp, host=host, mcp_service=mcp_service,
            )
            budget -= length
            if call.lookup:
                pages.append(payload)
            if not pagination:
                return pages, "", budget
            if not isinstance(payload, dict):
                raise AppError("工作流分页需要 MCP 工具返回 JSON 对象")
            cursor = payload.get(pagination["next"])
            if cursor is None or cursor == "":
                coverage = "工具只返回了部分内容，请提示用户选择更小的范围。" if payload.get(pagination.get("truncated")) else ""
                return pages, coverage, budget
            if not isinstance(cursor, str) or cursor == args.get(pagination["argument"]) or cursor in cursors:
                raise AppError("工作流分页返回了无效或重复的游标")
            if length > budget:
                return pages, "只读取了部分内容，已达到本轮模型上下文预算。请在回答中说明范围，并建议缩小读取范围。", budget
            cursors.add(cursor)
            args[pagination["argument"]] = cursor
        return pages, "只读取了部分内容，已达到本轮工具调用上限。请在回答中说明范围，并建议缩小读取范围。", budget

    async def _run_tool(self, context, server: str, name: str, args: dict, *, authorize: bool, session, mcp, host, mcp_service):
        import asyncio
        from uuid import uuid4
        from .compact import estimate_text_tokens
        from .execution import exception_status

        session.execution.check()
        call_id = "workflow_" + uuid4().hex
        chat, run = context.chat, context.run
        trace = {"id": call_id, "runId": run["runId"], "name": name, "target": run["tabId"], "status": "执行中", "detail": ""}
        chat["traces"].append(trace)
        session.execution.begin(trace, "tool")
        chat["messages"].append({"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}
        }]})
        try:
            await session.checkpoint()
            result = await mcp_service.invoke(
                host=host, mcp=mcp, run=run, server=server, name=name, args=args, session=session, authorize=authorize,
            )
            content = result.get("content", [])
            if result.get("isError"):
                trace["reportedError"] = True
                detail = next((part.get("text") for part in content if part.get("type") == "text"), None)
                raise AppError((detail or "工作流工具执行失败")[:2000], "MCP_REPORTED_ERROR")
            payload = result.get("structuredContent", result if "content" not in result else None)
            if payload is None:
                payload = content
                if len(content) == 1 and content[0].get("type") == "text":
                    text_content = content[0]["text"]
                    try:
                        payload = json.loads(text_content)
                    except ValueError:
                        payload = text_content
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if len(text) > 30000:
                raise AppError("工作流工具单次返回数据过大，请缩小读取范围")
            trace.update(status="调用结束", detail="已取得工作流工具结果")
            session.execution.finish(trace, "succeeded")
        except asyncio.CancelledError:
            trace.update(status="已停止", detail="已停止工作流")
            session.execution.finish(trace, "cancelled")
            raise
        except Exception as error:
            detail = str(error) if isinstance(error, AppError) else "工作流工具执行失败，请重试"
            status = exception_status(error)
            trace.update(status="失败", detail=detail)
            session.execution.finish(trace, status, error)
            chat["messages"].append({"role": "tool", "tool_call_id": call_id, "content": json.dumps({"error": detail}, ensure_ascii=False)})
            raise AppError(detail, getattr(error, "code", "APPLICATION_ERROR")) from error
        chat["messages"].append({"role": "tool", "tool_call_id": call_id, "content": text})
        await session.checkpoint()
        return payload, estimate_text_tokens(text)
