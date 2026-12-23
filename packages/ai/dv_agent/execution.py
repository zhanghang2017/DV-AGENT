"""Protocol-level execution accounting. No application data is interpreted here."""
import copy
import hashlib
import json
import time
import asyncio
import inspect
from uuid import uuid4

from . import deliverables
from .context import now
from .errors import AppError, BudgetExceeded
from .compact import estimate_messages_tokens, estimate_text_tokens

DEFAULT_LIMITS = {"maxActiveMs": 0, "maxModelRequests": 0}
DEFAULT_SAFETY_MAX_REQUESTS = 80
DEFAULT_SAFETY_MAX_ACTIVE_MS = 0
DEFAULT_TOOL_CLEAR = {"toolClearTriggerTokens": 72000, "toolClearKeepRecent": 6, "toolClearMinTokens": 16000}
NOTE_FIELDS = {"goal", "currentStep", "completed", "pending", "blockers", "references"}


async def within_budget(operation, ledger):
    """Check active time while IO is pending; authorization time stays excluded."""
    task = asyncio.ensure_future(operation)
    try:
        while True:
            ledger.check()
            done, _ = await asyncio.wait({task}, timeout=0.25)
            if done:
                ledger.check()
                return await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class SummaryModel:
    """Charge automatic summary requests to the same run ledger."""
    def __init__(self, model, ledger, *, purpose='compaction'):
        self.model, self.ledger, self.purpose = model, ledger, purpose

    async def complete(self, config, key, messages, tools, delta):
        ledger = self.ledger
        ledger.check(model=True)
        record = ledger.model_record(messages, tools)
        record['purpose'] = self.purpose
        ledger.begin(record, 'model')
        kwargs = {}
        params = inspect.signature(self.model.complete).parameters
        if 'on_usage' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs['on_usage'] = lambda usage: ledger.record_usage(record, usage)
        try:
            result = await self.model.complete(config, key, messages, tools, delta, **kwargs)
        except asyncio.CancelledError:
            ledger.finish(record, 'cancelled')
            raise
        except Exception as error:
            ledger.finish(record, exception_status(error), error)
            raise
        else:
            ledger.finish(record, 'succeeded')
            return result


def empty_notes():
    return {"goal": "", "currentStep": "", "completed": [], "pending": [], "blockers": [], "references": []}


def validate_notes(value, chat):
    if not isinstance(value, dict) or set(value) != NOTE_FIELDS:
        raise AppError("任务笔记字段无效")
    if not all(isinstance(value[k], str) for k in ("goal", "currentStep")):
        raise AppError("目标和当前步骤必须是文本")
    for key in ("completed", "pending", "blockers", "references"):
        if not isinstance(value[key], list) or not all(isinstance(v, str) for v in value[key]):
            raise AppError("任务笔记列表必须包含文本")
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 16384:
        raise AppError("任务笔记不得超过 16 KiB")
    ids = {trace["id"] for trace in chat["traces"]}
    invalid = [ref for ref in value["references"] if ref not in ids]
    if invalid:
        raise AppError("任务笔记引用了不存在的工具调用；references 可为空。" + json.dumps(
            {"invalidReferences": invalid, "availableToolCallIds": sorted(ids)}, ensure_ascii=False))
    return copy.deepcopy(value)


class ExecutionLedger:
    def __init__(self, run, settings, clock=None, waiting_source=None):
        self.run, self.clock = run, clock
        self.waiting_source = waiting_source
        self.waiting_origin = waiting_source() if waiting_source else 0
        limits = settings.get("executionLimits") or {}
        self.limits = {key: limits.get(key, default) for key, default in DEFAULT_LIMITS.items()}
        for key, default in DEFAULT_LIMITS.items():
            value = self.limits[key]
            if type(value) is not int or value < 0:
                self.limits[key] = default
        trigger = limits.get("toolClearTriggerTokens", DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"])
        if type(trigger) is not int or (trigger != 0 and not 4000 <= trigger <= 1000000):
            trigger = DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"]
        keep = limits.get("toolClearKeepRecent", DEFAULT_TOOL_CLEAR["toolClearKeepRecent"])
        if type(keep) is not int or not 0 <= keep <= 50:
            keep = DEFAULT_TOOL_CLEAR["toolClearKeepRecent"]
        min_tokens = limits.get("toolClearMinTokens", DEFAULT_TOOL_CLEAR["toolClearMinTokens"])
        if type(min_tokens) is not int or not 1000 <= min_tokens <= 500000:
            min_tokens = DEFAULT_TOOL_CLEAR["toolClearMinTokens"]
        self.tool_clear = {"trigger": trigger, "keep": keep, "clear_at_least": min_tokens}
        self.tool_clear_overrides = {
            "trigger": trigger,
            "keep": keep,
            "clear_at_least": min_tokens,
            "explicit_trigger": "toolClearTriggerTokens" in limits and limits["toolClearTriggerTokens"] != DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"],
            "explicit_keep": "toolClearKeepRecent" in limits and limits["toolClearKeepRecent"] != DEFAULT_TOOL_CLEAR["toolClearKeepRecent"],
            "explicit_min": "toolClearMinTokens" in limits and limits["toolClearMinTokens"] != DEFAULT_TOOL_CLEAR["toolClearMinTokens"],
        }
        run["executionLimits"] = self.limits.copy()
        run["metrics"] = {"modelMs": 0, "toolMs": 0, "authorizationMs": 0, "modelRequests": 0, "toolCalls": 0, "systemPreloads": 0}
        run["descendantMetrics"] = {}
        run["modelRequests"] = []
        self.starts, self.failures = {}, {}
        self.tool_consecutive_failures = {}
        self.disabled_tools = set()
        self.waiting_since = None
        self.authorization_ms = 0
        self.origin = time.monotonic()
        self.last_tool_identity = None
        self.tool_streak = 0
        self.watermark_notified = False
        self.parallel_calls = 0
        self.first_artifact_request_base = None
        self.post_artifact_request_base = None
        self.post_artifact_window = 5
        self.post_artifact_max_window = 10
        self.max_parallel_calls = 3
        self.scratch_churn = 0
        self.last_prompt_tokens = 0
        self.last_message_count = 0
        self.has_mutated = False
        self.read_only_rounds = 0
        self.read_only_pacing_notified = False
        self.read_only_pacing_level = 0
        self.post_mutation_stall_notified = False

    def waiting_ms(self):
        inherited = max(0, self.waiting_source() - self.waiting_origin) if self.waiting_source else 0
        return inherited + self.authorization_ms + (max(0, time.monotonic() - self.waiting_since) * 1000 if self.waiting_since is not None else 0)

    def permission(self, waiting):
        if waiting and self.waiting_since is None:
            self.waiting_since = time.monotonic()
        elif not waiting and self.waiting_since is not None:
            self.authorization_ms = self.waiting_ms()
            self.waiting_since = None
        self.run["metrics"]["authorizationMs"] = int(self.waiting_ms())

    def active_ms(self):
        if self.clock:
            self.run["timing"] = self.clock.snapshot(self.run["status"])
            return self.run["timing"]["elapsedMs"]
        return max(0, (time.monotonic() - self.origin) * 1000 - self.waiting_ms())

    def check(self, *, model=False):
        if self.limits["maxActiveMs"] and self.active_ms() >= self.limits["maxActiveMs"]:
            raise BudgetExceeded("有效执行时限已用尽")
        if model and self.limits["maxModelRequests"] and self.run["metrics"]["modelRequests"] >= self.limits["maxModelRequests"]:
            raise BudgetExceeded("模型请求次数已用尽")

    def begin(self, record, kind):
        record.update(startedAt=now(), invocationStatus="running")
        self.starts[record["id"]] = (time.monotonic(), self.waiting_ms(), kind)
        self.run["metrics"]["modelRequests" if kind == "model" else "toolCalls"] += 1

    def finish(self, record, status, error=None):
        started, waiting, kind = self.starts.pop(record["id"])
        wall = max(0, (time.monotonic() - started) * 1000)
        auth = max(0, self.waiting_ms() - waiting)
        elapsed = max(0, wall - auth)
        record.update(endedAt=now(), durationMs=int(elapsed), authorizationMs=int(auth), wallMs=int(wall), invocationStatus=status)
        if error is not None:
            record["errorCode"] = getattr(error, "code", type(error).__name__)
        if status in ("timeout", "cancelled"):
            if record.get("effectCertainty") == "not_applied":
                record["resultState"] = "none"
            elif record.get("executionPhase") == "committed":
                record["resultState"] = "applied"
            else:
                record.setdefault("resultState", "unknown")
        self.run["metrics"][kind + "Ms"] += int(elapsed)

    def model_record(self, messages=(), tools=()):
        # Estimate text separately from image allowances; never persist request bodies.
        text_messages, images = [], 0
        for message in messages:
            content = message.get('content')
            if isinstance(content, list):
                images += sum(part.get('type') == 'image_url' for part in content)
                message = {**message, 'content': [part for part in content if part.get('type') == 'text']}
            text_messages.append(message)
        record = {"id": "model_" + uuid4().hex, "runId": self.run["runId"],
                  "inputTextTokensEstimate": estimate_messages_tokens(text_messages) + (estimate_text_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0),
                  "inputImageCount": images}
        self.run["modelRequests"].append(record)
        return record

    def record_usage(self, record, usage):
        if not isinstance(usage, dict):
            return
        for key in ("promptTokens", "completionTokens", "cachedTokens"):
            val = usage.get(key)
            if type(val) is int and val >= 0:
                prev = record.get(key)
                record[key] = val
                if key in ("promptTokens", "completionTokens", "cachedTokens"):
                    delta_val = val - (prev if type(prev) is int else 0)
                    self.run["metrics"][key] = self.run["metrics"].get(key, 0) + delta_val

    def _call_key(self, identity, args):
        raw = json.dumps([identity, args], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def check_call_circuit(self, identity, args):
        if identity in self.disabled_tools:
            return "熔断拦截：该工具连续失败次数过多，本轮已停用。请改用其他方式或向用户汇报当前进度。"
        key = self._call_key(identity, args)
        if self.failures.get(key, 0) >= 4:
            return "熔断拦截：相同工具与参数已连续失败 4 次，已阻止重复执行。请更换方案/参数，或向用户说明阻塞原因。"
        return None

    _PARAM_ERROR_CODES = frozenset({
        "INVALID_ARGUMENT",
        "INVALID_TOOL_ARGS",
        "IMAGE_REF_NOT_FOUND",
        "ATTACHMENT_NOT_FOUND",
        "TOOL_DEFERRED_NOT_ACTIVATED",
    })

    def record_call_outcome(self, identity, args, failed, *, error_code=None):
        key = self._call_key(identity, args)
        self.failures[key] = self.failures.get(key, 0) + 1 if failed else 0
        norm_code = str(error_code or "").strip().upper()
        if failed:
            if norm_code in self._PARAM_ERROR_CODES:
                # Parameter/reference mistakes should block the repeated (tool, args) pair
                # without prematurely disabling the entire tool for valid arguments.
                newly_disabled = False
            else:
                self.tool_consecutive_failures[identity] = self.tool_consecutive_failures.get(identity, 0) + 1
                newly_disabled = self.tool_consecutive_failures[identity] == 6
                if self.tool_consecutive_failures[identity] >= 6:
                    self.disabled_tools.add(identity)
        else:
            self.tool_consecutive_failures[identity] = 0
            newly_disabled = False
        return {"repeat_warning": self.failures[key] == 3, "tool_disabled": newly_disabled}

    def repeat_notice(self, identity, args, failed):
        return self.record_call_outcome(identity, args, failed)["repeat_warning"]

    def record_tool_streak(self, identity, args=None):
        streak_key = self._call_key(identity, args) if identity == "workspace_exec" and args is not None else identity
        if self.last_tool_identity in ("browser_evaluate", "browser_eval") and streak_key in (
            "browser_take_screenshot",
            "browser_snapshot",
            "browser_screenshot",
            "browser_read",
        ):
            return False
        if streak_key == self.last_tool_identity:
            self.tool_streak += 1
        else:
            self.last_tool_identity = streak_key
            self.tool_streak = 1
        return self.tool_streak in (6, 12)

    def _has_missing_deliverables(self) -> bool:
        summary = deliverables.summary(self.run)
        return bool(summary and summary.get("missing"))

    def _has_unfinished_todos(self) -> bool:
        todos = self.run.get("todos") or []
        return any(isinstance(t, dict) and t.get("status") in ("pending", "in_progress") for t in todos)

    def mark_artifact_written(self):
        if self._has_missing_deliverables():
            return
        reqs = self.run["metrics"]["modelRequests"]
        if self.first_artifact_request_base is None:
            self.first_artifact_request_base = reqs
        self.post_artifact_request_base = reqs

    def check_parallel_quota(self):
        limit = 2 if self.post_artifact_request_base is not None else self.max_parallel_calls
        if self.parallel_calls >= limit:
            return (
                f"当前任务并发子任务扇出次数已达上限（{limit} 轮），"
                "请基于已有调研结果直接整理、局部修订并收敛交付，避免继续重复并发调研。"
            )
        return None

    def record_parallel_call(self):
        self.parallel_calls += 1

    def record_scratch_activity(self, tool_name: str, args=None):
        if self.post_artifact_request_base is not None:
            return
        if tool_name == "workspace_exec":
            self.scratch_churn += 1
        elif tool_name in ("artifact_write", "artifact_edit") and isinstance(args, dict):
            name = str(args.get("name") or "").lstrip("/")
            if name.startswith(".scratch/"):
                self.scratch_churn += 1

    def should_soft_land(self):
        reason, _code = self.soft_land_info()
        return reason

    def soft_land_info(self):
        max_reqs = self.limits["maxModelRequests"]
        max_ms = self.limits["maxActiveMs"]
        is_worker = bool(self.run.get("parentRunId"))
        effective_max_reqs = max_reqs if (max_reqs > 0 or is_worker) else DEFAULT_SAFETY_MAX_REQUESTS
        effective_max_ms = max_ms if max_ms > 0 else 0
        if effective_max_reqs > 1 and self.run["metrics"]["modelRequests"] >= effective_max_reqs - 1:
            return "单次任务执行轮数即将达到上限，请基于已有结果向用户完整总结当前进度与后续建议。", "budget_requests"
        if effective_max_ms:
            reserve = min(45_000, max(15_000, int(effective_max_ms * 0.35)))
            if self.active_ms() >= max(10_000, effective_max_ms - reserve):
                return "有效执行时间即将到达上限，请基于已有结果向用户完整总结当前进度与后续建议。", "budget_time"
        if self.tool_streak >= 14:
            return "同一工具连续调用轮次过多且可能处于停滞状态，请立即汇总已验证信息并结束本轮。", "tool_streak"
        if (
            self.post_artifact_request_base is not None
            and not self.run.get("parentRunId")
            and not self._has_missing_deliverables()
            and not self._has_unfinished_todos()
            and (
                self.run["metrics"]["modelRequests"] - self.post_artifact_request_base >= self.post_artifact_window
                or (
                    self.first_artifact_request_base is not None
                    and self.run["metrics"]["modelRequests"] - self.first_artifact_request_base >= self.post_artifact_max_window
                )
            )
        ):
            return "正式交付产物已生成且写后复核/微调轮次已达收敛窗口上限，请立即完成最终总结并结束本轮。", "deliverable_ready"
        return None, None

    def update_token_anchor(self, prompt_tokens: int, message_count: int):
        if type(prompt_tokens) is int and prompt_tokens > 0 and message_count > 0:
            self.last_prompt_tokens = prompt_tokens
            self.last_message_count = message_count

    def reset_token_anchor(self):
        self.last_prompt_tokens = 0
        self.last_message_count = 0

    def estimate_with_anchor(self, messages: list[dict]) -> int:
        if self.last_prompt_tokens > 0 and 0 < self.last_message_count <= len(messages):
            return self.last_prompt_tokens + estimate_messages_tokens(messages[self.last_message_count:])
        return estimate_messages_tokens(messages)

    def record_round_progress(self, *, mutated: bool) -> None:
        if mutated:
            self.has_mutated = True
            self.read_only_rounds = 0
            self.post_mutation_stall_notified = False
        else:
            self.read_only_rounds += 1

    def check_budget_watermark(self):
        if self.watermark_notified:
            return None
        max_ms = self.limits["maxActiveMs"]
        max_reqs = self.limits["maxModelRequests"]
        if (max_ms and self.active_ms() >= int(max_ms * 0.8)) or (
            max_reqs and self.run["metrics"]["modelRequests"] >= int(max_reqs * 0.8)
        ):
            self.watermark_notified = True
            return "当前执行预算（时长或请求次数）已使用超过 80%。请停止局部微调或重复试探，优先完成必要校验并汇总当前已验证结果结束。"
        return None


def exception_status(error):
    if isinstance(error, TimeoutError) or getattr(error, "code", "") in ("TOOL_TIMEOUT", "MCP_TIMEOUT", "EVAL_TIMEOUT", "EVAL_RESULT_TIMEOUT"):
        return "timeout"
    return "failed"
