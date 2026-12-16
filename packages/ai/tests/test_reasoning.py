import asyncio
import copy
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import httpx

from dv_agent.errors import AppError
from dv_agent.model import ModelClient
from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry


class ReasoningTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_reasoning_aliases_are_separate_from_answer_and_tools(self):
        parts = [{'reasoning_content': '先检查'}, {'reasoning': '当前页面'}, {'content': '我来读取。'},
                 {'tool_calls': [{'index': 0, 'id': 'call', 'function': {'name': 'read', 'arguments': '{}'}}]}]
        raw = ''.join('data: ' + json.dumps({'choices': [{'delta': part}]}) + '\n\n' for part in parts) + 'data: [DONE]\n\n'
        client = ModelClient()
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=raw, headers={'content-type': 'text/event-stream'})))
        reasoning, content, phases = [], [], []
        async def think(text):
            reasoning.append(text)
        async def delta(text):
            content.append(text)
        async def phase(value):
            phases.append(value)
        try:
            result = await client.complete({'baseURL': 'https://test/v1', 'model': 'm'}, '', [], [], delta, on_phase=phase, on_reasoning=think)
        finally:
            await client.close()
        self.assertEqual(reasoning, ['先检查', '当前页面'])
        self.assertEqual(content, ['我来读取。'])
        self.assertEqual(phases, ['thinking', 'generating', 'tool_calls'])
        self.assertEqual(result['reasoning'], '先检查当前页面')
        self.assertEqual(result['content'], '我来读取。')
        self.assertEqual(result['tool_calls'][0]['id'], 'call')

    async def test_json_reasoning_and_incomplete_reasoning_are_delivered(self):
        for field in ['reasoning_content', 'reasoning']:
            with self.subTest(field=field):
                client = ModelClient()
                await client.client.aclose()
                client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={'choices': [{'message': {field: '思考内容', 'content': '答案'}}]})))
                received = []
                async def delta(_):
                    pass
                async def think(text):
                    received.append(text)
                try:
                    result = await client.complete({'baseURL': 'https://test/v1', 'model': 'm'}, '', [], [], delta, on_reasoning=think)
                finally:
                    await client.close()
                self.assertEqual(received, ['思考内容'])
                self.assertEqual(result['reasoning'], '思考内容')
        client = ModelClient()
        await client.client.aclose()
        raw = 'data: ' + json.dumps({'choices': [{'delta': {'reasoning_content': '未完成的思考'}}]}) + '\n\n'
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=raw, headers={'content-type': 'text/event-stream'})))
        received = []
        try:
            with self.assertRaises(AppError):
                await client.complete({'baseURL': 'https://test/v1', 'model': 'm'}, '', [], [], delta, on_reasoning=think)
        finally:
            await client.close()
        self.assertEqual(received, ['未完成的思考'])

    async def test_runtime_snapshots_reasoning_without_sending_it_back_as_history(self):
        events, requests, checkpoints = [], [], []
        clock = [10.0]
        registry = ToolRegistry()
        async def tool(_):
            return {'value': 'read'}
        registry.register({'type': 'function', 'function': {'name': 'read'}}, tool)
        async def complete(config, key, messages, tools, delta, *, on_reasoning, on_phase):
            requests.append(copy.deepcopy(messages))
            await on_phase('thinking')
            await on_reasoning('思考一')
            clock[0] += 1
            await on_reasoning('，思考二')
            clock[0] += 1
            await on_phase('generating')
            clock[0] += 50  # Answer generation is not thinking time.
            await delta('读取中' if len(requests) == 1 else '最终答案')
            result = {'role': 'assistant', 'content': '读取中' if len(requests) == 1 else '最终答案', 'reasoning': '思考一，思考二'}
            if len(requests) == 1:
                result['tool_calls'] = [{'id': 'read-1', 'type': 'function', 'function': {'name': 'read', 'arguments': '{}'}}]
            return result
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': '开始'}], 'traces': []}
        async def event(kind, **value):
            events.append(value)
        async def checkpoint():
            checkpoints.append(copy.deepcopy(chat))
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), event=event, checkpoint=checkpoint)
        with patch('dv_agent.model_service.time', SimpleNamespace(monotonic=lambda: clock[0])):
            await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 't'}, chat, {}, '', registry, rt))
        self.assertTrue(any(e['content'] == '' and e['reasoning'] == '思考一，思考二' and e['reasoningStatus'] == 'thinking' for e in events))
        self.assertEqual({e['messageIndex'] for e in events}, {1, 3})
        self.assertEqual(chat['messages'][1]['reasoningStatus'], 'completed')
        self.assertEqual(chat['messages'][1]['reasoningElapsedMs'], 2000)
        self.assertEqual(chat['messages'][3]['reasoningElapsedMs'], 2000)
        self.assertEqual(chat['messages'][3]['runId'], 'r')
        self.assertEqual(checkpoints[-1]['messages'][3]['reasoning'], '思考一，思考二')
        self.assertFalse(any(any(field in m for field in ['reasoning', 'reasoningStatus', 'reasoningElapsedMs', 'runId']) for m in requests[-1]))

    async def test_runtime_keeps_partial_reasoning_on_failure_or_cancel(self):
        for exception, status in [(AppError('connection lost'), 'failed'), (asyncio.CancelledError(), 'cancelled')]:
            with self.subTest(status=status):
                async def complete(config, key, messages, tools, delta, *, on_reasoning):
                    await on_reasoning('已收到的思考')
                    raise exception
                async def noop(*_, **__):
                    pass
                chat = {'id': 'c', 'messages': [{'role': 'user', 'content': '开始'}], 'traces': []}
                rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), event=noop, checkpoint=noop)
                with self.assertRaises(type(exception)):
                    await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 't'}, chat, {}, '', ToolRegistry(), rt))
                self.assertEqual(chat['messages'][-1]['reasoning'], '已收到的思考')
                self.assertEqual(chat['messages'][-1]['reasoningStatus'], status)
