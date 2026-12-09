import copy
import unittest
from types import SimpleNamespace

from dv_agent.compact import compact_history, estimate_messages_tokens
from dv_agent.errors import AppError
from dv_agent.runtime import AgentExecutor


class ManualCompactTests(unittest.IsolatedAsyncioTestCase):
    async def test_executor_overflow_stops_before_model_request_without_deleting_history(self):
        class Forbidden:
            async def complete(self, *_):
                raise AssertionError('model called after overflow')
        async def checkpoint():
            pass
        chat = self.chat()
        before = copy.deepcopy(chat['messages'])
        runtime = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=Forbidden(), checkpoint=checkpoint)
        context = SimpleNamespace(runtime=runtime, chat=chat, run={'tabId':'t'}, skill=None,
                                  tools=SimpleNamespace(), model={'contextWindow':4096}, key='')
        with self.assertRaises(AppError) as raised:
            await AgentExecutor().execute(context)
        self.assertEqual(raised.exception.code, 'CONTEXT_LIMIT')
        self.assertEqual(chat['messages'], before)

    def chat(self):
        messages = [{'role': 'user', 'content': 'goal'}]
        for i in range(5):
            messages.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(i), 'function': {'name': 'read', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': 'x' * 5000},
            ])
        return {'messages': messages, 'traces': []}

    async def test_normal_history_never_summarizes_prunes_or_drops_even_over_limit(self):
        class Forbidden:
            async def complete(self, *_):
                raise AssertionError('automatic model request')
        chat = self.chat()
        before = copy.deepcopy(chat['messages'])
        history, _ = await compact_history(chat, {'role': 'system', 'content': ''}, Forbidden(), {'contextWindow': 4096}, '')
        self.assertEqual(history, before)
        self.assertEqual(chat['messages'], before)
        self.assertNotIn('compact', chat)
        self.assertGreater(chat['context']['tokens'], 4096)

    async def test_manual_below_threshold_keeps_latest_turn_and_original_messages(self):
        class Model:
            async def complete(self, *_):
                return {'content': 'summary'}
        chat = {'messages': [{'role': 'user', 'content': 'old'}, {'role': 'assistant', 'content': 'answer'},
                             {'role': 'user', 'content': 'latest'}]}
        before = copy.deepcopy(chat['messages'])
        history, _ = await compact_history(chat, {}, Model(), {}, '', manual=True)
        self.assertEqual(chat['compact'], {'upto': 2, 'summary': 'summary'})
        self.assertEqual(history[-1], before[-1])
        self.assertEqual(chat['messages'], before)
        # Existing saved summary is used without another compaction.
        history2, _ = await compact_history(chat, {}, None, {}, '')
        self.assertEqual(history, history2)

    async def test_overflow_chunking_pairs_and_failure_atomicity(self):
        requests = []
        class Model:
            async def complete(self, config, key, messages, *_):
                requests.append(messages)
                return {'content': 'summary of goal'}
        chat = self.chat()
        original = copy.deepcopy(chat)
        history, _ = await compact_history(chat, {}, Model(), {'contextWindow': 4096}, '', manual=True)
        self.assertGreater(len(requests), 1)
        self.assertTrue(all(estimate_messages_tokens(ms) < 4096 for ms in requests))
        pending = set()
        for msg in history:
            pending.update(c['id'] for c in msg.get('tool_calls', []))
            if msg['role'] == 'tool':
                self.assertIn(msg['tool_call_id'], pending)
                pending.remove(msg['tool_call_id'])
        self.assertFalse(pending)
        self.assertEqual(chat['messages'], original['messages'])
        class Failed:
            async def complete(self, *_):
                raise AppError('fixture failure')
        with self.assertRaisesRegex(AppError, 'fixture failure'):
            await compact_history(original, {}, Failed(), {}, '', manual=True)
        self.assertNotIn('compact', original)
        with self.assertRaises(AppError):
            await compact_history({'messages': [{'role': 'user', 'content': 'only'}]}, {}, Model(), {}, '', manual=True)

    def test_resolve_context_budget_scales_with_model_window(self):
        from dv_agent.compact import resolve_context_budget
        b32 = resolve_context_budget({'contextWindow': 32768})
        b200 = resolve_context_budget({'contextWindow': 200000})
        self.assertLess(b32['trigger'], b32['auto_compact_trigger'])
        self.assertLess(b32['auto_compact_trigger'], b32['usable_limit'])
        self.assertLess(b32['trigger'], 32768)
        self.assertGreater(b200['trigger'], 100000)

    async def test_auto_compact_triggers_at_85_percent_without_manual_flag(self):
        class Model:
            async def complete(self, model_config, api_key, messages, tools, delta):
                return {'content': '## 当前目标\n自动压缩摘要'}

        chat = {'messages': [
            {'role': 'user', 'content': 'u1 ' + ('x' * 600)},
            {'role': 'assistant', 'content': 'a1 ' + ('y' * 600)},
            {'role': 'user', 'content': 'u2'},
        ]}
        history, changed = await compact_history(chat, {'role': 'system', 'content': 'sys'}, Model(), {'contextWindow': 16384}, '', manual=False, auto_trigger=100, current_tokens=200)
        self.assertTrue(changed)
        self.assertTrue(chat['context']['compacted'])
        self.assertIn('[历史对话摘要]', history[0]['content'])
