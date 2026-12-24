import copy
import json
import unittest
from types import SimpleNamespace

from dv_agent.compact import (
    _mask_tool_observation,
    archived_skill_reads,
    compact_history,
    estimate_messages_tokens,
    pinned_skill_contents,
)
from dv_agent.context_projection import evict_tool_bodies_lru, replay_evicted_tool_bodies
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
        raw = '{"resultRef": "abc-999", "url": "http://localhost:8080", "preview": "' + ('x' * 2200) + '"}'
        masked = _mask_tool_observation(raw, 'mcp_figma')
        self.assertIn('ref=abc-999', masked)
        self.assertIn('tool_result_read(ref=abc-999)', masked)

    def test_evict_tool_bodies_lru_evicts_cold_and_keeps_warm_tail(self):
        messages = [{'role': 'user', 'content': 'goal'}]
        usage = {}
        for i in range(4):
            messages.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(i), 'function': {'name': 'browser_eval', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': json.dumps({'resultRef': f'ref-{i}', 'text': 'x' * 5000})},
            ])
            usage[f'ref-{i}'] = {'lastUsedAt': 100 + i}
        cleared_history, evicted, _freed, changed = evict_tool_bodies_lru(
            copy.deepcopy(messages),
            budget={'input_budget': 3000, 'target_tokens': 1600},
            current_tokens=5000,
            usage_records=usage,
        )
        self.assertTrue(changed)
        masked_count = sum(1 for m in cleared_history if m.get('role') == 'tool' and str(m.get('content', '')).startswith('[工具结果已清除]'))
        self.assertEqual(masked_count, len(evicted))
        self.assertGreaterEqual(masked_count, 2)

    def test_evict_tool_bodies_lru_respects_protected_refs_and_replays(self):
        messages = [{'role': 'user', 'content': 'goal'}]
        messages.extend([
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'sk1', 'function': {'name': 'skill_read', 'arguments': '{"id":"s","files":["references/bar.md","references/pie.md"]}'}}]},
            {'role': 'tool', 'tool_call_id': 'sk1', 'content': '{"resultRef":"ref-sk1","id":"s","files":{"references/bar.md":"' + ('s' * 2500) + '"}}'},
        ])
        usage = {'ref-sk1': {'lastUsedAt': 10}}
        for i in range(6):
            messages.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'e{i}', 'function': {'name': 'browser_eval', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'e{i}', 'content': json.dumps({'resultRef': f'ref-e{i}', 'text': 'x' * 4000})},
            ])
            usage[f'ref-e{i}'] = {'lastUsedAt': 100 + i}
        cleared, evicted, _freed, changed = evict_tool_bodies_lru(
            copy.deepcopy(messages),
            budget={'input_budget': 6000, 'target_tokens': 3600},
            current_tokens=7500,
            usage_records=usage,
            protected_refs={'ref-sk1'},
        )
        self.assertTrue(changed)
        sk_msg = next(m for m in cleared if m.get('tool_call_id') == 'sk1')
        self.assertFalse(sk_msg['content'].startswith('[工具结果已清除]'))
        replayed, _ = replay_evicted_tool_bodies(copy.deepcopy(messages), evicted)
        self.assertEqual(replayed, cleared)

    def test_mask_tool_observation_preserves_skill_read_files(self):
        raw = '{"id":"s","files":{"references/bar.md":"' + ('x' * 2200) + '","references/pie.md":"ok"}}'
        masked = _mask_tool_observation(raw, 'skill_read')
        self.assertIn('files=references/bar.md, references/pie.md', masked)

    def test_evict_tool_bodies_lru_preserves_small_receipts_and_control_tools(self):
        messages = [
            {'role': 'user', 'content': 'goal'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'ask1', 'function': {'name': 'ask_user', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'ask1', 'content': '{"resultRef":"ref-ask1","answered":true,"selectedIds":["module"],"selectedLabels":["仅实现模块"],"detail":"' + ('u' * 2400) + '"}'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'rec1', 'function': {'name': 'mcp_export', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'rec1', 'content': '{"resultRef":"ref-rec1","filename":"out.png","path":"C:/tmp/out.png","note":"' + ('r' * 600) + '"}'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'big1', 'function': {'name': 'mcp_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'big1', 'content': '{"resultRef":"ref-big1","content":[{"type":"text","text":"{\\"id\\":\\"item-1\\",\\"payload\\":\\"' + ('z' * 4000) + '\\"}"}]}'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'big2', 'function': {'name': 'mcp_read', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'big2', 'content': json.dumps({'resultRef': 'ref-big2', 'text': 'w' * 4000})},
        ]
        cleared, _evicted, _freed, changed = evict_tool_bodies_lru(
            copy.deepcopy(messages),
            budget={'input_budget': 2000, 'target_tokens': 1000},
            current_tokens=4000,
            usage_records={'ref-big1': {'lastUsedAt': 10}, 'ref-big2': {'lastUsedAt': 200}},
            excluded_tools={'ask_user'},
        )
        self.assertTrue(changed)
        by_id = {m['tool_call_id']: m['content'] for m in cleared if m.get('role') == 'tool'}
        # Control tool excluded even when > 2000 chars
        self.assertIn('"selectedIds":["module"]', by_id['ask1'])
        # Compact receipt (<= 2000 chars) preserved verbatim
        self.assertIn('"path":"C:/tmp/out.png"', by_id['rec1'])
        # Large MCP envelope cleared with neutral hint and ref (no re-invoke instruction)
        self.assertTrue(by_id['big1'].startswith('[工具结果已清除]'))
        self.assertIn('ref=ref-big1', by_id['big1'])
        self.assertNotIn('请重新调用', by_id['big1'])

    async def test_tier1_to_tier2_handoff_when_clear_cannot_free_tokens(self):
        from unittest.mock import AsyncMock
        from dv_agent.react_context import ContextService
        from dv_agent.execution import ExecutionLedger

        messages = [{'role': 'user', 'content': 'goal'}]
        for i in range(8):
            messages.extend([
                {'role': 'assistant', 'content': 'reasoning ' + ('a' * 2000), 'tool_calls': [{'id': f'r{i}', 'function': {'name': 'mcp_small', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'r{i}', 'content': '{"ok":true,"note":"' + ('s' * 800) + '"}'},
            ])
        chat = {'id': 'c1', 'messages': messages, 'traces': [], 'context': {'tokens': 0, 'limit': 131072, 'compacted': False}}
        run = {'runId': 'run1', 'status': 'running', 'metrics': {'modelRequests': 1}}
        ledger = ExecutionLedger(run, {'executionLimits': {'toolClearTriggerTokens': 4000, 'toolClearKeepRecent': 2, 'toolClearMinTokens': 1000}})
        summary_calls = []

        async def complete(cfg, key, msgs, tools, delta):
            summary_calls.append(msgs)
            return {'content': '## 当前目标\n已完成汇总'}

        summary_model = SimpleNamespace(complete=complete)
        rt = SimpleNamespace(
            config=SimpleNamespace(settings={'skills': []}),
            checkpoint=AsyncMock(),
        )
        tools = SimpleNamespace(
            entries={},
            definitions=[],
            classifications={},
            limit=lambda settings, name: 20,
            descriptor=lambda name: None,
        )
        context = SimpleNamespace(
            model={'model': 'test', 'contextWindow': 131072},
            key='',
            tools=tools,
            tab_url='',
            tab_title='',
            tab_context=[],
        )
        media = SimpleNamespace(build_visual_context_message=lambda: None, prune_stale_images=lambda **kw: 0, prune_for_compaction=lambda: None)
        svc = ContextService()
        await svc.prepare_step(
            context=context,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=summary_model,
            media=media,
            system={'role': 'system', 'content': 'sys'},
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            total_tool_rounds=1,
            tool_counts={},
            node_prompt='',
            tool_filter=None,
            pending_feedback=None,
        )
        self.assertEqual(len(summary_calls), 1)
        self.assertIsInstance(chat.get('compact'), dict)
        self.assertGreater(chat['compact']['upto'], 0)

    async def test_protected_clear_policy_and_two_tier1_clears_escalate_to_tier2(self):
        from unittest.mock import AsyncMock
        from dv_agent.react_context import ContextService
        from dv_agent.execution import ExecutionLedger
        from dv_agent.tool_registry import ToolDescriptor

        def _make_messages():
            msgs = [{'role': 'user', 'content': 'goal'}]
            msgs.extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'kb1', 'function': {'name': 'knowledge_read', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 'kb1', 'content': 'k' * 5000},
            ])
            for i in range(6):
                msgs.extend([
                    {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'e{i}', 'function': {'name': 'mcp_dump', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': f'e{i}', 'content': json.dumps({'resultRef': f'ref-e{i}', 'text': 'd' * 5000})},
                ])
            return msgs

        chat = {'id': 'c2', 'messages': _make_messages(), 'traces': [], 'context': {'tokens': 0, 'limit': 131072, 'compacted': False}}
        run = {'runId': 'run2', 'status': 'running', 'metrics': {'modelRequests': 3}}
        ledger = ExecutionLedger(run, {'executionLimits': {'toolClearTriggerTokens': 4000, 'toolClearKeepRecent': 1, 'toolClearMinTokens': 500}})
        summary_calls = []
        prune_calls = []

        async def complete(cfg, key, msgs, tools, delta):
            summary_calls.append(msgs)
            return {'content': '## 摘要\n已固化'}

        summary_model = SimpleNamespace(complete=complete)
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), checkpoint=AsyncMock())
        kb_desc = ToolDescriptor(
            name='knowledge_read', category='readonly', source='builtin', protocol=None,
            limit_key='knowledge_read', original_name='knowledge_read', deferred=False, clear_policy='protected',
        )
        tools = SimpleNamespace(
            entries={}, definitions=[], classifications={}, descriptors={'knowledge_read': kb_desc},
            limit=lambda settings, name: 20, descriptor=lambda name: kb_desc if name == 'knowledge_read' else None,
        )
        context = SimpleNamespace(
            model={'model': 'test', 'contextWindow': 131072}, key='', tools=tools, tab_url='', tab_title='', tab_context=[],
        )
        media = SimpleNamespace(
            build_visual_context_message=lambda: None,
            prune_stale_images=lambda **kw: prune_calls.append(kw.get('current_round')) or 0,
            prune_for_compaction=lambda: None,
        )
        svc = ContextService()

        # Round 1: Tier 1 clears ephemeral outputs while protecting `knowledge_read`; image pruning runs independently
        await svc.prepare_step(
            context=context, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=summary_model, media=media,
            system={'role': 'system', 'content': 'sys'}, workflow=None, final_reply=False, soft_land_reason=None,
            total_tool_rounds=1, tool_counts={}, node_prompt='', tool_filter=None, pending_feedback=None,
        )
        self.assertEqual(len(prune_calls), 1)
        self.assertEqual(len(summary_calls), 0)
        self.assertEqual(chat['compact']['clearRoundsSinceCompact'], 1)
        kb_msg = next(m for m in chat['messages'] if m.get('tool_call_id') == 'kb1')
        self.assertEqual(kb_msg['content'], 'k' * 5000)

        # Round 2: Append more ephemeral output and trigger 2nd Tier 1 clear
        for i in range(6, 10):
            chat['messages'].extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'e{i}', 'function': {'name': 'mcp_dump', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'e{i}', 'content': json.dumps({'resultRef': f'ref-e{i}', 'text': 'd' * 5000})},
            ])
        await svc.prepare_step(
            context=context, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=summary_model, media=media,
            system={'role': 'system', 'content': 'sys'}, workflow=None, final_reply=False, soft_land_reason=None,
            total_tool_rounds=2, tool_counts={}, node_prompt='', tool_filter=None, pending_feedback=None,
        )
        self.assertEqual(len(summary_calls), 0)
        self.assertEqual(chat['compact']['clearRoundsSinceCompact'], 2)

        # Round 3: Append more ephemeral output -> must escalate directly to Tier 2 autocompact and reset counter
        for i in range(10, 14):
            chat['messages'].extend([
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'e{i}', 'function': {'name': 'mcp_dump', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'e{i}', 'content': json.dumps({'resultRef': f'ref-e{i}', 'text': 'd' * 5000})},
            ])
        await svc.prepare_step(
            context=context, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=summary_model, media=media,
            system={'role': 'system', 'content': 'sys'}, workflow=None, final_reply=False, soft_land_reason=None,
            total_tool_rounds=3, tool_counts={}, node_prompt='', tool_filter=None, pending_feedback=None,
        )
        self.assertEqual(len(summary_calls), 1)
        self.assertEqual(chat['compact']['clearRoundsSinceCompact'], 0)
        self.assertGreater(chat['compact']['upto'], 0)

    def test_compaction_model_config_caps_max_tokens_and_steps_down_reasoning(self):
        from dv_agent.model import compaction_model_config

        cfg1 = compaction_model_config({'model': 'm', 'reasoningEffort': 'high', 'maxTokens': 16000})
        self.assertEqual(cfg1['reasoningEffort'], 'low')
        self.assertEqual(cfg1['maxTokens'], 4096)

        cfg2 = compaction_model_config({'model': 'm', 'adaptiveReasoning': False})
        self.assertEqual(cfg2['maxTokens'], 4096)

        cfg3 = compaction_model_config({'model': 'm', 'maxTokens': 1200})
        self.assertEqual(cfg3['maxTokens'], 1200)
