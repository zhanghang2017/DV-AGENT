"""Protocol-level execution accounting. No application data is interpreted here."""
import copy
import hashlib
import json
import re
import time
import asyncio
import inspect
from typing import Any
from uuid import uuid4

from . import deliverables
from .context import now
from .errors import AppError, BudgetExceeded
from .compact import estimate_messages_tokens, estimate_text_tokens

DEFAULT_LIMITS = {"maxActiveMs": 0, "maxModelRequests": 0}
DEFAULT_SAFETY_MAX_REQUESTS = 100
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
        self.no_progress_streak = 0
        self.stagnation_replan_notified = False
        self.stagnation_blocked = False
        self.seen_result_hashes: set[str] = set()
        self.watermark_notified = False
        self.watermark_90_notified = False
        self.parallel_calls = 0
        self.first_artifact_request_base = None
        self.post_artifact_request_base = None
        self.post_artifact_window = 5
        self.post_artifact_max_window = 10
        self.max_parallel_calls = 3
        self.last_prompt_tokens = 0
        self.last_message_count = 0
        self.last_projection_fingerprint = ""
        self.has_mutated = False
        self.has_any_mutation = False
        self.pre_mutation_read_rounds = 0
        self.pre_mutation_stall_notified = False
        self.read_only_rounds = 0
        self.read_only_pacing_level = 0
        self.post_mutation_stall_notified = False
        self.post_mutation_rounds = 0
        self.post_mutation_convergence_notified = False
        raw_refinement_cap = limits.get("maxRefinementCycles", 3)
        self.max_refinement_cycles = (
            raw_refinement_cap
            if (type(raw_refinement_cap) is int and raw_refinement_cap >= 0)
            else 3
        )
        self.observed_since_last_mutation = False
        self.has_verified_mutation = False
        self.opaque_eval_pending = False
        self.refinement_cycles = 0
        self.refinement_warning_notified = False
        self.refinement_budget_exhausted = False
        self._last_completed_todo_count = self._completed_todo_count()
        self._last_deliverable_count = self._deliverable_count()

    def _completed_todo_count(self) -> int:
        todos = self.run.get("todos") or []
        return sum(1 for t in todos if isinstance(t, dict) and t.get("status") in ("done", "completed"))

    def _deliverable_count(self) -> int:
        summary = deliverables.summary(self.run)
        if isinstance(summary, dict) and isinstance(summary.get("created"), list):
            return len(summary["created"])
        artifacts = self.run.get("artifacts")
        return len(artifacts) if isinstance(artifacts, list) else 0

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
    def _extract_denoised_browser_text(raw_text: str) -> str:
        text = raw_text.strip()
        if not text:
            return ""
        # Strip <untrusted_page_content nonce="..."> wrapper
        text = re.sub(r'^<untrusted_page_content\s+nonce="[^"]*">\s*', "", text)
        text = re.sub(r"\s*</untrusted_page_content>\s*$", "", text)
        # For Playwright MCP markdown output, isolate actual ### Result section and drop ### Ran Playwright code / ### Events noise
        if "### Result" in text:
            after_result = text.split("### Result", 1)[1]
            for marker in ("\n### Ran Playwright code", "\n### Page", "\n### Events", "\n### Console", "\n### New console messages"):
                if marker in after_result:
                    after_result = after_result.split(marker, 1)[0]
            text = after_result.strip()
        # Strip screenshot file path links whose filename varies per call
        text = re.sub(r"- \[Screenshot[^\]]*\]\([^\)]+\)", "[Screenshot]", text)
        return text.strip()

    @staticmethod
    def _result_fingerprint(result, *, tool_name: str = "") -> str:
        if result is None:
            return "empty"
        if isinstance(result, dict):
            # Deduplicate screenshots and image reads strictly by actual decoded image content hash.
            img_hash = result.get("imageContentHash")
            if isinstance(img_hash, str) and img_hash.strip():
                return f"img:{img_hash.strip()}"
            if tool_name in ("browser_take_screenshot", "browser_screenshot", "readImage", "readimage"):
                meta = result.get("meta")
                if isinstance(meta, dict) and isinstance(meta.get("sha256"), str) and meta["sha256"].strip():
                    return f"img:{meta['sha256'].strip()}"
            # Extract real payload from official Playwright MCP / content envelopes, stripping code & wrapper noise.
            if result.get("source") == "official_playwright_mcp" or (
                isinstance(result.get("content"), list)
                and any(isinstance(p, dict) and p.get("type") == "text" for p in result["content"])
            ):
                parts = []
                for p in result.get("content") or []:
                    if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
                        extracted = ExecutionLedger._extract_denoised_browser_text(p["text"])
                        if extracted:
                            parts.append(extracted)
                if parts:
                    joined = "\n".join(parts).strip()
                    if joined and joined not in {"{}", "[]", "null", '""', "[Screenshot]"}:
                        return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:24]
                    if joined == "[Screenshot]":
                        return "screenshot:no_hash"
            cleaned = {
                k: v for k, v in result.items()
                if k not in {
                    "runId", "tabId", "profileId", "pageRevision", "revision",
                    "timing", "durationMs", "wallMs", "authorizationMs",
                    "executionContext", "tabContext", "contentHash",
                    "timestamp", "sampledAt", "createdAt", "updatedAt",
                    "logCount", "callId", "outputDir", "playwrightOutputs",
                    "resources", "attachmentId", "imageId", "imageVersion",
                    "filename", "path", "executionState", "source", "tool",
                    "visualContextLoaded", "note",
                }
            }
            text_val = json.dumps(cleaned, sort_keys=True, ensure_ascii=False, default=str)
        else:
            text_val = ExecutionLedger._extract_denoised_browser_text(str(result))
        stripped = text_val.strip()
        if not stripped or stripped in {"{}", "[]", "null", '""'}:
            return "empty"
        return hashlib.sha256(stripped.encode("utf-8", errors="replace")).hexdigest()[:24]

    def evaluate_call_evidence(self, identity: str, result: Any, *, failed: bool = False, tool_name: str = "") -> bool:
        """Return True when a successful call yields a genuinely new denoised evidence fingerprint."""
        if failed:
            return False
        res_fp = self._result_fingerprint(result, tool_name=tool_name or identity)
        if res_fp == "empty":
            return False
        if res_fp in self.seen_result_hashes:
            return False
        self.seen_result_hashes.add(res_fp)
        if len(self.seen_result_hashes) > 400:
            self.seen_result_hashes = set(list(self.seen_result_hashes)[-200:])
        return True

    def record_batch_progress(
        self,
        *,
        progress_kind: str,
        uncertain_side_effect: bool = False,
        tool_names: list[str] | None = None,
        mutated_state: bool = False,
        confirmed_write: bool | None = None,
        opaque_eval: bool = False,
        target_observed: bool | None = None,
        visual_changed: bool = False,
    ) -> str | None:
        """Settle progress & stagnation once per tool batch (applies both before and after writes)."""
        if progress_kind == "waiting":
            return None
        # Scope-aware reset: completing a todo step or producing a new deliverable grants a fresh refinement budget.
        completed_todos = self._completed_todo_count()
        deliverable_count = self._deliverable_count()
        if completed_todos > self._last_completed_todo_count or deliverable_count > self._last_deliverable_count:
            self._last_completed_todo_count = completed_todos
            self._last_deliverable_count = deliverable_count
            self.refinement_cycles = 0
            self.observed_since_last_mutation = False
            self.opaque_eval_pending = False
            self.refinement_warning_notified = False
            self.refinement_budget_exhausted = False

        def _advance_refinement_cycle() -> str | None:
            self.refinement_cycles += 1
            self.observed_since_last_mutation = False
            if self.max_refinement_cycles > 0:
                if self.refinement_cycles > self.max_refinement_cycles:
                    self.refinement_budget_exhausted = True
                    return "refinement_budget_exhausted"
                if self.refinement_cycles == self.max_refinement_cycles and not self.refinement_warning_notified:
                    self.refinement_warning_notified = True
                    return "refinement_limit_warning"
            return None

        legacy_mode = confirmed_write is None and target_observed is None and not opaque_eval and not visual_changed
        if legacy_mode:
            is_confirmed = progress_kind == "confirmed_write" or mutated_state
            is_target_obs = progress_kind == "new_evidence" and not is_confirmed
        else:
            is_confirmed = bool(confirmed_write) or progress_kind == "confirmed_write"
            is_target_obs = bool(target_observed)

        refinement_signal: str | None = None
        if is_confirmed:
            if self.has_verified_mutation and self.observed_since_last_mutation:
                refinement_signal = _advance_refinement_cycle()
            self.has_verified_mutation = True
            self.opaque_eval_pending = False
            self.has_any_mutation = True
            self.pre_mutation_read_rounds = 0
            self.read_only_rounds = 0
            self.post_mutation_stall_notified = False
            if is_target_obs:
                self.observed_since_last_mutation = True
        elif opaque_eval and is_target_obs:
            if visual_changed:
                if self.has_verified_mutation and self.observed_since_last_mutation:
                    refinement_signal = _advance_refinement_cycle()
                self.has_verified_mutation = True
                self.has_any_mutation = True
                self.pre_mutation_read_rounds = 0
                self.read_only_rounds = 0
                self.post_mutation_stall_notified = False
                self.observed_since_last_mutation = True
            else:
                self.opaque_eval_pending = False
                if self.has_verified_mutation:
                    self.observed_since_last_mutation = True
        elif opaque_eval:
            self.opaque_eval_pending = True
        elif is_target_obs:
            if self.opaque_eval_pending and visual_changed:
                if self.has_verified_mutation and self.observed_since_last_mutation:
                    refinement_signal = _advance_refinement_cycle()
                self.has_verified_mutation = True
                self.has_any_mutation = True
                self.pre_mutation_read_rounds = 0
                self.read_only_rounds = 0
                self.post_mutation_stall_notified = False
                self.opaque_eval_pending = False
                self.observed_since_last_mutation = True
            else:
                self.opaque_eval_pending = False
                if self.has_verified_mutation:
                    self.observed_since_last_mutation = True
        if self.has_any_mutation:
            self.post_mutation_rounds += 1
        if progress_kind == "confirmed_write":
            self.has_mutated = True
            self.no_progress_streak = 0
            self.stagnation_replan_notified = False
            self.stagnation_blocked = False
            return refinement_signal
        if refinement_signal is not None:
            self.no_progress_streak = 0
            self.stagnation_replan_notified = False
            self.stagnation_blocked = False
            return refinement_signal
        if progress_kind == "new_evidence":
            self.no_progress_streak = 0
            self.stagnation_replan_notified = False
            self.stagnation_blocked = False
            if self.has_any_mutation and not mutated_state:
                self.read_only_rounds += 1
                if self.read_only_rounds == 6 and not self.post_mutation_stall_notified:
                    self.post_mutation_stall_notified = True
                    return "post_mutation_stall"
                if self.read_only_rounds >= 12:
                    self.stagnation_blocked = True
                    return "stagnation_blocked"
            else:
                self.read_only_rounds += 1
                if not self.has_any_mutation:
                    self.pre_mutation_read_rounds += 1
                    if self.pre_mutation_read_rounds == 15 and not self.pre_mutation_stall_notified:
                        self.pre_mutation_stall_notified = True
                        return "pre_mutation_stall"
            return None

        # progress_kind == "no_progress"
        self.read_only_rounds += 1
        if not self.has_any_mutation:
            self.pre_mutation_read_rounds += 1
        self.no_progress_streak += 1
        if self.has_any_mutation and not mutated_state and self.read_only_rounds >= 12:
            self.stagnation_blocked = True
            return "stagnation_blocked"
        if self.no_progress_streak == 3 and not self.stagnation_replan_notified:
            self.stagnation_replan_notified = True
            return "replan"
        if self.no_progress_streak >= 6:
            self.stagnation_blocked = True
            return "stagnation_blocked"
        if self.has_any_mutation and not mutated_state and self.read_only_rounds == 6 and not self.post_mutation_stall_notified:
            self.post_mutation_stall_notified = True
            return "post_mutation_stall"
        if (
            not self.has_any_mutation
            and not self.stagnation_replan_notified
            and self.pre_mutation_read_rounds == 15
            and not self.pre_mutation_stall_notified
        ):
            self.pre_mutation_stall_notified = True
            return "pre_mutation_stall"
        return None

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

    def soft_land_info(self, *, total_tool_rounds: int = 0, max_tool_rounds: int = 0):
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
        if effective_max_reqs > 1 and self.run["metrics"]["modelRequests"] >= effective_max_reqs - 1:
            return "单次任务执行轮数即将达到上限，已自动收尾", "budget_requests"
        if max_tool_rounds >= 5 and total_tool_rounds >= max_tool_rounds - 1:
            return "工具执行轮数即将达到上限，已自动收尾", "budget_rounds"
        if effective_max_ms:
            reserve = min(45_000, max(15_000, int(effective_max_ms * 0.35)))
            if self.active_ms() >= max(10_000, effective_max_ms - reserve):
                return "有效执行时间即将到达上限，已自动收尾", "budget_time"
        if self.stagnation_blocked:
            return "连续多轮调用均未产生新的有效结果或任务状态变化，已触发停滞阻塞保护", "stagnation_blocked"
        if self.refinement_budget_exhausted:
            return "当前目标的微调次数已达上限，请基于当前已验证状态收尾交付", "refinement_budget_exhausted"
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
            return "正式交付产物已生成且写后复核/微调轮次已达收敛窗口上限，已自动收尾", "deliverable_ready"
        return None, None

    def update_token_anchor(self, prompt_tokens: int, message_count: int, *, fingerprint: str = ""):
        if type(prompt_tokens) is int and prompt_tokens > 0 and message_count > 0:
            self.last_prompt_tokens = prompt_tokens
            self.last_message_count = message_count
            self.last_projection_fingerprint = fingerprint

    def reset_token_anchor(self):
        self.last_prompt_tokens = 0
        self.last_message_count = 0
        self.last_projection_fingerprint = ""

    def estimate_with_anchor(self, messages: list[dict], *, prefix_fingerprint: str = "") -> int:
        if (
            self.last_prompt_tokens > 0
            and 0 < self.last_message_count <= len(messages)
            and (not self.last_projection_fingerprint or not prefix_fingerprint or self.last_projection_fingerprint == prefix_fingerprint)
        ):
            return self.last_prompt_tokens + estimate_messages_tokens(messages[self.last_message_count:])
        return estimate_messages_tokens(messages)

    def effective_max_requests(self) -> int:
        max_reqs = self.limits["maxModelRequests"]
        is_worker = bool(self.run.get("parentRunId"))
        return max_reqs if (max_reqs > 0 or is_worker) else DEFAULT_SAFETY_MAX_REQUESTS

    def budget_snapshot(self, *, total_tool_rounds: int = 0, max_tool_rounds: int = 0) -> dict[str, Any]:
        """Compute unified remaining budget across model requests, tool rounds, and active time."""
        used_reqs = int((self.run.get("metrics") or {}).get("modelRequests") or 0)
        max_reqs = self.effective_max_requests()
        max_ms = int(self.limits.get("maxActiveMs") or 0)
        elapsed_ms = int(self.active_ms())
        ratios: list[float] = []
        if max_reqs > 0:
            ratios.append(used_reqs / max_reqs)
        if max_tool_rounds > 0:
            ratios.append(total_tool_rounds / max_tool_rounds)
        if max_ms > 0:
            ratios.append(elapsed_ms / max_ms)
        max_ratio = max(ratios) if ratios else 0.0
        return {
            "maxRatio": max_ratio,
            "usedRequests": used_reqs,
            "maxRequests": max_reqs,
            "remainingRequests": max(0, max_reqs - used_reqs) if max_reqs > 0 else 0,
            "usedRounds": total_tool_rounds,
            "maxRounds": max_tool_rounds,
            "remainingRounds": max(0, max_tool_rounds - total_tool_rounds) if max_tool_rounds > 0 else 0,
            "activeMs": elapsed_ms,
            "maxActiveMs": max_ms,
            "hit75": max_ratio >= 0.75,
            "hit80": max_ratio >= 0.80,
            "hit90": max_ratio >= 0.90,
        }


def soft_land_model_instruction(code: str | None, reason: str | None = None) -> str:
    """Build transient LLM wrap-up instruction for final_reply without polluting persisted run fields."""
    if code == "budget_requests":
        return "单次任务执行轮数即将达到上限，请基于已有结果向用户完整总结当前进度与后续建议。"
    if code == "budget_time":
        return "有效执行时间即将到达上限，请基于已有结果向用户完整总结当前进度与后续建议。"
    if code == "stagnation_blocked":
        return "连续多轮调用均未产生新的有效结果或任务状态变化，已触发停滞阻塞保护，请汇总当前已验证进展与未完成原因。"
    if code == "deliverable_ready":
        return "正式交付产物已生成且写后复核/微调轮次已达收敛窗口上限，请立即完成最终总结并结束本轮。"
    if code == "blocker_unrecoverable":
        prefix = reason or "存在未解除的运行阻塞"
        return f"{prefix}，请停止重复尝试并向用户说明当前已验证进展与阻塞原因。"
    if code == "budget_rounds":
        return "工具执行轮数已达到上限，请基于已有结果向用户完整总结当前进度与未完成项。"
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
                "trustLevel": trust_level,
                "status": str(item.get("status") or "ready"),
            }
            existing_out = next(
                (r for r in facts["resources"] if isinstance(r, dict) and r.get("resourceId") == rid and r.get("version") == ver),
                None,
            )
            if existing_out is None:
                facts["resources"].append(entry)
        if not res_items and tool_name in {"browser_evaluate", "browser_eval"}:
            fp = ExecutionLedger._result_fingerprint(result)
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
    return snapshot
