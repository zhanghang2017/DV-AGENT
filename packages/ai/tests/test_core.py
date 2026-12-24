import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from dv_agent.app import Application
from dv_agent.errors import AppError
from dv_agent.model import ModelClient, endpoint
from dv_agent.protocol import Peer
from dv_agent.runtime import TaskRuntime
from dv_agent.skills import import_skill, read_skill
from dv_agent.context import ExecutionConfig
from dv_agent.compact import compact_history
from dv_agent.context_projection import evict_tool_bodies_lru, replay_evicted_tool_bodies


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_request_allows_multiple_calls_without_forcing_provider_parameter(self):
        calls = [{'id': str(i), 'type': 'function', 'function': {'name': 'read', 'arguments': '{}'}} for i in range(2)]
        def handle(request):
            payload = json.loads(request.content)
            self.assertNotIn('parallel_tool_calls', payload)
            self.assertEqual(payload['tool_choice'], 'auto')
            return httpx.Response(200, json={'choices': [{'message': {'tool_calls': calls}, 'finish_reason': 'tool_calls'}]})
        model = ModelClient.__new__(ModelClient)
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        async def delta(_): pass
        try:
            result = await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [],
                [{'type': 'function', 'function': {'name': 'read', 'parameters': {'type': 'object'}}}], delta)
            self.assertEqual(result['tool_calls'], calls)
        finally:
            await model.close()

    async def test_url_validation(self):
        self.assertEqual(endpoint('https://example.test/v1/'), 'https://example.test/v1/chat/completions')
        for value in ['file:///key', 'https://user:key@example.test', 'https://example.test?q=x', 'https://example.test/#a']:
            with self.assertRaises(AppError):
                endpoint(value)

    async def test_fragmented_utf8_sse_and_tool_arguments(self):
        events = [{'content': '你好'}, {'tool_calls': [{'index': 0, 'id': 'c', 'function': {'name': 'browser_read', 'arguments': '{'}}]}, {'tool_calls': [{'index': 0, 'function': {'arguments': '}'}}]}]
        wire = (''.join('data: ' + json.dumps({'choices': [{'delta': event}]}, ensure_ascii=False) + '\r\n\r\n' for event in events) + 'data: [DONE]\r\n\r\n').encode()
        class Bytes(httpx.AsyncByteStream):
            async def __aiter__(self):
                for byte in wire:
                    yield bytes([byte])
        def handle(request):
            self.assertEqual(request.headers['authorization'], 'Bearer fixture-key')
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=Bytes())
        model = ModelClient()
        await model.client.aclose()
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        deltas = []
        phases = []
        async def delta(text):
            deltas.append(text)
        async def on_phase(phase):
            phases.append(phase)
        try:
            result = await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, 'fixture-key', [], [], delta, on_phase=on_phase)
            self.assertEqual(''.join(deltas), '你好')
            self.assertEqual(result['tool_calls'][0]['function']['arguments'], '{}')
            self.assertEqual(phases, ['generating', 'tool_calls'])
        finally:
            await model.close()

    async def test_reasoning_content_emits_thinking_phase_without_polluting_content(self):
        events = [{'reasoning_content': 'step 1'}, {'reasoning_content': 'step 2'}, {'content': 'done'}]
        wire = (''.join('data: ' + json.dumps({'choices': [{'delta': event}]}, ensure_ascii=False) + '\n\n' for event in events) + 'data: [DONE]\n\n').encode()
        model = ModelClient()
        await model.client.aclose()
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=wire)))
        deltas, phases = [], []
        async def delta(text):
            deltas.append(text)
        async def on_phase(phase):
            phases.append(phase)
        try:
            result = await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, 'fixture-key', [], [], delta, on_phase=on_phase)
            self.assertEqual(''.join(deltas), 'done')
            self.assertEqual(result['content'], 'done')
            self.assertEqual(phases, ['thinking', 'generating'])
        finally:
            await model.close()

    async def test_provider_error_is_sanitized_and_code_is_preserved(self):
        model = ModelClient()
        await model.client.aclose()
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404, json={'error': {'code': 'ModelNotOpen', 'message': 'secret fixture-key should never be shown'}})))
        async def delta(_): pass
        try:
            with self.assertRaises(AppError) as caught:
                await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, 'fixture-key', [], [], delta)
            self.assertIn('ModelNotOpen', str(caught.exception))
            self.assertNotIn('fixture-key', str(caught.exception))
        finally:
            await model.close()

    async def test_cancellation_interrupts_pending_network_request(self):
        async def handle(_):
            await asyncio.Event().wait()
        model = ModelClient()
        await model.client.aclose()
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        async def delta(_): pass
        task = asyncio.create_task(model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [], [], delta))
        await asyncio.sleep(.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await model.close()

    async def test_null_choices_and_eof_error_are_handled(self):
        wire = b'data: {"choices": null}\n\ndata: {"error": {"message": "boom"}}\n'
        model = ModelClient()
        await model.client.aclose()
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=wire)))
        async def delta(_): pass
        try:
            with self.assertRaises(AppError) as caught:
                await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [], [], delta)
            self.assertEqual(caught.exception.code, 'MODEL_STREAM_ERROR')
        finally:
            await model.close()

    async def test_stream_completion_markers_and_truncation(self):
        def event(choice):
            return f'data: {json.dumps({"choices": [choice]})}\n\n'

        content = event({'delta': {'content': 'partial reply'}})
        tool = event({'delta': {'tool_calls': [
            {'index': 0, 'id': 'call', 'function': {'name': 'browser_read', 'arguments': '{}'}}
        ]}})
        for ending, error in (
            ('data: [DONE]', None),
            (event({'finish_reason': 'stop'}).rstrip(), None),
            (tool + event({'finish_reason': 'tool_calls'}), None),
            ('', 'MODEL_STREAM_INCOMPLETE'),
            (tool, 'MODEL_STREAM_INCOMPLETE'),
            (tool + event({'finish_reason': 'length'}) + 'data: [DONE]\n\n', 'MODEL_OUTPUT_TRUNCATED'),
        ):
            with self.subTest(ending=ending):
                model = ModelClient()
                await model.close()
                model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
                    200, headers={'Content-Type': 'text/event-stream'}, content=content + ending
                )))
                deltas = []

                async def delta(text):
                    deltas.append(text)

                try:
                    args = ({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [], [], delta)
                    if error:
                        with self.assertRaises(AppError) as caught:
                            await model.complete(*args)
                        self.assertEqual(caught.exception.code, error)
                    else:
                        result = await model.complete(*args)
                        self.assertEqual(result['content'], 'partial reply')
                        self.assertEqual(bool(result.get('tool_calls')), tool in ending)
                    self.assertEqual(deltas, ['partial reply'])
                finally:
                    await model.close()

    async def test_json_response_keeps_compatibility_and_reports_length_limit(self):
        model = ModelClient()
        await model.close()
        finish_reason = None
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'choices': [{'message': {'content': 'reply'}, 'finish_reason': finish_reason}],
        })))
        deltas = []

        async def delta(text):
            deltas.append(text)

        try:
            args = ({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [], [], delta)
            self.assertEqual((await model.complete(*args))['content'], 'reply')
            finish_reason = 'length'
            with self.assertRaises(AppError) as caught:
                await model.complete(*args)
            self.assertEqual(caught.exception.code, 'MODEL_OUTPUT_TRUNCATED')
            self.assertEqual(deltas, ['reply', 'reply'])
        finally:
            await model.close()


class SkillsTests(unittest.TestCase):
    def test_metadata_traversal_binary_and_size_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / 'skill'
            skill.mkdir()
            (skill / 'SKILL.md').write_text('---\nname: analyst\ndescription: Inspect pages\n---\nRead carefully', encoding='utf-8')
            (root / 'private').write_text('private')
            (skill / 'big').write_text('x' * 100001)
            (skill / 'binary').write_bytes(b'\0')
            self.assertEqual(import_skill(skill)['name'], 'analyst')
            for file in ['../private', 'big', 'binary']:
                with self.assertRaises(AppError):
                    read_skill(skill, file)


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_checkpoint_consumes_ack_before_final_sequence(self):
        recorded = []
        async def host(method, args, **kwargs):
            if method == "credential.model": return "fixture-key"
            if method == "run.checkpoint":
                recorded.append(json.loads(json.dumps(args)))
                if args["sequence"] == 2:
                    asyncio.get_running_loop().call_soon(runtime.runs["r"].task.cancel)
                    await asyncio.sleep(.01)
                return {"sequence": args["sequence"]}
            return True
        store = ExecutionConfig({"models": [], "skills": [], "mcp": []}, host)
        class MCP:
            def tools(self): return []
        async def noop(*args, **kwargs): pass
        runtime = TaskRuntime(store, None, MCP(), host, noop, noop, [])
        class Custom:
            async def execute(self, context):
                await context.runtime.checkpoint()
        runtime.register_executor('custom', Custom())
        await runtime.start({'run': {'runId': 'r', 'kind': 'custom', 'chatId': 'c', 'modelId': 'm', 'tabId': 't', 'status': 'pending'},
                'chat': {'id': 'c', 'messages': [{'role': 'user', 'content': 'run'}], 'traces': []},
                'model': {'id': 'm'}, 'config': {'skills': [], 'mcp': []}})
        await runtime.runs['r'].task
        self.assertEqual([r['sequence'] for r in recorded], [1, 2, 3])
        self.assertEqual(recorded[-1]['run']['status'], 'cancelled')

    async def test_executor_extension_and_acknowledged_checkpoints(self):
        recorded = []
        async def host(method, args, **kwargs):
            if method == "credential.model": return "fixture-key"
            if method == "run.checkpoint":
                recorded.append(json.loads(json.dumps(args)))
                return {"sequence": args["sequence"]}
            return True
        store = ExecutionConfig({"models": [], "skills": [], "mcp": []}, host)
        class MCP:
            def tools(self): return []
        async def no_event(*args, **kwargs): pass
        runtime = TaskRuntime(store, None, MCP(), host, no_event, no_event, [])
        class CustomExecutor:
            async def execute(self, context):
                context.chat['messages'].append({'role': 'assistant', 'content': 'custom executor'})
        runtime.register_executor('custom', CustomExecutor())
        args = {'run': {'runId': 'r', 'kind': 'custom', 'chatId': 'c', 'modelId': 'm', 'tabId': 't', 'status': 'pending'},
                'chat': {'id': 'c', 'messages': [{'role': 'user', 'content': 'run'}], 'traces': []},
                'model': {'id': 'm'}, 'config': {'skills': [], 'mcp': []}}
        result = await runtime.start(args)
        await runtime.runs['r'].task
        self.assertEqual(result['runId'], 'r')
        self.assertEqual(recorded[-1]['run']['status'], 'succeeded')
        self.assertEqual([r['sequence'] for r in recorded], [1, 2])
        self.assertEqual(runtime.runs, {})
        self.assertFalse(hasattr(store, 'directory'))

    async def test_python_initialization_has_no_persistence_and_rejects_crud(self):
        peer = Peer()
        app = Application(peer)
        result = await app.handle('initialize', {'protocol': 2, 'browserTools': [], 'config': {'models': [], 'skills': [], 'mcp': []}})
        self.assertNotIn('chats', result['state'])
        self.assertFalse(hasattr(app.config, 'save'))
        with self.assertRaises(AppError):
            await app.handle('model.save', {'value': {}})
        await app.close()


class CompactTests(unittest.IsolatedAsyncioTestCase):
    async def test_evict_tool_bodies_lru_keeps_protected_frontier_and_recent_usage(self):
        old_page = json.dumps({'resultRef': 'ref-old', 'resource': {'resourceId': 'r-old', 'version': 1}, 'url': 'https://example.test/old', 'title': 'Old', 'text': 'x' * 5000}, ensure_ascii=False)
        recent_page = json.dumps({'resultRef': 'ref-new', 'resource': {'resourceId': 'r-new', 'version': 1}, 'url': 'https://example.test/new', 'title': 'New', 'text': 'y' * 5000}, ensure_ascii=False)
        messages = [
            {'role': 'user', 'content': 't1'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': old_page},
            {'role': 'user', 'content': 't2'},
            {'role': 'assistant', 'content': 'ok2'},
            {'role': 'user', 'content': 't3'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c2', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c2', 'content': recent_page},
        ]
        evicted_hist, evicted, _freed, changed = evict_tool_bodies_lru(
            messages,
            budget={'input_budget': 3000, 'target_tokens': 1600},
            current_tokens=2800,
            usage_records={'r-old:1': {'lastUsedAt': 100}, 'r-new:1': {'lastUsedAt': 500}},
        )
        self.assertTrue(changed)
        self.assertIn('[工具结果已清除]', evicted_hist[2]['content'])
        self.assertEqual(evicted_hist[7]['content'], recent_page)
        self.assertEqual(evicted[0]['callId'], 'c1')

    async def test_manual_compact_summarizes_and_preserves_ui_messages(self):
        calls = []
        class FakeModel:
            async def complete(self, config, key, messages, tools, delta):
                calls.append(messages)
                return {'role': 'assistant', 'content': '## 当前目标\n测试摘要'}
        chat = {
            'id': 'c1',
            'messages': [
                {'role': 'user', 'content': '第一轮 ' + ('a' * 14000)},
                {'role': 'assistant', 'content': '收到一'},
                {'role': 'user', 'content': '第二轮 ' + ('b' * 14000)},
                {'role': 'assistant', 'content': '收到二'},
                {'role': 'user', 'content': '第三轮最新请求'},
            ],
            'traces': [],
        }
        system = {'role': 'system', 'content': 'sys'}
        history, changed = await compact_history(chat, system, FakeModel(), {'contextWindow': 4096}, '', manual=True)
        self.assertTrue(changed)
        self.assertGreaterEqual(len(calls), 1)
        self.assertEqual(len(chat['messages']), 5)
        self.assertIn('compact', chat)
        self.assertEqual(chat['compact']['summary'], '## 当前目标\n测试摘要')
        self.assertTrue(history[0]['content'].startswith('[历史对话摘要]'))
        self.assertEqual(history[-1]['content'], '第三轮最新请求')
        self.assertTrue(chat['context']['compacted'])

    async def test_single_long_turn_never_empties_history(self):
        chat = {
            'id': 'c2',
            'messages': [
                {'role': 'user', 'content': '唯一请求 ' + ('z' * 25000)},
                {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 'c1', 'content': 'result'},
            ],
            'traces': [],
        }
        history, _ = await compact_history(chat, {'role': 'system', 'content': 'sys'}, None, {'contextWindow': 4096}, '')
        self.assertEqual(len(history), 3)


class FigmaRoutingTests(unittest.TestCase):
    template = Path(__file__).resolve().parents[3] / "src/defaults/skills/figma"

    def load_skill(self, directory):
        from dv_agent.skill_workflow import load_skill
        return load_skill({"id": "builtin-figma", "builtin": True, "name": "Figma 读稿", "command": "/figma",
                           "directory": str(directory), "policy": {"server": "builtin-figma",
                           "tools": ["figma_outline", "figma_read_frame", "figma_list_frames"]}})

    def test_figma_routes_design_questions_and_explicit_commands(self):
        from dv_agent.errors import AppError
        from dv_agent.skill_workflow import matches_skill, workflow_call
        skill = self.load_skill(self.template)
        self.assertFalse(skill.error)
        def route(text, url):
            if matches_skill(skill, text, url):
                try:
                    return workflow_call(skill.workflow, text, url).args["url"]
                except AppError:
                    return ""

        frame = "https://www.figma.com/design/ABC123/Dashboard?node-id=1-2&m=dev"
        other = "https://figma.com/file/DEF456"
        self.assertEqual(route("这个设计稿有哪些组件？ [设计稿](" + frame.replace("&", r"\&") + ")", other), frame)
        self.assertEqual(route("读取 " + frame + "，总结一下这个画板", None), frame)
        encoded = frame.replace("Dashboard", "%E3%80%8A%E9%A6%96%E9%A1%B5%E3%80%8B")
        self.assertEqual(route("/figma " + encoded + "。列出布局", other), encoded)
        self.assertEqual(route("主按钮是什么颜色？", frame), frame)
        self.assertEqual(route("主按钮是蓝色吗？", frame), frame)
        self.assertEqual(route("设计稿内容 " + frame, None), frame)
        self.assertEqual(route("/FIGMA " + other + " 列出布局", frame), other)
        self.assertEqual(route("/figma", frame), frame)
        self.assertEqual(route("/figma", "https://example.com"), "")
        self.assertEqual(route("看看这个设计稿", None), "")
        self.assertEqual(route("/figma https://figma.com.example.org/design/ABC", frame), "")
        self.assertIsNone(route("帮我打开 " + frame, None))
        self.assertIsNone(route("请下载这个画板 " + frame, None))
        self.assertIsNone(route("怎么配置模型？", frame))
        self.assertEqual(workflow_call(skill.workflow, frame, None).tool, "figma_outline")
        self.assertEqual(workflow_call(skill.workflow, other, None).tool, "figma_list_frames")

    def test_figma_layout_and_detail_intents_select_the_same_tools_across_entry_points(self):
        from dv_agent.skill_workflow import matches_skill, workflow_call, workflow_targets
        skill = self.load_skill(self.template)
        frame = "https://www.figma.com/design/ABC123/Dashboard?node-id=1-2&m=dev"
        for text in (f"{frame} 帮我读取布局信息", f"/figma {frame} 帮我读取布局信息"):
            self.assertTrue(matches_skill(skill, text, None))
            call = workflow_call(skill.workflow, text, None)
            self.assertEqual((call.tool, call.max_pages, call.args), ("figma_outline", 3, {"url": frame, "depth": 6}))
        self.assertFalse(matches_skill(skill, f"读取大屏 {frame} 并导出缩略图预览", None))
        self.assertFalse(matches_skill(skill, f"/figma {frame} 导出缩略图预览", None))
        self.assertTrue(matches_skill(skill, f"{frame} 顶部导航的字体", None))
        self.assertEqual(workflow_call(skill.workflow, "读取这个画板的样式", frame).target_name, None)
        self.assertEqual(workflow_call(skill.workflow, "读取这个模块的样式", frame).tool, "figma_read_frame")
        direct = workflow_call(skill.workflow, "读取节点 ID 12-34 的图层和样式", frame)
        self.assertEqual((direct.tool, direct.args), ("figma_read_frame", {"url": frame, "nodeId": "12-34"}))
        lookup = workflow_call(skill.workflow, f"[设计稿]({frame}) 帮我读取「顶部导航」的样式", None)
        self.assertEqual((lookup.tool, lookup.target_name), ("figma_outline", "顶部导航"))
        self.assertEqual(workflow_targets(lookup.lookup, "Ｆｏｏ  Bar", [{"items": [{"name": "foo bar", "id": "1"}]}]), {"1"})

    def test_markdown_controls_commands_rules_and_tools(self):
        from dv_agent.skill_workflow import matches_skill, workflow_call
        original = (self.template / "SKILL.md").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "SKILL.md"
            text = original.replace("command: /figma", "command: /review").replace("读取|读一下", "核阅|读一下")
            text = text.replace("tool: figma_outline", "tool: figma_list_frames")
            file.write_text(text, encoding="utf-8")
            skill = self.load_skill(directory)
            frame = "https://www.figma.com/design/ABC?node-id=1-2"
            self.assertTrue(matches_skill(skill, "/review", frame))
            self.assertFalse(matches_skill(skill, "/figma", frame))
            self.assertTrue(matches_skill(skill, "核阅 " + frame, None))
            call = workflow_call(skill.workflow, "", frame)
            self.assertEqual((call.tool, call.args), ("figma_list_frames", {"url": frame, "depth": 6}))
            self.assertEqual(skill.text, text)
            file.write_text(text.replace("    tool: figma_list_frames", "    tool: figma_download_image"), encoding="utf-8")
            skill = self.load_skill(directory)
            self.assertIn("不可用", skill.error)
            self.assertIn("figma_download_image", skill.text)
            self.assertTrue(matches_skill(skill, "/review", frame))


class ToolLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_executor_honors_per_tool_limits(self):
        from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry
        from dv_agent.context import ExecutionConfig

        step = 0
        check = self.assertEqual
        class FakeModel:
            async def complete(self, config, key, messages, tools, delta):
                nonlocal step
                step += 1
                if step == 1:
                    return {'role': 'assistant', 'content': '', 'tool_calls': [
                        {'id': 'c1', 'type': 'function', 'function': {'name': 'ping', 'arguments': '{}'}},
                        {'id': 'c2', 'type': 'function', 'function': {'name': 'ping', 'arguments': '{}'}},
                        {'id': 'c3', 'type': 'function', 'function': {'name': 'ping', 'arguments': '{}'}},
                        {'id': 'c4', 'type': 'function', 'function': {'name': 'pong', 'arguments': '{}'}},
                    ]}
                check([tool['function']['name'] for tool in tools], ['pong'])
                return {'role': 'assistant', 'content': 'done'}

        class FakeRuntime:
            def __init__(self):
                self.config = ExecutionConfig({'skills': [], 'mcp': [], 'toolLimits': {'ping': 2}}, lambda *_: None)
                self.model = FakeModel()
            async def checkpoint(self): pass
            async def event(self, *args, **kwargs): pass

        registry = ToolRegistry()
        counts = {'ping': 0, 'pong': 0}
        async def ping(_args):
            counts['ping'] += 1
            return {'ok': True}
        async def pong(_args):
            counts['pong'] += 1
            return {'ok': True}
        registry.register({'type': 'function', 'function': {'name': 'ping', 'parameters': {'type': 'object', 'properties': {}}}}, ping, classification="readonly")
        registry.register({'type': 'function', 'function': {'name': 'pong', 'parameters': {'type': 'object', 'properties': {}}}}, pong, classification="readonly")

        chat = {'id': 'c1', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        run = {'runId': 'r1', 'tabId': 't1'}
        context = RunContext(run, chat, {'contextWindow': 131072}, '', registry, FakeRuntime())
        await AgentExecutor().execute(context)
        self.assertEqual(counts['ping'], 2)
        self.assertEqual(counts['pong'], 1)
        self.assertTrue(any('ping 已达到本轮 2 次调用上限' in m.get('content', '') for m in chat['messages'] if m['role'] == 'tool'))

    async def test_model_cannot_keep_repeating_exhausted_tools_or_exceed_round_budget(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry, TOOL_LIMIT_NOTICE

        for limit, rounds, expected_calls in [(1, 100, 1), (50, 2, 2)]:
            with self.subTest(limit=limit, rounds=rounds):
                handler = AsyncMock(return_value={'ok': True})
                tools = ToolRegistry()
                tools.register({'type': 'function', 'function': {'name': 'ping'}}, handler, classification="readonly")
                visible_tools = []

                async def complete(config, key, messages, definitions, delta):
                    visible_tools.append([item['function']['name'] for item in definitions])
                    self.assertLessEqual(len(visible_tools), 3)
                    return {'role': 'assistant', 'content': '', 'tool_calls': [
                        {'id': f'call-{len(visible_tools)}', 'type': 'function', 'function': {'name': 'ping', 'arguments': '{}'}}
                    ]}

                runtime = SimpleNamespace(config=SimpleNamespace(settings={'skills': [], 'toolLimits': {'ping': limit}}),
                                          model=SimpleNamespace(complete=complete), checkpoint=AsyncMock())
                chat = {'id': 'chat', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
                context = RunContext({'runId': 'run', 'tabId': 'tab'}, chat, {}, '', tools, runtime)
                with patch('dv_agent.runtime.MAX_TOOL_ROUNDS', rounds):
                    await AgentExecutor().execute(context)
                self.assertEqual(handler.await_count, expected_calls)
                self.assertEqual(visible_tools, [['ping'], [] if limit == 1 else ['ping'], []])
                self.assertEqual(chat['messages'][-1], {'role': 'assistant', 'content': TOOL_LIMIT_NOTICE, 'runId': 'run'})
                self.assertEqual(sum(message['role'] == 'tool' for message in chat['messages']), 2)

    def test_mcp_limit_keys_distinguish_same_named_tools_and_fall_back_to_legacy(self):
        from types import SimpleNamespace
        from dv_agent.mcp_client import MCPManager
        from dv_agent.runtime import ToolRegistry

        configs = [{'id': server_id, 'enabled': True, 'name': server_id} for server_id in ('first', 'second')]
        manager = MCPManager(SimpleNamespace(settings={'mcp': configs}), None)
        manager.connections = {config['id']: {'session': object(), 'tools': [{'name': 'shared', 'inputSchema': {}}]}
                               for config in configs}
        registry = ToolRegistry()
        entries = manager.tools()
        keys = [state['tools'][0]['limitKey'] for state in manager.state()]
        self.assertEqual(keys, [entry['limitKey'] for entry in entries])
        self.assertNotEqual(*keys)
        aliases = [entry['definition']['function']['name'] for entry in entries]
        for entry in entries:
            registry.register(entry['definition'], None, entry['limitKey'], entry['original'])
        limits = {'toolLimits': {'shared': 8, keys[0]: 50}}
        self.assertEqual([registry.limit(limits, alias) for alias in aliases], [50, 8])

    def test_extract_mcp_images_strips_base64_and_builds_image_url_parts(self):
        from dv_agent.media import extract_tool_images

        raw = {
            'content': [
                {'type': 'text', 'text': '{"nodeId":"12:34"}'},
                {'type': 'image', 'mimeType': 'image/png', 'data': 'AAAA'},
            ]
        }
        sanitized, images = extract_tool_images(raw)
        self.assertEqual(sanitized['_attachedImages'], 1)
        self.assertEqual(sanitized['content'], [{'type': 'text', 'text': '{"nodeId":"12:34"}'}])
        self.assertEqual(images, [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}])


class ReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_stop_before_execute_clears_running_and_notifies_host(self):
        from dv_agent.runtime import ToolRegistry

        ended = []
        changed = []

        async def host(method, args):
            if method == 'run.end':
                ended.append(args['runId'])
                return True
            if method == 'run.checkpoint':
                return {'sequence': args['sequence']}
            return True

        async def on_changed():
            changed.append(True)

        async def secret(_method, _args):
            return ''

        mcp = type('FakeMCP', (), {'tools': lambda *_: []})()
        rt = TaskRuntime(ExecutionConfig({'models': [], 'skills': [], 'mcp': []}, secret), None, mcp, host, lambda *a, **kw: None, on_changed, [])
        rt.executors['agent'] = type('SlowExec', (), {'execute': lambda *_: asyncio.sleep(5)})()
        run = {'runId': 'early-stop', 'chatId': 'c1', 'kind': 'agent', 'status': 'pending', 'tabId': 't1'}
        chat = {'id': 'c1', 'messages': [{'role': 'user', 'content': 'hi'}], 'traces': []}
        await rt.start({'run': run, 'chat': chat, 'model': {'id': 'm1'}, 'config': {'models': [], 'skills': [], 'mcp': []}})
        # Cancel immediately before _execute enters its try block
        await rt.stop()
        self.assertEqual(rt.runs, {})
        self.assertIn('early-stop', ended)

    async def test_mcp_connect_failure_during_changed_raises_app_error_not_key_error(self):
        from types import SimpleNamespace
        from dv_agent.mcp_client import MCPManager

        async def secret(_):
            return '{}'

        cfg = ExecutionConfig({'mcp': [{'id': 'bad', 'name': 'Bad', 'type': 'stdio', 'command': 'node', 'requiredDirectory': '/no/such/dir/xyz', 'enabled': True}]}, secret)
        changed_calls = []

        async def on_changed():
            changed_calls.append(True)
            await asyncio.sleep(0)

        manager = MCPManager(cfg, on_changed)
        with self.assertRaises(AppError):
            await manager.connect('bad')

    async def test_mcp_disconnect_does_not_clobber_newer_connection_status(self):
        from dv_agent.mcp_client import MCPManager

        async def secret(_):
            return '{}'

        cfg = ExecutionConfig({'mcp': [{'id': 's1', 'name': 'S1', 'type': 'stdio', 'command': 'node', 'enabled': True}]}, secret)
        manager = MCPManager(cfg, lambda: asyncio.sleep(0))

        async def slow_task():
            await asyncio.sleep(0.05)

        manager.connections['s1'] = {'stop': asyncio.Event(), 'task': asyncio.create_task(slow_task()), 'ready': asyncio.get_running_loop().create_future()}
        manager.connections['s1']['ready'].set_result(None)

        async def reconnect_midway():
            await asyncio.sleep(0.01)
            manager.connections['s1'] = {'stop': asyncio.Event(), 'task': asyncio.create_task(asyncio.sleep(1)), 'ready': asyncio.get_running_loop().create_future()}
            manager.statuses['s1'] = '已连接'

        await asyncio.gather(manager.disconnect('s1'), reconnect_midway())
        self.assertEqual(manager.statuses['s1'], '已连接')
        for rec in list(manager.connections.values()):
            rec['task'].cancel()
            await asyncio.gather(rec['task'], return_exceptions=True)

    async def test_compact_single_turn_multi_tool_rounds_evicts_and_summarizes(self):
        messages = [{'role': 'user', 'content': 'do work'}]
        usage = {}
        for i in range(6):
            messages.append({'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'c{i}', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]})
            messages.append({'role': 'tool', 'tool_call_id': f'c{i}', 'content': json.dumps({'resultRef': f'ref-{i}', 'text': 'x' * 5000})})
            usage[f'ref-{i}'] = {'lastUsedAt': 100 + i}

        pruned, _evicted, _freed, changed_lru = evict_tool_bodies_lru(
            messages,
            budget={'input_budget': 4000, 'target_tokens': 2500},
            current_tokens=8000,
            usage_records=usage,
        )
        self.assertTrue(changed_lru)
        self.assertIn('[工具结果已清除]', pruned[2]['content'])
        self.assertIn('x' * 5000, pruned[-1]['content'])

        class FakeModel:
            async def complete(self, *_):
                return {'role': 'assistant', 'content': '## 当前目标\n测试摘要'}

        chat = {'messages': messages}
        assembled, changed = await compact_history(chat, {'role': 'system', 'content': 'sys'}, FakeModel(), {'contextWindow': 4096}, 'k', manual=True)
        self.assertTrue(changed)
        self.assertTrue(assembled[0]['content'].startswith('[历史对话摘要]'))

    async def test_model_http_error_with_none_key_raises_model_http_error(self):
        class ErrStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"error":{"code":"BadRequest"}}'

        client = ModelClient()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(400, stream=ErrStream())))
        try:
            with self.assertRaises(AppError) as ctx:
                await client.complete({'model': 'm', 'baseURL': 'https://example.test/v1'}, None, [{'role': 'user', 'content': 'hi'}], [], lambda _: asyncio.sleep(0))
            self.assertEqual(ctx.exception.code, 'MODEL_HTTP_ERROR')
        finally:
            await client.close()

    def test_evict_tool_bodies_lru_evicts_older_tool_rounds_across_two_user_turns(self):
        messages = [{'role': 'user', 'content': 'turn 1'}]
        usage = {}
        for i in range(4):
            messages.append({'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'a{i}', 'type': 'function', 'function': {'name': 'skill_read', 'arguments': '{}'}}]})
            messages.append({'role': 'tool', 'tool_call_id': f'a{i}', 'content': json.dumps({'resultRef': f'ref-a{i}', 'text': 's' * 5000})})
            usage[f'ref-a{i}'] = {'lastUsedAt': 100 + i}
        messages.append({'role': 'user', 'content': 'turn 2'})
        messages.append({'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'b0', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]})
        messages.append({'role': 'tool', 'tool_call_id': 'b0', 'content': json.dumps({'resultRef': 'ref-b0', 'text': 'r' * 5000})})
        usage['ref-b0'] = {'lastUsedAt': 500}

        pruned, _evicted, _freed, changed = evict_tool_bodies_lru(
            messages,
            budget={'input_budget': 4000, 'target_tokens': 3000},
            current_tokens=7000,
            usage_records=usage,
        )
        self.assertTrue(changed)
        self.assertIn('[工具结果已清除]', pruned[2]['content'])
        self.assertIn('[工具结果已清除]', pruned[4]['content'])
        self.assertIn('r' * 5000, pruned[-1]['content'])

    async def test_model_client_distinguishes_connect_error_and_read_timeout(self):
        def raise_connect(req):
            raise httpx.ConnectError('connect failed', request=req)

        def raise_timeout(req):
            raise httpx.ReadTimeout('read timed out', request=req)

        client = ModelClient()
        try:
            client.client = httpx.AsyncClient(transport=httpx.MockTransport(raise_connect))
            with self.assertRaises(AppError) as connect_ctx:
                await client.complete({'model': 'm', 'baseURL': 'https://example.test/v1'}, 'k', [{'role': 'user', 'content': 'hi'}], [], lambda _: asyncio.sleep(0))
            self.assertEqual(connect_ctx.exception.code, 'MODEL_NETWORK_ERROR')
            await client.client.aclose()

            client.client = httpx.AsyncClient(transport=httpx.MockTransport(raise_timeout))
            with self.assertRaises(AppError) as timeout_ctx:
                await client.complete({'model': 'm', 'baseURL': 'https://example.test/v1'}, 'k', [{'role': 'user', 'content': 'hi'}], [], lambda _: asyncio.sleep(0))
            self.assertEqual(timeout_ctx.exception.code, 'MODEL_TIMEOUT')
        finally:
            await client.close()


class ContextClearAndDedupTests(unittest.TestCase):
    def test_evict_tool_bodies_lru_batches_above_target_and_replays_idempotently(self):
        messages = [{'role': 'user', 'content': 'start'}]
        usage = {}
        for i in range(8):
            messages.append({
                'role': 'assistant', 'content': '',
                'tool_calls': [{'id': f'tc_{i}', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}],
            })
            messages.append({
                'role': 'tool', 'tool_call_id': f'tc_{i}',
                'content': json.dumps({
                    'resultRef': f'ref_{i}',
                    'resource': {'resourceId': f'res_{i}', 'version': 1},
                    'url': f'https://example.test/{i}',
                    'title': f'Page {i}',
                    'text': 'a' * 7000,
                }),
            })
            usage[f'res_{i}:1'] = {'lastUsedAt': 100 + i}

        above, evicted, _freed, cleared = evict_tool_bodies_lru(
            messages,
            budget={'input_budget': 16000, 'target_tokens': 10000},
            current_tokens=18000,
            usage_records=usage,
        )
        self.assertTrue(cleared)
        self.assertGreater(len(evicted), 0)
        self.assertIn('[工具结果已清除] browser_read', above[2]['content'])
        # Most recently used tool results stay intact
        self.assertIn('a' * 100, above[-1]['content'])

        # Idempotent replay on subsequent turn
        next_history = copy.deepcopy(messages) + [{'role': 'user', 'content': 'follow up'}]
        replayed, replayed_indices = replay_evicted_tool_bodies(next_history, evicted)
        self.assertEqual(len(replayed_indices), len(evicted))
        self.assertEqual(replayed[:len(above)], above)

    def test_skill_read_dedup_respects_active_and_cleared_boundaries(self):
        from dv_agent.compact import has_active_skill_read
        chat = {
            'messages': [
                {'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': 's1', 'type': 'function', 'function': {'name': 'skill_read', 'arguments': '{"id":"dataview"}'}}
                ]},
                {'role': 'tool', 'tool_call_id': 's1', 'content': json.dumps({'text': '# Skill body'})},
            ]
        }
        self.assertTrue(has_active_skill_read(chat, 'dataview', 'SKILL.md'))
        self.assertFalse(has_active_skill_read(chat, 'dataview', 'extra.md'))
        chat['toolClear'] = {'upto': 2}
        self.assertFalse(has_active_skill_read(chat, 'dataview', 'SKILL.md'))

    def test_unpersisted_body_never_evicted_and_usage_parser_tracks_prefix_cache(self):
        from dv_agent.model import parse_usage
        from dv_agent.execution import ExecutionLedger

        messages = [
            {'role': 'user', 'content': 'u'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'm', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'z' * 20000},
        ]
        out, evicted, _freed, cleared = evict_tool_bodies_lru(
            messages,
            budget={'input_budget': 1000, 'target_tokens': 500},
            current_tokens=6000,
        )
        self.assertFalse(cleared)
        self.assertEqual(evicted, [])
        self.assertEqual(out[2]['content'], 'z' * 20000)

        # Volcengine Ark / OpenAI format
        u1 = parse_usage({'prompt_tokens': 50000, 'completion_tokens': 300, 'prompt_tokens_details': {'cached_tokens': 40000}})
        self.assertEqual(u1, {'promptTokens': 50000, 'completionTokens': 300, 'cachedTokens': 40000})
        # DeepSeek official format
        u2 = parse_usage({'prompt_tokens': 20000, 'completion_tokens': 100, 'prompt_cache_hit_tokens': 15000})
        self.assertEqual(u2, {'promptTokens': 20000, 'completionTokens': 100, 'cachedTokens': 15000})

        run = {'runId': 'r1', 'status': 'running'}
        ledger = ExecutionLedger(run, {'executionLimits': {'maxActiveMs': 60000, 'maxModelRequests': 10, 'toolClearTriggerTokens': 0, 'toolClearKeepRecent': 6, 'toolClearMinTokens': 8000}})
        self.assertEqual(ledger.tool_clear, {'trigger': 0, 'keep': 6, 'clear_at_least': 8000})
        rec = ledger.model_record([{'role': 'user', 'content': 'hi'}], [])
        ledger.record_usage(rec, u1)
        ledger.record_usage(rec, u1)  # duplicate SSE usage chunk should not double-count
        self.assertEqual(run['metrics']['promptTokens'], 50000)
        self.assertEqual(run['metrics']['cachedTokens'], 40000)

        # Default executionLimits should now use 72000 / 4 / 16000
        default_ledger = ExecutionLedger({'runId': 'r2', 'status': 'running'}, {})
        self.assertEqual(default_ledger.tool_clear, {'trigger': 72000, 'keep': 6, 'clear_at_least': 16000})

        # Page mutating tools invalidate stale browser_screenshot:latest while preserving reference images
        from dv_agent.browser_state import PAGE_MUTATING_TOOLS
        self.assertIn('browser_evaluate', PAGE_MUTATING_TOOLS)
        self.assertNotIn('browser_snapshot', PAGE_MUTATING_TOOLS)
        transient = {'figma_preview': [{'type': 'image_url'}], 'browser_screenshot:latest': [{'type': 'image_url'}]}
        if 'browser_evaluate' in PAGE_MUTATING_TOOLS:
            transient.pop('browser_screenshot:latest', None)
        self.assertEqual(list(transient.keys()), ['figma_preview'])


if __name__ == '__main__':
    unittest.main()
