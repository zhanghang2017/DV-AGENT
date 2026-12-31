"""Protocol-level execution accounting. No application data is interpreted here."""
import copy
import hashlib
import json
import re
import threading
import time
import asyncio
import inspect
from typing import Any
from uuid import uuid4

from . import deliverables
from .context import now
from .errors import AppError, BudgetExceeded
from .compact import estimate_messages_tokens, estimate_text_tokens

DEFAULT_MAX_WAITING_MS = 300_000
DEFAULT_LIMITS = {
    "maxActiveMs": 0,
    "maxModelRequests": 0,
    "maxToolRounds": 0,
    "maxWaitingMs": DEFAULT_MAX_WAITING_MS,
}
DEFAULT_SAFETY_MAX_REQUESTS = 100
MAIN_RESERVED_MODEL_REQUESTS = 2
DEFAULT_TOOL_CLEAR = {"toolClearTriggerTokens": 72000}
NOTE_FIELDS = {"goal", "currentStep", "completed", "pending", "blockers", "references"}
OPTIONAL_NOTE_FIELDS = {"decisions", "openQuestions"}
EXECUTION_FACTS_VERSION = 1
_BLOCKING_FACT_CODES = {
    "TAB_QUARANTINED",
    "TAB_RECOVERING",
    "TOOL_DISABLED",
    "BROWSER_RECHECK_REQUIRED",
    "TOOL_CIRCUIT_OPEN",
}


def stable_prefix_fingerprint(messages: list[dict]) -> str:
    """Compute a deterministic boundary digest for the stable prefix [prompt, *stable_skill_prefix, *history]."""
    h = hashlib.sha256()
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        tool_call_id = str(msg.get("tool_call_id") or "")
        name = str(msg.get("name") or "")
        content = msg.get("content")
        if isinstance(content, str):
            content_sig = f"s:{len(content)}:{hashlib.sha256(content.encode('utf-8', errors='replace')).hexdigest()[:16]}"
        elif isinstance(content, list):
            parts_raw = json.dumps(content, sort_keys=True, ensure_ascii=False, default=str)
            content_sig = f"l:{len(content)}:{hashlib.sha256(parts_raw.encode('utf-8', errors='replace')).hexdigest()[:16]}"
        else:
            content_sig = "n"
        tcs = msg.get("tool_calls") or []
        tc_sig = ""
        if isinstance(tcs, list) and tcs:
            tc_raw = json.dumps(
                [(tc.get("id"), (tc.get("function") or {}).get("name"), (tc.get("function") or {}).get("arguments")) for tc in tcs if isinstance(tc, dict)],
                ensure_ascii=False,
                default=str,
            )
            tc_sig = hashlib.sha256(tc_raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        h.update(f"{role}|{name}|{tool_call_id}|{content_sig}|{tc_sig}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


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
    if not isinstance(value, dict):
        raise AppError("任务笔记字段无效")
    keys = set(value)
    if not NOTE_FIELDS <= keys or not keys <= (NOTE_FIELDS | OPTIONAL_NOTE_FIELDS):
        raise AppError("任务笔记字段无效")
    if not all(isinstance(value[k], str) for k in ("goal", "currentStep")):
        raise AppError("目标和当前步骤必须是文本")
    for key in ("completed", "pending", "blockers", "references"):
        if not isinstance(value[key], list) or not all(isinstance(v, str) for v in value[key]):
            raise AppError("任务笔记列表必须包含文本")
    if "decisions" in value:
        decs = value["decisions"]
        if not isinstance(decs, list) or len(decs) > 30:
            raise AppError("decisions 必须为最多 30 项的数组")
        for item in decs:
            if not isinstance(item, dict) or not isinstance(item.get("choice"), str) or not item["choice"].strip():
                raise AppError("每条 decision 必须包含非空 choice")
            if "rationale" in item and not isinstance(item["rationale"], str):
                raise AppError("decision.rationale 必须为文本")
    if "openQuestions" in value:
        oqs = value["openQuestions"]
        if not isinstance(oqs, list) or len(oqs) > 30:
            raise AppError("openQuestions 必须为最多 30 项的数组")
        for item in oqs:
            if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
                raise AppError("每条 openQuestion 必须包含非空 question")
            status = item.get("status", "open")
            if status not in ("open", "resolved"):
                raise AppError("openQuestion.status 仅支持 open 或 resolved")
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 16384:
        raise AppError("任务笔记不得超过 16 KiB")
    ids = {trace["id"] for trace in chat["traces"]}
    for question in value.get("openQuestions", []):
        refs = question.get("references", [])
        if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in ids for ref in refs):
            raise AppError("问题引用必须是已有工具调用 ID 列表", "INVALID_ARGUMENT")
    invalid = [ref for ref in value["references"] if ref not in ids]
    if invalid:
        raise AppError("任务笔记引用了不存在的工具调用；references 可为空。" + json.dumps(
            {"invalidReferences": invalid, "availableToolCallIds": sorted(ids)}, ensure_ascii=False))
    return copy.deepcopy(value)


class ExecutionLedger:
    def __init__(self, run, settings, clock=None, waiting_source=None, *, parent_ledger=None):
        self.run, self.clock = run, clock
        self.parent_ledger = parent_ledger
        self.root_ledger = parent_ledger.root_ledger if parent_ledger is not None else self
        self._budget_lock = self.root_ledger._budget_lock if parent_ledger is not None else threading.Lock()
        self._shared_descendant_model_requests = 0
        self.waiting_source = waiting_source or (parent_ledger.waiting_ms if parent_ledger is not None else None)
        self.waiting_origin = self.waiting_source() if self.waiting_source else 0
        limits = settings.get("executionLimits") or {}
        self.limits = {key: limits.get(key, default) for key, default in DEFAULT_LIMITS.items()}
        for key, default in DEFAULT_LIMITS.items():
            value = self.limits[key]
            if key == "maxWaitingMs":
                if type(value) is not int or value < 1:
                    self.limits[key] = default
            elif key == "maxToolRounds":
                if type(value) is not int or not (0 <= value <= 10000):
                    self.limits[key] = default
            elif type(value) is not int or value < 0:
                self.limits[key] = default
        trigger = limits.get("toolClearTriggerTokens", DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"])
        if type(trigger) is not int or (trigger != 0 and not 4000 <= trigger <= 1000000):
            trigger = DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"]
        self.tool_clear_overrides = {
            "trigger": trigger,
            "explicit_trigger": "toolClearTriggerTokens" in limits and limits["toolClearTriggerTokens"] != DEFAULT_TOOL_CLEAR["toolClearTriggerTokens"],
        }
        run["executionLimits"] = self.limits.copy()
        run["metrics"] = {"modelMs": 0, "toolMs": 0, "authorizationMs": 0, "modelRequests": 0, "toolCalls": 0, "systemPreloads": 0}
        run["descendantMetrics"] = {}
        run["modelRequests"] = []
        self.starts, self.failures = {}, {}
        self.tool_consecutive_failures = {}
        self.disabled_tools = set()
        self.scoped_consecutive_failures = {}
        self.scoped_disabled_tools = {}
        self.tab_generation = 0
        self.tab_generations: dict[str, int] = {}
        self.waiting_since = None
        self.authorization_ms = 0
        self.origin = time.monotonic()
        self.loop_window: list[dict[str, Any]] = []
        self.loop_replan_notified_key: str | None = None
        self.same_result_nudge_key: str | None = None
        self.loop_blocked = False
        self.loop_blocked_signatures: set[str] = set()
        self.loop_blocked_reason: str = ""
        self.waiting_elapsed_ms: int = 0
        self._bg_waiting_since: float | None = None
        self.watermark_notified = False
        self.watermark_90_notified = False
        self.parallel_calls = 0
        self.first_artifact_request_base = None
        self.post_artifact_request_base = None
        self.deliverable_ready_notified = False
        self.max_parallel_calls = 3
        self.last_prompt_tokens = 0
        self.last_message_count = 0
        self.last_projection_fingerprint = ""
        self.anchor_boundary_fingerprint = ""
        self.anchor_tools_fingerprint = ""
        self.anchor_model_id = ""
        self.anchor_dynamic_tokens = 0
        self.anchor_compact_gen = 0
        self.anchor_segment_fingerprints: dict[str, str] = {}
        self.last_anchor_invalid_reason = "no_anchor"
        self._usage_calibration: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
        # Restore persisted loop detector checkpoint (digests + alert/block/waiting state only).
        saved_loop = run.get("loopCheckpoint")
        if not isinstance(saved_loop, dict):
            prev_ts = run.get("previousTaskState")
            if isinstance(prev_ts, dict) and isinstance(prev_ts.get("loopCheckpoint"), dict):
                saved_loop = prev_ts["loopCheckpoint"]
        if isinstance(saved_loop, dict):
            self.load_loop_checkpoint(saved_loop)

    @property
    def no_progress_streak(self) -> int:
        return 6 if self.loop_blocked else (3 if self.loop_replan_notified_key else 0)

    def export_loop_checkpoint(self) -> dict[str, Any]:
        """Serialize loop detector state (digests, alert/block flags, waiting timer only — never raw args/results)."""
        elapsed = self.waiting_elapsed_ms
        if self._bg_waiting_since is not None:
            elapsed += int(max(0.0, (time.monotonic() - self._bg_waiting_since) * 1000))
        return {
            "window": [
                {
                    "batchCallFp": str(entry.get("batchCallFp") or ""),
                    "batchResultFp": str(entry.get("batchResultFp") or ""),
                    **({"singleTool": entry["singleTool"]} if entry.get("singleTool") else {}),
                    **({"singleParamFp": entry["singleParamFp"]} if entry.get("singleParamFp") else {}),
                    **({"singleResultFp": entry["singleResultFp"]} if entry.get("singleResultFp") else {}),
                }
                for entry in self.loop_window[-24:]
            ],
            "replanKey": self.loop_replan_notified_key,
            "sameResultKey": self.same_result_nudge_key,
            "blocked": self.loop_blocked,
            "blockedSignatures": sorted(self.loop_blocked_signatures),
            "blockedReason": self.loop_blocked_reason,
            "waitingElapsedMs": int(max(0, elapsed)),
        }

    def load_loop_checkpoint(self, data: dict[str, Any]) -> None:
        """Restore loop detector state from checkpoint; translates legacy stagnation_blocked on load only."""
        if not isinstance(data, dict):
            return
        raw_window = data.get("window")
        if isinstance(raw_window, list):
            cleaned: list[dict[str, Any]] = []
            for entry in raw_window[-24:]:
                if isinstance(entry, dict) and entry.get("batchCallFp") and entry.get("batchResultFp"):
                    cleaned.append({
                        "batchCallFp": str(entry["batchCallFp"]),
                        "batchResultFp": str(entry["batchResultFp"]),
                        "singleTool": str(entry["singleTool"]) if entry.get("singleTool") else None,
                        "singleParamFp": str(entry["singleParamFp"]) if entry.get("singleParamFp") else None,
                        "singleResultFp": str(entry["singleResultFp"]) if entry.get("singleResultFp") else None,
                    })
            self.loop_window = cleaned
        self.loop_replan_notified_key = str(data["replanKey"]) if data.get("replanKey") else None
        self.same_result_nudge_key = str(data["sameResultKey"]) if data.get("sameResultKey") else None
        legacy_blocked = data.get("stopReason") == "stagnation_blocked" or data.get("stagnationBlocked") is True
        self.loop_blocked = bool(data.get("blocked") or legacy_blocked)
        raw_sigs = data.get("blockedSignatures")
        if isinstance(raw_sigs, list):
            self.loop_blocked_signatures = {str(s) for s in raw_sigs if isinstance(s, str) and s}
        self.loop_blocked_reason = str(data.get("blockedReason") or ("loop_blocked" if legacy_blocked else ""))
        raw_wait = data.get("waitingElapsedMs")
        if isinstance(raw_wait, (int, float)) and not isinstance(raw_wait, bool) and raw_wait >= 0:
            self.waiting_elapsed_ms = int(raw_wait)

    def current_background_waiting_ms(self) -> int:
        if self._bg_waiting_since is None:
            return self.waiting_elapsed_ms
        return self.waiting_elapsed_ms + int(max(0.0, (time.monotonic() - self._bg_waiting_since) * 1000))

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

    def total_model_requests(self) -> int:
        own = int((self.run.get("metrics") or {}).get("modelRequests") or 0)
        return own + int(self._shared_descendant_model_requests)

    def remaining_model_requests(self) -> int:
        max_reqs = self.effective_max_requests()
        if max_reqs <= 0:
            return 0
        return max(0, max_reqs - self.total_model_requests())

    def is_exhausted(self, *, model: bool = False) -> bool:
        try:
            self.check(model=model)
            return False
        except BudgetExceeded:
            return True

    def worker_available_model_requests(self) -> int:
        root = self.root_ledger
        root_max_reqs = root.effective_max_requests()
        if root_max_reqs <= 0:
            return 0
        return max(0, root_max_reqs - root.total_model_requests() - MAIN_RESERVED_MODEL_REQUESTS)

    def _check_budget_unlocked(self, *, model: bool = False) -> None:
        if self.limits["maxActiveMs"] and self.active_ms() >= self.limits["maxActiveMs"]:
            raise BudgetExceeded("有效执行时限已用尽")
        if model and self.limits["maxModelRequests"] and self.run["metrics"]["modelRequests"] >= self.limits["maxModelRequests"]:
            raise BudgetExceeded("模型请求次数已用尽")
        if self.parent_ledger is not None:
            root = self.root_ledger
            root_max_ms = int(root.limits.get("maxActiveMs") or 0)
            if root_max_ms and root.active_ms() >= root_max_ms:
                raise BudgetExceeded("根任务有效执行时限已用尽")
            if model:
                root_max_reqs = root.effective_max_requests()
                if root_max_reqs > 0:
                    root_remaining = root_max_reqs - root.total_model_requests()
                    if root_remaining <= MAIN_RESERVED_MODEL_REQUESTS:
                        raise BudgetExceeded("根任务模型请求总预算已触及主任务预留额度")
        elif model:
            # Root ledger checks combined own + descendant requests when explicit limit is set.
            explicit_max = int(self.limits.get("maxModelRequests") or 0)
            if explicit_max > 0 and self.total_model_requests() >= explicit_max:
                raise BudgetExceeded("模型请求次数已用尽")

    def check(self, *, model=False):
        with self._budget_lock:
            self._check_budget_unlocked(model=model)

    def begin(self, record, kind):
        with self._budget_lock:
            if kind == "model":
                try:
                    self._check_budget_unlocked(model=True)
                except BudgetExceeded:
                    reqs = self.run.get("modelRequests")
                    if isinstance(reqs, list) and record in reqs:
                        reqs.remove(record)
                    raise
            record.update(startedAt=now(), invocationStatus="running")
            self.starts[record["id"]] = (time.monotonic(), self.waiting_ms(), kind)
            self.run["metrics"]["modelRequests" if kind == "model" else "toolCalls"] += 1
            if kind == "model" and self.parent_ledger is not None:
                self.root_ledger._shared_descendant_model_requests += 1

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
        for key in ("promptTokens", "completionTokens", "cachedTokens", "reasoningTokens"):
            val = usage.get(key)
            if type(val) is int and val >= 0:
                prev = record.get(key)
                record[key] = val
                delta_val = val - (prev if type(prev) is int else 0)
                self.run["metrics"][key] = self.run["metrics"].get(key, 0) + delta_val

    def browser_scope(self, run=None, *, tab_id=None):
        r = run or self.run
        profile = str(r.get("profileId") or "default")
        tab = str(tab_id or r.get("tabId") or "none")
        gen = self.tab_generations.get(tab, self.tab_generation)
        return f"{profile}:{tab}:{gen}"

    def bump_tab_generation(self, run=None, *, tab_id=None) -> str:
        r = run or self.run
        tab = str(tab_id or r.get("tabId") or "none")
        old_scope = self.browser_scope(r, tab_id=tab)
        self.clear_browser_scope(old_scope)
        next_gen = self.tab_generations.get(tab, self.tab_generation) + 1
        self.tab_generations[tab] = next_gen
        if tab == str(r.get("tabId") or "none"):
            self.tab_generation = next_gen
        return old_scope

    def is_tool_disabled(self, identity, run=None, *, tab_id=None):
        if identity in self.disabled_tools:
            return True
        scope = self.browser_scope(run, tab_id=tab_id)
        return identity in self.scoped_disabled_tools.get(scope, ())

    def clear_browser_scope(self, scope=None, *, tab_id=None):
        target_scope = scope or self.browser_scope(self.run, tab_id=tab_id)
        self.scoped_disabled_tools.pop(target_scope, None)
        for k in [k for k in self.scoped_consecutive_failures if k[0] == target_scope]:
            self.scoped_consecutive_failures.pop(k, None)

    def _call_key(self, identity, args, scope=None):
        norm_args = args
        if identity in ("browser_take_screenshot", "browser_screenshot") and isinstance(args, dict) and "filename" in args:
            norm_args = {k: v for k, v in args.items() if k != "filename"}
        raw = json.dumps([scope, identity, norm_args] if scope else [identity, norm_args], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def check_call_circuit(self, identity, args, *, run=None, scope=None, tab_id=None):
        if self.is_tool_disabled(identity, run, tab_id=tab_id):
            return "熔断拦截：该工具连续失败次数过多，当前作用域已停用。请改用其他方式、切换正常标签页或向用户汇报当前进度。"
        key = self._call_key(identity, args, scope=scope)
        if self.failures.get(key, 0) >= 4:
            return "熔断拦截：相同工具与参数已连续失败 4 次，已阻止重复执行。请更换方案/参数，或向用户说明阻塞原因。"
        return None

    _PRE_EXECUTION_BLOCK_CODES = frozenset({
        "UNCERTAIN_ACTION_BLOCKED",
        "DUPLICATE_APPLIED_ACTION_BLOCKED",
        "TAB_QUARANTINED",
        "TAB_RECOVERING",
        "TOOL_NOT_ALLOWED",
        "PERMISSION_DENIED",
        "TOOL_BUDGET",
        "BROWSER_TAB_PROTECTED",
        "DOC_WRITE_NOT_AUTHORIZED",
        "WORKSPACE_CONTRACT_CHANGED",
        "MODAL_IMAGE_PREP_FAILED",
        "SCOPE_VIOLATION",
        "SCOPE_UNVERIFIABLE",
    })

    _PARAM_ERROR_CODES = frozenset({
        "INVALID_ARGUMENT",
        "INVALID_TOOL_ARGS",
        "IMAGE_REF_NOT_FOUND",
        "ATTACHMENT_NOT_FOUND",
        "TOOL_DEFERRED_NOT_ACTIVATED",
        "EVAL_SCRIPT_ERROR",
        "EVAL_SYNTAX",
        "EVAL_INVALID_ARGUMENT",
        "EVAL_STALE_REFERENCE",
        "PLAYWRIGHT_MCP_TOOL_ERROR",
    })

    def record_call_outcome(self, identity, args, failed, *, error_code=None, run=None, scoped_browser=False, tab_id=None):
        scope = self.browser_scope(run, tab_id=tab_id) if scoped_browser else None
        key = self._call_key(identity, args, scope=scope)
        norm_code = str(error_code or "").strip().upper()
        if failed and norm_code in self._PRE_EXECUTION_BLOCK_CODES:
            # Pre-execution policy/state locks mean the tool itself did not run;
            # never poison per-arg retry budget or tool-level circuit health.
            return {"repeat_warning": False, "tool_disabled": False}
        self.failures[key] = self.failures.get(key, 0) + 1 if failed else 0
        if failed:
            if norm_code in self._PARAM_ERROR_CODES:
                # Caller input / script / selector mistakes should block the repeated (tool, args) pair
                # without prematurely disabling the entire tool for valid arguments.
                newly_disabled = False
            elif scoped_browser:
                skey = (scope, identity)
                cnt = self.scoped_consecutive_failures.get(skey, 0) + 1
                self.scoped_consecutive_failures[skey] = cnt
                newly_disabled = cnt == 6
                if cnt >= 6:
                    self.scoped_disabled_tools.setdefault(scope, set()).add(identity)
            else:
                self.tool_consecutive_failures[identity] = self.tool_consecutive_failures.get(identity, 0) + 1
                newly_disabled = self.tool_consecutive_failures[identity] == 6
                if self.tool_consecutive_failures[identity] >= 6:
                    self.disabled_tools.add(identity)
        else:
            if scoped_browser:
                self.scoped_consecutive_failures[(scope, identity)] = 0
            else:
                self.tool_consecutive_failures[identity] = 0
            newly_disabled = False
        return {"repeat_warning": self.failures[key] == 3, "tool_disabled": newly_disabled}

    @staticmethod
    def compute_call_fingerprint(tool_identity: str, args: Any) -> tuple[str, str]:
        """Compute deterministic (call_fp, param_fp) from stable tool identity and normalized args."""
        norm_args = args if isinstance(args, dict) else {}
        param_raw = json.dumps(norm_args, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        param_fp = hashlib.sha256(param_raw.encode("utf-8", errors="replace")).hexdigest()[:24]
        call_raw = json.dumps([str(tool_identity or ""), param_fp], ensure_ascii=False, separators=(",", ":"))
        call_fp = hashlib.sha256(call_raw.encode("utf-8", errors="replace")).hexdigest()[:24]
        return call_fp, param_fp

    @staticmethod
    def compute_result_fingerprint(payload: Any) -> str:
        """Compute deterministic fingerprint over the full business payload before truncation/offload."""
        if payload is None:
            return "empty"
        if isinstance(payload, (dict, list)):
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        else:
            encoded = str(payload)
        stripped = encoded.strip()
        if not stripped or stripped in {"{}", "[]", "null", '""'}:
            return "empty"
        return hashlib.sha256(stripped.encode("utf-8", errors="replace")).hexdigest()[:24]

    def record_tool_batch(
        self,
        items: list[dict[str, Any]],
        *,
        background_waiting: bool = False,
    ) -> dict[str, Any]:
        """Evaluate an ordered executed tool batch against the 24-batch repetition detector.

        - Trusted background waiting pauses counting without modifying the window.
        - Passive control/plan items do not reset or break an active repeating sequence.
        - Full repeating cycles (period p in 1..4, shortest first) take priority over same-result nudges:
          3 full cycles -> 'replan', 6 full cycles -> 'loop_blocked'.
        - 3 consecutive single-call batches of the same tool with distinct params and identical result
          -> one-shot 'same_result_nudge' (never blocks).
        """
        executed = [it for it in (items or []) if isinstance(it, dict) and not it.get("passive")]
        non_waiting = [it for it in executed if not it.get("waiting")]
        all_waiting = (bool(executed) and not non_waiting) or (background_waiting and not non_waiting)
        if all_waiting:
            if self._bg_waiting_since is None:
                self._bg_waiting_since = time.monotonic()
            return {"signal": None, "status": "waiting"}

        # Non-waiting execution leaves continuous background waiting.
        self._bg_waiting_since = None
        self.waiting_elapsed_ms = 0

        if not non_waiting:
            return {"signal": None, "status": "passive"}

        ordered_calls = [(str(it.get("toolIdentity") or ""), str(it.get("callFp") or "")) for it in non_waiting]
        ordered_results = [str(it.get("resultFp") or "empty") for it in non_waiting]
        batch_call_fp = hashlib.sha256(
            json.dumps(ordered_calls, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]
        batch_result_fp = hashlib.sha256(
            json.dumps(ordered_results, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]

        entry: dict[str, Any] = {
            "batchCallFp": batch_call_fp,
            "batchResultFp": batch_result_fp,
            "singleTool": str(non_waiting[0].get("toolIdentity") or "") if len(non_waiting) == 1 else None,
            "singleParamFp": str(non_waiting[0].get("paramFp") or "") if len(non_waiting) == 1 else None,
            "singleResultFp": str(non_waiting[0].get("resultFp") or "") if len(non_waiting) == 1 else None,
        }
        self.loop_window.append(entry)
        if len(self.loop_window) > 24:
            self.loop_window = self.loop_window[-24:]

        # Priority 1: Full repeating cycles of period p = 1..4 (shortest match first).
        n = len(self.loop_window)
        matched_period = 0
        matched_cycles = 0
        for p in (1, 2, 3, 4):
            if n < 3 * p:
                continue
            max_k = n // p
            k = 1
            while k < max_k:
                ok = True
                for offset in range(p):
                    a = self.loop_window[n - 1 - offset]
                    b = self.loop_window[n - 1 - k * p - offset]
                    if a["batchCallFp"] != b["batchCallFp"] or a["batchResultFp"] != b["batchResultFp"]:
                        ok = False
                        break
                if not ok:
                    break
                k += 1
            if k >= 3:
                matched_period = p
                matched_cycles = k
                break

        if matched_period > 0:
            cycle_slice = self.loop_window[n - matched_period :]
            raw_pairs = [(e["batchCallFp"], e["batchResultFp"]) for e in cycle_slice]
            # Canonicalize cyclic rotation so [A, B] and [B, A] share the same segment key & blocked signature.
            rotations = [raw_pairs[r:] + raw_pairs[:r] for r in range(len(raw_pairs))]
            canonical_pairs = min(rotations)
            seq_sig = hashlib.sha256(
                json.dumps(canonical_pairs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
            call_seq_sig = self._cycle_signature([entry["batchCallFp"] for entry in cycle_slice])
            seg_key = f"cycle:{matched_period}:{seq_sig}"
            self.same_result_nudge_key = None
            if matched_cycles >= 6:
                self.loop_blocked = True
                self.loop_blocked_signatures.add(call_seq_sig)
                self.loop_blocked_reason = (
                    f"检测到长度为 {matched_period} 批的连续重复调用序列已重复 {matched_cycles} 个完整周期，"
                    "已阻塞当前重复路径。"
                )
                return {
                    "signal": "loop_blocked",
                    "status": "blocked",
                    "period": matched_period,
                    "cycles": matched_cycles,
                    "blockedSignature": call_seq_sig,
                }
            self.loop_blocked = False
            if self.loop_replan_notified_key != seg_key:
                self.loop_replan_notified_key = seg_key
                return {
                    "signal": "replan",
                    "status": "repeating",
                    "period": matched_period,
                    "cycles": matched_cycles,
                }
            return {
                "signal": None,
                "status": "repeating",
                "period": matched_period,
                "cycles": matched_cycles,
            }

        # No full cycle matched -> clear cycle alert/block state.
        self.loop_replan_notified_key = None
        self.loop_blocked = False
        self.loop_blocked_reason = ""

        # Priority 2: Same tool, 3 consecutive single-call batches with pairwise distinct params & identical result.
        if n >= 3:
            last3 = self.loop_window[-3:]
            tools3 = [e.get("singleTool") for e in last3]
            params3 = [e.get("singleParamFp") for e in last3]
            results3 = [e.get("singleResultFp") for e in last3]
            if (
                tools3[0]
                and tools3[0] == tools3[1] == tools3[2]
                and len(set(params3)) == 3
                and results3[0]
                and results3[0] != "empty"
                and results3[0] == results3[1] == results3[2]
            ):
                nudge_key = f"same_result:{tools3[0]}:{results3[0]}"
                if self.same_result_nudge_key != nudge_key:
                    self.same_result_nudge_key = nudge_key
                    return {"signal": "same_result_nudge", "status": "same_result", "tool": tools3[0]}
                return {"signal": None, "status": "same_result", "tool": tools3[0]}

        self.same_result_nudge_key = None
        return {"signal": None, "status": "ok"}

    def is_blocked_replay(self, items: list[dict[str, Any]]) -> bool:
        """Check the next ordered batch against blocked periods before dispatch."""
        if not self.loop_blocked_signatures:
            return False
        executed = [it for it in (items or []) if isinstance(it, dict) and not it.get("passive") and not it.get("waiting")]
        if not executed:
            return False
        ordered_calls = [(str(it.get("toolIdentity") or ""), str(it.get("callFp") or "")) for it in executed]
        batch_call_fp = hashlib.sha256(
            json.dumps(ordered_calls, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]
        history = [entry["batchCallFp"] for entry in self.loop_window[-4:]]
        for period in range(1, min(4, len(history) + 1) + 1):
            # Reject completion of a known cycle, including a rotated replay.
            candidate = (history + [batch_call_fp])[-period:]
            if self._cycle_signature(candidate) in self.loop_blocked_signatures:
                return True
            # Stop before the first repeated dispatch immediately after blocking.
            if (len(history) >= period and history[-period] == batch_call_fp
                    and self._cycle_signature(history[-period:]) in self.loop_blocked_signatures):
                return True
        return False

    @staticmethod
    def _cycle_signature(calls: list[str]) -> str:
        rotation = min(calls[i:] + calls[:i] for i in range(len(calls)))
        return hashlib.sha256(
            json.dumps(rotation, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:24]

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

    def effective_max_tool_rounds(self, override: int | None = None) -> int:
        if isinstance(override, int) and not isinstance(override, bool) and override >= 0:
            return override
        return int(self.limits.get("maxToolRounds") or 0)

    def is_round_budget_exhausted(self, used_rounds: int, *, max_tool_rounds: int | None = None) -> bool:
        limit = self.effective_max_tool_rounds(max_tool_rounds)
        return limit > 0 and used_rounds >= limit

    def is_waiting_timeout(self) -> bool:
        limit = int(self.limits.get("maxWaitingMs") or DEFAULT_MAX_WAITING_MS)
        return limit > 0 and self.current_background_waiting_ms() >= limit

    def soft_land_info(self, *, total_tool_rounds: int = 0, max_tool_rounds: int | None = None):
        """Return factual user-facing (reason, code) when a soft-landing condition is met.

        Imperative LLM wrap-up instructions are generated separately via
        `soft_land_model_instruction()` so internal prompts never leak into
        persisted run.settleReason / outcomeReason / error fields.
        """
        max_reqs = self.limits["maxModelRequests"]
        max_ms = self.limits["maxActiveMs"]
        is_worker = bool(self.run.get("parentRunId"))
        effective_max_reqs = max_reqs if (max_reqs > 0 or is_worker) else DEFAULT_SAFETY_MAX_REQUESTS
        effective_max_ms = max_ms if max_ms > 0 else 0
        effective_max_rounds = self.effective_max_tool_rounds(max_tool_rounds)
        used_reqs_for_soft_land = (
            self.run["metrics"]["modelRequests"]
            if is_worker
            else self.total_model_requests()
        )
        if effective_max_reqs > 1 and used_reqs_for_soft_land >= effective_max_reqs - 1:
            return "单次任务执行轮数即将达到上限，已自动收尾", "budget_requests"
        if is_worker and self.parent_ledger is not None:
            root = self.root_ledger
            root_max_reqs = root.effective_max_requests()
            if root_max_reqs > 0 and (root_max_reqs - root.total_model_requests()) <= MAIN_RESERVED_MODEL_REQUESTS:
                return "根任务模型请求总预算即将达到上限，已自动收尾", "budget_requests"
            root_max_ms = int(root.limits.get("maxActiveMs") or 0)
            if root_max_ms > 0 and root.active_ms() >= root_max_ms:
                return "根任务有效执行时间即将到达上限，已自动收尾", "budget_time"
        if effective_max_rounds > 0 and (
            (effective_max_rounds >= 5 and total_tool_rounds >= effective_max_rounds - 1)
            or total_tool_rounds >= effective_max_rounds
        ):
            return "工具执行轮数已达到上限，已自动收尾", "budget_rounds"
        if effective_max_ms:
            reserve = min(45_000, max(15_000, int(effective_max_ms * 0.35)))
            if self.active_ms() >= max(10_000, effective_max_ms - reserve):
                return "有效执行时间即将到达上限，已自动收尾", "budget_time"
        if self.is_waiting_timeout():
            return "后台等待已超过最大等待时限，已自动收尾", "waiting_timeout"
        if self.loop_blocked:
            return self.loop_blocked_reason or "检测到连续重复调用序列，已阻塞当前路径", "loop_blocked"
        return None, None

    def update_token_anchor(
        self,
        prompt_tokens: int,
        message_count: int,
        *,
        fingerprint: str = "",
        boundary_fingerprint: str = "",
        tools_fingerprint: str = "",
        model_id: str = "",
        dynamic_tokens: int = 0,
        compact_gen: int = 0,
        segment_fingerprints: dict[str, str] | None = None,
    ):
        if type(prompt_tokens) is int and prompt_tokens > 0 and type(message_count) is int and message_count > 0:
            self.last_prompt_tokens = prompt_tokens
            self.last_message_count = message_count
            self.last_projection_fingerprint = fingerprint
            self.anchor_boundary_fingerprint = boundary_fingerprint
            self.anchor_tools_fingerprint = tools_fingerprint
            self.anchor_model_id = model_id
            self.anchor_dynamic_tokens = max(0, int(dynamic_tokens or 0))
            self.anchor_compact_gen = int(compact_gen or 0)
            self.anchor_segment_fingerprints = dict(segment_fingerprints) if isinstance(segment_fingerprints, dict) else {}
            self.last_anchor_invalid_reason = ""

    def reset_token_anchor(self, reason: str = "reset"):
        self.last_prompt_tokens = 0
        self.last_message_count = 0
        self.last_projection_fingerprint = ""
        self.anchor_boundary_fingerprint = ""
        self.anchor_tools_fingerprint = ""
        self.anchor_model_id = ""
        self.anchor_dynamic_tokens = 0
        self.anchor_compact_gen = 0
        self.anchor_segment_fingerprints = {}
        self.last_anchor_invalid_reason = reason or "reset"

    def detect_first_changed_segment(
        self,
        anchor_status: str,
        current_segments: dict[str, str] | None = None,
    ) -> str | None:
        """Identify the earliest context segment that changed when the prefix anchor invalidated."""
        if anchor_status in ("valid", "legacy", "no_anchor", ""):
            return None
        if anchor_status in ("compacted", "mechanical_shrink"):
            return "compacted_history"
        if anchor_status == "model_changed":
            return "model_config"
        if anchor_status == "tools_changed":
            return "tools_schema"
        if anchor_status == "history_shrunk":
            return "history_prefix"
        if anchor_status == "projection_changed":
            return "projection"
        prev = getattr(self, "anchor_segment_fingerprints", None) or {}
        curr = current_segments if isinstance(current_segments, dict) else {}
        for seg in ("system_prompt", "stable_skill_prefix", "history_prefix"):
            if prev.get(seg) and curr.get(seg) and prev[seg] != curr[seg]:
                return seg
        return "stable_prefix"

    def evaluate_token_anchor(
        self,
        stable_messages: list[dict],
        *,
        dynamic_tokens: int = 0,
        tools_fingerprint: str = "",
        model_id: str = "",
        compact_gen: int = 0,
        prefix_fingerprint: str = "",
    ) -> tuple[int | None, str]:
        """Validate token anchor against stable sequence boundary, tools, model, and compaction generation."""
        if self.last_prompt_tokens <= 0 or self.last_message_count <= 0:
            return None, self.last_anchor_invalid_reason or "no_anchor"
        if compact_gen != self.anchor_compact_gen:
            self.reset_token_anchor("compacted")
            return None, "compacted"
        if model_id and self.anchor_model_id and model_id != self.anchor_model_id:
            self.reset_token_anchor("model_changed")
            return None, "model_changed"
        if tools_fingerprint and self.anchor_tools_fingerprint and tools_fingerprint != self.anchor_tools_fingerprint:
            self.reset_token_anchor("tools_changed")
            return None, "tools_changed"
        if self.last_projection_fingerprint and prefix_fingerprint and self.last_projection_fingerprint != prefix_fingerprint:
            self.reset_token_anchor("projection_changed")
            return None, "projection_changed"
        if len(stable_messages) < self.last_message_count:
            self.reset_token_anchor("history_shrunk")
            return None, "history_shrunk"
        if self.anchor_boundary_fingerprint:
            current_boundary = stable_prefix_fingerprint(stable_messages[: self.last_message_count])
            if current_boundary != self.anchor_boundary_fingerprint:
                self.reset_token_anchor("stable_prefix_mutated")
                return None, "stable_prefix_mutated"
        delta_stable = estimate_messages_tokens(stable_messages[self.last_message_count :])
        est = max(0, self.last_prompt_tokens + delta_stable + max(0, int(dynamic_tokens or 0)) - self.anchor_dynamic_tokens)
        return est, "valid"

    def estimate_with_anchor(self, messages: list[dict], *, prefix_fingerprint: str = "") -> int:
        if (
            self.last_prompt_tokens > 0
            and 0 < self.last_message_count <= len(messages)
            and (not self.last_projection_fingerprint or not prefix_fingerprint or self.last_projection_fingerprint == prefix_fingerprint)
        ):
            if self.anchor_boundary_fingerprint:
                if stable_prefix_fingerprint(messages[: self.last_message_count]) != self.anchor_boundary_fingerprint:
                    return estimate_messages_tokens(messages)
            return max(
                0,
                self.last_prompt_tokens
                + estimate_messages_tokens(messages[self.last_message_count :])
                - self.anchor_dynamic_tokens,
            )
        return estimate_messages_tokens(messages)

    def record_usage_calibration(
        self,
        *,
        model_id: str,
        tools_fingerprint: str,
        config_fingerprint: str,
        raw_estimated_tokens: int,
        actual_prompt_tokens: int,
    ) -> None:
        if (
            type(raw_estimated_tokens) is not int
            or type(actual_prompt_tokens) is not int
            or raw_estimated_tokens <= 0
            or actual_prompt_tokens <= 0
        ):
            return
        bucket_key = (str(model_id or ""), str(tools_fingerprint or ""), str(config_fingerprint or ""))
        samples = self._usage_calibration.setdefault(bucket_key, [])
        samples.append((raw_estimated_tokens, actual_prompt_tokens))
        if len(samples) > 8:
            del samples[:-8]

    def calibration_factor(
        self,
        *,
        model_id: str,
        tools_fingerprint: str,
        config_fingerprint: str,
    ) -> float:
        bucket_key = (str(model_id or ""), str(tools_fingerprint or ""), str(config_fingerprint or ""))
        samples = self._usage_calibration.get(bucket_key)
        if not samples:
            return 1.0
        total_raw = sum(item[0] for item in samples)
        total_actual = sum(item[1] for item in samples)
        if total_raw <= 0:
            return 1.0
        ratio = total_actual / total_raw
        return max(0.85, min(1.50, ratio))

    def calibrate_estimate(
        self,
        raw_tokens: int,
        *,
        model_id: str,
        tools_fingerprint: str,
        config_fingerprint: str,
    ) -> int:
        if raw_tokens <= 0:
            return 0
        factor = self.calibration_factor(
            model_id=model_id,
            tools_fingerprint=tools_fingerprint,
            config_fingerprint=config_fingerprint,
        )
        return int(round(raw_tokens * factor))

    def effective_max_requests(self) -> int:
        max_reqs = self.limits["maxModelRequests"]
        is_worker = bool(self.run.get("parentRunId"))
        return max_reqs if (max_reqs > 0 or is_worker) else DEFAULT_SAFETY_MAX_REQUESTS

    def budget_snapshot(self, *, total_tool_rounds: int = 0, max_tool_rounds: int | None = None) -> dict[str, Any]:
        """Compute unified remaining budget across model requests, tool rounds, and active time."""
        is_worker = bool(self.run.get("parentRunId"))
        used_reqs = int((self.run.get("metrics") or {}).get("modelRequests") or 0) if is_worker else self.total_model_requests()
        max_reqs = self.effective_max_requests()
        effective_max_rounds = self.effective_max_tool_rounds(max_tool_rounds)
        max_ms = int(self.limits.get("maxActiveMs") or 0)
        elapsed_ms = int(self.active_ms())
        ratios: list[float] = []
        if max_reqs > 0:
            ratios.append(used_reqs / max_reqs)
        if effective_max_rounds > 0:
            ratios.append(total_tool_rounds / effective_max_rounds)
        if max_ms > 0:
            ratios.append(elapsed_ms / max_ms)
        max_ratio = max(ratios) if ratios else 0.0
        return {
            "maxRatio": max_ratio,
            "usedRequests": used_reqs,
            "maxRequests": max_reqs,
            "remainingRequests": max(0, max_reqs - used_reqs) if max_reqs > 0 else 0,
            "usedRounds": total_tool_rounds,
            "maxRounds": effective_max_rounds,
            "remainingRounds": max(0, effective_max_rounds - total_tool_rounds) if effective_max_rounds > 0 else None,
            "activeMs": elapsed_ms,
            "maxActiveMs": max_ms,
            "waitingMs": self.current_background_waiting_ms(),
            "maxWaitingMs": int(self.limits.get("maxWaitingMs") or DEFAULT_MAX_WAITING_MS),
            "hit75": max_ratio >= 0.75,
            "hit80": max_ratio >= 0.80,
            "hit90": max_ratio >= 0.90,
        }


def build_exploration_stalled_summary(
    run: dict | None,
    *,
    repeated_resources: list[str] | None = None,
) -> dict[str, Any]:
    """Build a domain-agnostic convergence summary when repetition occurs without forcing writes."""
    run_obj = run if isinstance(run, dict) else {}
    task_state = run_obj.get("taskState") if isinstance(run_obj.get("taskState"), dict) else {}
    known_facts = [
        str(item).strip()
        for item in (task_state.get("knownFacts") or task_state.get("confirmedFacts") or [])
        if isinstance(item, str) and item.strip()
    ][:10]
    open_questions = [
        str(item).strip()
        for item in (task_state.get("openQuestions") or [])
        if isinstance(item, str) and item.strip()
    ][:8]
    if not open_questions:
        for req in run_obj.get("taskRequirements") or []:
            if isinstance(req, dict) and req.get("status") != "fulfilled":
                desc = str(req.get("description") or req.get("id") or "").strip()
                if desc:
                    open_questions.append(desc)
                if len(open_questions) >= 8:
                    break
    repeated = [str(r).strip() for r in (repeated_resources or []) if isinstance(r, str) and r.strip()][:8]
    return {
        "type": "exploration_stalled",
        "knownFacts": known_facts,
        "openQuestions": open_questions,
        "repeatedResources": repeated,
        "availableActions": [
            "narrow-scope",
            "delegate-research",
            "use-existing-evidence",
            "change-approach",
            "execute",
            "request-clarification",
        ],
    }


def soft_land_model_instruction(code: str | None, reason: str | None = None) -> str:
    """Build transient LLM wrap-up instruction for final_reply without polluting persisted run fields."""
    if code == "budget_requests":
        return "单次任务执行轮数即将达到上限，请基于已有结果向用户完整总结当前进度与后续建议。"
    if code == "budget_time":
        return "有效执行时间即将到达上限，请基于已有结果向用户完整总结当前进度与后续建议。"
    if code == "waiting_timeout":
        return "后台等待已超过最大等待时限，请基于已有结果向用户完整总结当前进度与未完成项。"
    if code in ("loop_blocked", "stagnation_blocked"):
        return "检测到连续重复调用序列且无可行替代路径，已停止重复尝试；请汇总当前已完成范围与阻塞原因。"
    if code == "deliverable_ready":
        return "正式交付产物已生成且写后复核/微调轮次已达收敛窗口上限，请立即完成最终总结并结束本轮。"
    if code == "blocker_unrecoverable":
        prefix = reason or "存在未解除的运行阻塞"
        return f"{prefix}，请停止重复尝试并向用户说明当前已验证进展与阻塞原因。"
    if code == "budget_rounds":
        return "工具执行轮数已达到上限，请基于已有结果向用户完整总结当前进度与未完成项。"
    if code == "evidence_sufficient":
        return "已收集全部必要证据并完成验证，请直接基于已证实事实向用户输出清晰、完整的最终回答，勿再调用探索工具。"
    if code == "no_info_gain_converged":
        return "连续多轮未产生新增有效信息且部分必要证据尚未补齐，请如实输出已证实结论，并明确列出尚未确认的缺口。"
    if code == "exploration_converged":
        return "重新决策后连续多批探索仍未取得有效目标进展，请如实输出已证实事实、已有成果及未完成项，便于用户继续推进。"
    if code == "no_viable_strategy":
        return "当前无可行替代取证策略，请如实输出已证实结论与未解决缺口。"
    if code == "strategy_exhausted":
        return "已尝试所有可行替代路径但仍未获得有效进展，请如实输出已证实结论与未解决缺口。"
    if code in ("dynamic_budget_requests", "dynamic_budget_time"):
        return "已到达当前任务的软执行预算，请如实输出已证实的核心结论，并清晰列出任何未确认缺口与待补充证据。"
    if code == "tools_exhausted":
        return "当前可用工具已达调用上限或停用，请基于已有结果向用户完整总结当前进度与未完成项。"
    return reason or "本轮已进入收尾阶段。"


def exception_status(error):
    if isinstance(error, TimeoutError) or getattr(error, "code", "") in ("TOOL_TIMEOUT", "MCP_TIMEOUT", "EVAL_TIMEOUT", "EVAL_RESULT_TIMEOUT"):
        return "timeout"
    return "failed"


def empty_execution_facts() -> dict:
    return {
        "version": EXECUTION_FACTS_VERSION,
        "resources": [],
        "appliedMutations": [],
        "uncertainCalls": [],
        "blockers": [],
        "verifiedRefs": [],
        "seenKeys": [],
    }


def ensure_execution_facts(run: dict) -> dict:
    facts = run.get("executionFacts")
    if not isinstance(facts, dict):
        facts = empty_execution_facts()
        run["executionFacts"] = facts
        return facts
    facts.setdefault("version", EXECUTION_FACTS_VERSION)
    for key in ("resources", "appliedMutations", "uncertainCalls", "blockers", "verifiedRefs", "seenKeys"):
        if not isinstance(facts.get(key), list):
            facts[key] = []
    return facts


def _fact_trust_level(*, tool_cls: str, tool_source: str | None, verified_read: bool, is_internal: bool = False) -> str:
    if is_internal or verified_read:
        return "host_verified"
    if tool_source in {"mcp", "browser", "official_playwright_mcp"} and tool_cls in {"readonly", "side_effect", "unknown"}:
        return "unverified_external"
    return "tool_reported"


def clear_execution_fact_blockers(run: dict, *, scope_key: str | None = None, codes: set[str] | None = None) -> int:
    facts = ensure_execution_facts(run)
    cleared = 0
    for blk in facts["blockers"]:
        if not isinstance(blk, dict) or not blk.get("active", True):
            continue
        if codes is not None and blk.get("code") not in codes:
            continue
        blk_scope = blk.get("scopeKey")
        if scope_key is not None and blk_scope and blk_scope != scope_key:
            continue
        blk["active"] = False
        cleared += 1
    if scope_key is not None:
        facts["uncertainCalls"] = [
            u for u in facts["uncertainCalls"]
            if isinstance(u, dict) and u.get("scopeKey") not in (None, scope_key)
        ]
    return cleared


def record_execution_fact(
    run: dict,
    *,
    call_id: str,
    tool_name: str,
    result: object = None,
    trace: dict | None = None,
    tool_effects: list[dict] | None = None,
    failed: bool = False,
    effect_unknown: bool = False,
    error_code: str | None = None,
    error_message: str | None = None,
    tool_cls: str = "unknown",
    tool_source: str | None = None,
    scope_key: str | None = None,
    is_internal: bool = False,
    trusted_output: bool = False,
) -> dict:
    """Idempotently merge a normalized tool call outcome into run.executionFacts.

    Never writes business conclusions into taskState.completed and never promotes
    untrusted external/web payloads or self-asserted receipts to host_verified.
    """
    facts = ensure_execution_facts(run)
    dedup_key = f"{call_id}:{tool_name}"
    verified_read = bool(isinstance(trace, dict) and trace.get("verifiedRead"))
    trust_level = _fact_trust_level(
        tool_cls=tool_cls,
        tool_source=tool_source,
        verified_read=verified_read,
        is_internal=is_internal,
    )

    if verified_read and call_id not in facts["verifiedRefs"]:
        facts["verifiedRefs"].append(call_id)
        if len(facts["verifiedRefs"]) > 80:
            facts["verifiedRefs"] = facts["verifiedRefs"][-80:]
        if scope_key:
            clear_execution_fact_blockers(run, scope_key=scope_key)

    if effect_unknown:
        existing_u = next((u for u in facts["uncertainCalls"] if isinstance(u, dict) and u.get("callId") == call_id), None)
        u_entry = {
            "callId": call_id,
            "tool": tool_name,
            "reason": str(error_message or "执行结果未知"),
            **({"scopeKey": scope_key} if scope_key else {}),
        }
        if existing_u is not None:
            existing_u.update(u_entry)
        else:
            facts["uncertainCalls"].append(u_entry)

    if failed and (error_code in _BLOCKING_FACT_CODES or effect_unknown):
        code = error_code or "UNCERTAIN_EFFECT"
        existing_b = next(
            (
                b for b in facts["blockers"]
                if isinstance(b, dict) and b.get("code") == code and b.get("scopeKey") == scope_key and b.get("active", True)
            ),
            None,
        )
        b_entry = {
            "id": f"blk_{len(facts['blockers']) + 1}",
            "code": code,
            "message": str(error_message or code),
            "scopeKey": scope_key,
            "recoverable": code in {"TAB_QUARANTINED", "TAB_RECOVERING", "BROWSER_RECHECK_REQUIRED", "UNCERTAIN_EFFECT"},
            "active": True,
        }
        if existing_b is not None:
            existing_b["message"] = b_entry["message"]
        else:
            facts["blockers"].append(b_entry)
            if len(facts["blockers"]) > 40:
                facts["blockers"] = facts["blockers"][-40:]
    elif not failed and scope_key:
        # Successful non-blocking call on this scope clears transient tool blockers on the same scope.
        clear_execution_fact_blockers(run, scope_key=scope_key, codes={"TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"})

    if dedup_key in facts["seenKeys"]:
        return facts
    facts["seenKeys"].append(dedup_key)
    if len(facts["seenKeys"]) > 200:
        facts["seenKeys"] = facts["seenKeys"][-200:]

    if not failed and isinstance(tool_effects, list):
        for eff in tool_effects:
            if not isinstance(eff, dict):
                continue
            res_id = eff.get("resourceId")
            version = eff.get("version") if isinstance(eff.get("version"), (int, str)) else None
            ref = (result.get("resultRef") if isinstance(result, dict) else None) or eff.get("resultRef")
            if res_id:
                existing_res = next(
                    (
                        r for r in facts["resources"]
                        if isinstance(r, dict) and r.get("resourceId") == res_id and r.get("version") == version
                    ),
                    None,
                )
                res_entry = {
                    "resourceId": str(res_id),
                    "kind": str(eff.get("type") or "resource"),
                    **({"version": version} if version is not None else {}),
                    **({"ref": str(ref)} if ref else {}),
                    "callId": call_id,
                    "trustLevel": trust_level,
                    "status": str(eff.get("status") or "observed"),
                }
                if existing_res is not None:
                    existing_res.pop("trustedTarget", None)
                    existing_res.update(res_entry)
                else:
                    facts["resources"].append(res_entry)
                    if len(facts["resources"]) > 80:
                        facts["resources"] = facts["resources"][-80:]
            if eff.get("status") == "applied" and eff.get("type") in {"mutation", "artifact"}:
                mut_entry = {
                    "callId": call_id,
                    "tool": tool_name,
                    **({"resourceId": str(res_id)} if res_id else {}),
                    **({"version": version} if version is not None else {}),
                    "trustLevel": trust_level,
                    "verified": trust_level == "host_verified",
                }
                facts["appliedMutations"].append(mut_entry)
                if len(facts["appliedMutations"]) > 80:
                    facts["appliedMutations"] = facts["appliedMutations"][-80:]

    if not failed and isinstance(result, dict):
        res_items = result.get("resources") if isinstance(result.get("resources"), list) else []
        for idx, item in enumerate(res_items):
            if not isinstance(item, dict) or not item.get("resourceId"):
                continue
            rid = str(item["resourceId"])
            ver = item.get("version")
            entry = {
                "resourceId": rid,
                "kind": "data_output",
                **({"version": ver} if isinstance(ver, int) else {}),
                **({"name": str(item["name"])} if item.get("name") else {}),
                "callId": call_id,
                "outputIndex": idx,
                **({"trustedTarget": True} if trusted_output and not is_internal and not effect_unknown
                   and verified_read and item.get("status", "ready") in ("ready", "observed", "applied") else {}),
                "trustLevel": trust_level,
                "status": str(item.get("status") or "ready"),
            }
            existing_out = next(
                (r for r in facts["resources"] if isinstance(r, dict) and r.get("resourceId") == rid and r.get("version") == ver),
                None,
            )
            if existing_out is None:
                facts["resources"].append(entry)
            elif entry.get("trustedTarget"):
                existing_out.update(entry)
        if not res_items and tool_name in {"browser_evaluate", "browser_eval"}:
            fp = ExecutionLedger.compute_result_fingerprint(result)
            if fp != "empty":
                data_id = f"eval:{call_id}"
                if not any(isinstance(r, dict) and r.get("resourceId") == data_id for r in facts["resources"]):
                    facts["resources"].append({
                        "resourceId": data_id,
                        "kind": "data_output",
                        "callId": call_id,
                        "contentHash": fp,
                        "trustLevel": "unverified_external",
                        "status": "ready",
                    })
        if len(facts["resources"]) > 80:
            facts["resources"] = facts["resources"][-80:]
    return facts


def build_task_snapshot(run: dict) -> dict:
    """Build a single read-only TaskSnapshot projection from run state and executionFacts."""
    notes = run.get("taskState") if isinstance(run.get("taskState"), dict) else empty_notes()
    todos = run.get("todos") if isinstance(run.get("todos"), list) else []
    reqs = run.get("taskRequirements") if isinstance(run.get("taskRequirements"), list) else []
    facts = ensure_execution_facts(run)

    in_progress = next(
        (t for t in todos if isinstance(t, dict) and t.get("status") == "in_progress" and str(t.get("title") or "").strip()),
        None,
    )
    current_step = str(in_progress["title"]).strip() if in_progress else str(notes.get("currentStep") or "").strip()
    user_goal = str(run.get("userGoal") or notes.get("goal") or "").strip()

    todo_counts = {"total": len(todos), "done": 0, "inProgress": 0, "pending": 0, "failed": 0}
    for t in todos:
        if not isinstance(t, dict):
            continue
        st = t.get("status")
        if st == "done":
            todo_counts["done"] += 1
        elif st == "in_progress":
            todo_counts["inProgress"] += 1
        elif st == "failed":
            todo_counts["failed"] += 1
        else:
            todo_counts["pending"] += 1

    req_fulfilled = sum(1 for r in reqs if isinstance(r, dict) and r.get("status") == "fulfilled")
    req_pending = sum(1 for r in reqs if isinstance(r, dict) and r.get("required", True) and r.get("status") != "fulfilled")
    active_blockers = [b for b in facts["blockers"] if isinstance(b, dict) and b.get("active", True)]

    snapshot = {
        "version": EXECUTION_FACTS_VERSION,
        "userGoal": user_goal,
        "goalRevisions": list(run.get("goalRevisions") or []),
        "currentStep": current_step,
        "decisions": copy.deepcopy(notes.get("decisions") or []),
        "confirmedConstraints": copy.deepcopy(run.get("confirmedConstraints") or []),
        "openQuestions": copy.deepcopy(notes.get("openQuestions") or []),
        "modelNotes": {
            "goal": str(notes.get("goal") or ""),
            "currentStep": str(notes.get("currentStep") or ""),
            "completed": list(notes.get("completed") or []),
            "pending": list(notes.get("pending") or []),
            "blockers": list(notes.get("blockers") or []),
            "references": list(notes.get("references") or []),
        },
        "todosSummary": todo_counts,
        "requirementsSummary": {"total": len(reqs), "fulfilled": req_fulfilled, "pending": req_pending},
        "facts": {
            "resources": copy.deepcopy(facts["resources"][-20:]),
            "appliedMutationsCount": len(facts["appliedMutations"]),
            "uncertainCalls": copy.deepcopy(facts["uncertainCalls"]),
            "activeBlockers": copy.deepcopy(active_blockers),
            "verifiedRefsCount": len(facts["verifiedRefs"]),
        },
    }
    if isinstance(run.get("completionSubmission"), dict):
        snapshot["completion"] = copy.deepcopy(run["completionSubmission"])
    if isinstance(run.get("convergenceState"), dict) and run["convergenceState"].get("bootstrapped"):
        from .convergence import build_convergence_snapshot
        conv_snap = build_convergence_snapshot(run)
        if conv_snap:
            snapshot["convergence"] = conv_snap
    return snapshot
