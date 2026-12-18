import copy
import unittest
from types import SimpleNamespace

from dv_agent.compact import (
    _mask_tool_observation,
    archived_skill_reads,
    clear_tool_results,
    compact_history,
    estimate_messages_tokens,
    pinned_skill_contents,
)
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
        chat['messages'][-1]['content'] = 'x' * 20000
        before = copy.deepcopy(chat['messages'])
        runtime = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=Forbidden(), checkpoint=checkpoint)
        context = SimpleNamespace(runtime=runtime, chat=chat, run={'tabId':'t'}, skill=None,
                                  tools=SimpleNamespace(), model={'contextWindow':4096}, key='')
        with self.assertRaises(AppError) as raised:
            await AgentExecutor().execute(context)
        self.assertEqual(raised.exception.code, 'CONTEXT_LIMIT')
        self.assertEqual(chat['messages'], before)

    def chat(self, rounds: int = 5):
        messages = [{'role': 'user', 'content': 'goal'}]
        for i in range(rounds):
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
        chat['messages'][-1]['content'] = 'x' * 20000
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
        chat = self.chat(rounds=12)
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

    async def test_compaction_prunes_large_tools_to_1500_chars_and_uses_low_reasoning(self):
        seen_configs = []
        seen_prompts = []

        class Model:
            async def complete(self, model_config, api_key, messages, tools, delta):
                seen_configs.append(model_config)
                seen_prompts.append(messages[-1]['content'])
                return {'content': '## 当前目标\n单次摘要完成'}

        chat = {
            'messages': [
                {'role': 'user', 'content': 'u1'},
                {'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': 's1', 'function': {'name': 'skill_read', 'arguments': '{"id":"skill-dataview","file":"SKILL.md"}'}},
                    {'id': 'b1', 'function': {'name': 'browser_eval', 'arguments': '{}'}},
                ]},
                {'role': 'tool', 'tool_call_id': 's1', 'content': '{"text":"# Skill\\n' + ('a' * 12000) + '"}'},
                {'role': 'tool', 'tool_call_id': 'b1', 'content': '{"resultRef":"ref-123","data":"' + ('b' * 8000) + '"}'},
                {'role': 'user', 'content': 'u2'},
            ],
            'traces': [],
        }
        history, changed = await compact_history(
            chat,
            {'role': 'system', 'content': 'sys'},
            Model(),
            {'contextWindow': 131072, 'reasoningEffort': 'high'},
            '',
            manual=True,
        )
        self.assertTrue(changed)
        self.assertEqual(len(seen_configs), 1)
        self.assertEqual(seen_configs[0]['reasoningEffort'], 'low')
        self.assertIn('[已读取技能文档: skill-dataview / SKILL.md]', seen_prompts[0])
        self.assertIn('...[摘要前截断，原长', seen_prompts[0])
        self.assertIn('resultRef=ref-123', seen_prompts[0])
        self.assertNotIn('a' * 500, seen_prompts[0])
        self.assertNotIn('b' * 2000, seen_prompts[0])
        self.assertEqual(history[-1]['content'], 'u2')

    def test_pinned_skill_contents_preserves_skill_md_and_enriches_reference_titles(self):
        chat = {
            'messages': [
                {'role': 'user', 'content': 'goal'},
                {'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': 'c1', 'function': {'name': 'skill_read', 'arguments': '{"id":"skill-dataview","file":"SKILL.md"}'}},
                    {'id': 'c2', 'function': {'name': 'skill_read', 'arguments': '{"id":"skill-dataview","file":"references/bar.md"}'}},
                ]},
                {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"text":"---\\nname: skill-dataview\\n---\\n# Core Rules\\nKeep me"}'},
                {'role': 'tool', 'tool_call_id': 'c2', 'content': '{"text":"# 柱状图表 dataviewbar\\nDetails..."}'},
                {'role': 'user', 'content': 'next'},
            ],
            'compact': {'upto': 4, 'summary': 'sum'},
            'traces': [],
        }
        pinned = pinned_skill_contents(chat)
        self.assertEqual(len(pinned), 1)
        self.assertEqual(pinned[0]['id'], 'skill-dataview')
        self.assertIn('# Core Rules', pinned[0]['text'])

        archived = archived_skill_reads(chat)
        self.assertEqual(archived, [
            {'id': 'skill-dataview', 'file': 'references/bar.md', 'title': '# 柱状图表 dataviewbar'}
        ])

    def test_mask_tool_observation_preserves_result_ref(self):
        raw = '{"resultRef": "abc-999", "url": "http://localhost:8080", "preview": "' + ('x' * 500) + '"}'
        masked = _mask_tool_observation(raw, 'mcp_figma')
        self.assertIn('ref=abc-999', masked)
        self.assertIn('tool_result_read(ref=abc-999)', masked)

    def test_clear_tool_results_falls_back_to_keep_1_when_recent_tools_dominate(self):
        messages = [{'role': 'user', 'content': 'goal'}]
        for i in range(4):
            messages.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(i), 'function': {'name': 'browser_eval', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': 'x' * 5000},
            ])
        chat = {'messages': messages, 'traces': []}
        cleared_history, changed = clear_tool_results(chat, copy.deepcopy(messages), trigger=3000, keep=4, clear_at_least=1000)
        self.assertTrue(changed)
        masked_count = sum(1 for m in cleared_history if m.get('role') == 'tool' and str(m.get('content', '')).startswith('[工具结果已清除]'))
        self.assertEqual(masked_count, 3)

    def test_clear_tool_results_clears_all_before_keep_and_preserves_skills_first(self):
        messages = [{'role': 'user', 'content': 'goal'}]
        messages.extend([
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'sk1', 'function': {'name': 'skill_read', 'arguments': '{"id":"s","files":["references/bar.md","references/pie.md"]}'}}]},
            {'role': 'tool', 'tool_call_id': 'sk1', 'content': '{"id":"s","files":{"references/bar.md":"' + ('s' * 1500) + '"}}'},
        ])
        for i in range(6):
            messages.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'e{i}', 'function': {'name': 'browser_eval', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'e{i}', 'content': 'x' * 4000},
            ])
        chat = {'messages': messages, 'traces': []}
        cleared, changed = clear_tool_results(chat, copy.deepcopy(messages), trigger=6000, keep=2, clear_at_least=2000)
        self.assertTrue(changed)
        self.assertTrue(chat['toolClear']['preserveSkills'])
        # skill_read preserved in pass 1 while older browser_eval results are cleared until waterline headroom
        sk_msg = next(m for m in cleared if m.get('tool_call_id') == 'sk1')
        self.assertFalse(sk_msg['content'].startswith('[工具结果已清除]'))
        cleared_evals = [m for m in cleared if m.get('role') == 'tool' and m.get('tool_call_id', '').startswith('e') and m['content'].startswith('[工具结果已清除]')]
        self.assertEqual(len(cleared_evals), 3)
        # Replaying with trigger=0 is deterministic and still preserves skill_read
        replayed, changed2 = clear_tool_results(chat, copy.deepcopy(messages), trigger=0, keep=2)
        self.assertFalse(changed2)
        self.assertEqual(replayed, cleared)

    def test_mask_tool_observation_preserves_skill_read_files(self):
        raw = '{"id":"s","files":{"references/bar.md":"' + ('x' * 500) + '","references/pie.md":"ok"}}'
        masked = _mask_tool_observation(raw, 'skill_read')
        self.assertIn('files=references/bar.md, references/pie.md', masked)
