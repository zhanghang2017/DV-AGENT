import asyncio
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
from dv_agent.compact import compact_history, prune_tool_outputs


class ModelTests(unittest.IsolatedAsyncioTestCase):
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
        async def delta(text):
            deltas.append(text)
        try:
            result = await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, 'fixture-key', [], [], delta)
            self.assertEqual(''.join(deltas), '你好')
            self.assertEqual(result['tool_calls'][0]['function']['arguments'], '{}')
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
                    asyncio.get_running_loop().call_soon(runtime.task.cancel)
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
        await runtime.task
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
        await runtime.task
        self.assertEqual(result['runId'], 'r')
        self.assertEqual(recorded[-1]['run']['status'], 'succeeded')
        self.assertEqual([r['sequence'] for r in recorded], [1, 2])
        self.assertIsNone(runtime.running)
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
    async def test_prune_old_browser_read_outputs_keeps_recent_turns(self):
        big_page = json.dumps({'url': 'https://example.test/old', 'title': 'Old', 'text': 'x' * 5000, 'elements': [{'ref': '1'}]}, ensure_ascii=False)
        recent_page = json.dumps({'url': 'https://example.test/new', 'title': 'New', 'text': 'y' * 5000, 'elements': [{'ref': '2'}]}, ensure_ascii=False)
        messages = [
            {'role': 'user', 'content': 't1'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': big_page},
            {'role': 'user', 'content': 't2'},
            {'role': 'assistant', 'content': 'ok2'},
            {'role': 'user', 'content': 't3'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c2', 'type': 'function', 'function': {'name': 'browser_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c2', 'content': recent_page},
        ]
        pruned = prune_tool_outputs(messages, keep_recent_turns=2)
        self.assertIn('compacted', pruned[2]['content'])
        self.assertNotIn('x' * 100, pruned[2]['content'])
        self.assertEqual(pruned[7]['content'], recent_page)

    async def test_auto_compact_summarizes_and_preserves_ui_messages(self):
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
        history, changed = await compact_history(chat, system, FakeModel(), {'contextWindow': 4096}, '')
        self.assertTrue(changed)
        self.assertEqual(len(calls), 1)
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


if __name__ == '__main__':
    unittest.main()
