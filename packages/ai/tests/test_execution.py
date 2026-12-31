import asyncio
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dv_agent.execution import ExecutionLedger, BudgetExceeded, empty_notes, validate_notes
from dv_agent.errors import AppError
from dv_agent.context import ExecutionConfig
from dv_agent.runtime import TaskRuntime, AgentExecutor, ToolRegistry, RunContext


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def test_monotonic_accounting_excludes_authorization_and_freezes_limits(self):
        seconds = 0
        run = {'runId': 'r'}
        settings = {'executionLimits': {'maxActiveMs': 5000, 'maxModelRequests': 2}}
        with patch('dv_agent.execution.time', SimpleNamespace(monotonic=lambda: seconds)):
            ledger = ExecutionLedger(run, settings)
            row = {'id': 'tool'}
            ledger.begin(row, 'tool')
            seconds = 1
            ledger.permission(True)
            seconds = 11
            ledger.permission(True)
            ledger.check()
            ledger.permission(False)
            ledger.permission(False)
            seconds = 13
            ledger.finish(row, 'succeeded')
            self.assertEqual(row['durationMs'], 3000)
            self.assertEqual(row['authorizationMs'], 10000)
            self.assertEqual(run['metrics']['authorizationMs'], 10000)
            settings['executionLimits']['maxActiveMs'] = 0
            seconds = 16
            with self.assertRaises(BudgetExceeded):
                ledger.check()
            self.assertEqual(run['executionLimits']['maxActiveMs'], 5000)

    def test_failure_signatures_are_generic_and_script_strings_remain_exact(self):
        ledger = ExecutionLedger({'runId': 'r'}, {})
        self.assertFalse(ledger.record_call_outcome('provider:A', {'a': 1, 'b': 2}, True)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('provider:A', {'b': 2, 'a': 1}, True)['repeat_warning'])
        self.assertTrue(ledger.record_call_outcome('provider:A', {'a': 1, 'b': 2}, True)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('provider:B', {'a': 1, 'b': 2}, True)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('provider:A', {'a': 1, 'b': 2}, False)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('provider:A', {'a': 1, 'b': 2}, True)['repeat_warning'])
        for _ in range(3):
            self.assertFalse(ledger.record_call_outcome('reader', {'ok': False}, False)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('script', {'script': 'x()'}, True)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('script', {'script': 'x( )'}, True)['repeat_warning'])
        self.assertFalse(ledger.record_call_outcome('script', {'script': 'x()'}, True)['repeat_warning'])

    def test_notebook_validation_is_structural_and_bounded(self):
        chat = {'traces': [{'id': 'proof'}]}
        state = {**empty_notes(), 'goal': 'Arbitrary system', 'completed': ['model claim'], 'references': ['proof']}
        self.assertEqual(validate_notes(state, chat), state)
        for invalid in [{**state, 'references': ['invented']}, {**state, 'goal': '界' * 16384}, {**state, 'completed': [1]}, {**state, 'businessRule': True}]:
            with self.assertRaises(AppError):
                validate_notes(invalid, chat)
        with self.assertRaises(AppError) as caught:
            validate_notes({**state, 'references': ['component-id']}, chat)
        self.assertIn('component-id', str(caught.exception))
        self.assertIn('proof', str(caught.exception))
        self.assertEqual(validate_notes({**state, 'references': []}, chat)['references'], [])

    def test_request_diagnostics_exclude_image_bytes_and_count_preloads_separately(self):
        run = {'runId': 'r', 'tabId': 't'}
        ledger = ExecutionLedger(run, {})
        messages = [{'role': 'user', 'content': [{'type': 'text', 'text': 'describe'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'X' * 100000}}]}]
        row = ledger.model_record(messages)
        self.assertEqual(row['inputImageCount'], 1)
        self.assertLess(row['inputTextTokensEstimate'], 100)
        self.assertNotIn('base64', json.dumps(row))
        chat = {'messages': [], 'traces': []}
        skill = SimpleNamespace(record={'id': 'generic'}, workflow=None, text='generic instructions')
        TaskRuntime.__new__(TaskRuntime).record_skill(SimpleNamespace(skill=skill, run=run, chat=chat))
        self.assertEqual(run['metrics']['systemPreloads'], 1)
        self.assertEqual(run['metrics']['toolCalls'], 0)
        self.assertEqual(chat['traces'][0]['source'], 'system_preload')

    async def test_protocol_errors_only_and_repeat_failure_warning_does_not_block(self):
        registry = ToolRegistry()
        results = [ {'value': {'ok': False, 'error': {'code': 'ANY_DOMAIN'}}}, {'isError': True}, {'isError': True}, {'isError': True}, {'isError': False} ]
        async def handler(_):
            return results.pop(0)
        for name, protocol in [('script', None), ('remote', 'mcp')]:
            registry.register({'type': 'function', 'function': {'name': name}}, handler, protocol=protocol, classification="readonly")
        rounds, requests = 0, []
        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            requests.append(copy.deepcopy(messages));rounds += 1
            if rounds == 6:
                return {'role': 'assistant', 'content': 'done'}
            return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(rounds), 'function': {'name': 'script' if rounds == 1 else 'remote', 'arguments': '{}'}}]}
        async def noop(*_, **__):
            pass
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 't'}, chat, {}, '', registry, rt))
        self.assertEqual(len(chat['traces']), 5)
        self.assertFalse(chat['traces'][0]['reportedError'])
        self.assertEqual(chat['traces'][0]['invocationStatus'], 'succeeded')
        self.assertTrue(chat['traces'][3]['repeatWarning'])
        self.assertTrue(any('三次' in str(m.get('content')) for m in requests[4]))
        self.assertFalse(chat['traces'][4]['reportedError'])

    async def runtime(self, responses, limits=None, on_call=None, previous=None, requests=None):
        commits, calls = [], []
        async def host(method, args, **kw):
            if method == 'run.checkpoint':
                commits.append(copy.deepcopy(args));return {'sequence': args['sequence']}
            if method == 'credential.model':
                return ''
            if method == 'browser.run':
                calls.append(args)
                if on_call:
                    await on_call()
                return {'tabId': 't', 'result': {'value': {'ok': False}}}
            return True
        async def noop(*_, **__):
            pass
        async def complete(config, key, messages, tools, delta):
            if requests is not None:
                requests.append(copy.deepcopy(messages))
            return responses.pop(0)
        rt = TaskRuntime(ExecutionConfig({'skills': [], 'mcp': []}, host), SimpleNamespace(complete=complete), SimpleNamespace(tools=lambda: []), host, noop, noop,
                         [{'type': 'function', 'function': {'name': 'browser_snapshot'}}])
        await rt.start({'run': {'runId': 'r', 'kind': 'agent', 'chatId': 'c', 'status': 'pending', 'tabId': 't'},
                        'chat': {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}, 'model': {'id': 'm'},
                        'previousTaskState': previous, 'config': {'skills': [], 'mcp': [], 'executionLimits': limits or {'maxActiveMs': 0, 'maxModelRequests': 100}}})
        await rt.runs['r'].task
        return commits[-1], calls

    async def test_independent_generic_calls_use_one_round_in_order_without_notebook(self):
        requests = []
        batch = [{'id': str(i), 'function': {'name': 'browser_snapshot', 'arguments': json.dumps({'query': i})}} for i in range(2)]
        final, calls = await self.runtime([
            {'role': 'assistant', 'content': '', 'tool_calls': batch},
            {'role': 'assistant', 'content': 'done'},
        ], requests=requests)
        self.assertEqual(final['run']['status'], 'succeeded')
        self.assertEqual([call['args']['query'] for call in calls], [0, 1])
        self.assertEqual(final['run']['metrics']['toolCalls'], 2)
        records = final['run']['modelRequests']
        self.assertEqual(records[0]['outputToolNames'], ['browser_snapshot', 'browser_snapshot'])
        self.assertEqual(records[0]['outputToolCount'], 2)
        self.assertEqual(records[1]['outputToolNames'], [])
        self.assertNotIn('没有可接续的历史任务笔记', requests[0][0]['content'])
        self.assertEqual(final['run']['taskState'], {**empty_notes(), 'goal': 'go'})

    async def test_cancellation_stops_remaining_batch_and_preserves_tool_pairs(self):
        async def cancel():
            raise asyncio.CancelledError()
        batch = [{'id': str(i), 'function': {'name': 'browser_snapshot', 'arguments': '{}'}} for i in range(2)]
        final, calls = await self.runtime([{'role': 'assistant', 'content': '', 'tool_calls': batch}], on_call=cancel)
        self.assertEqual(final['run']['status'], 'cancelled')
        self.assertEqual(len(calls), 1)
        results = [m for m in final['chat']['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], ['0', '1'])
        self.assertEqual(len(final['chat']['traces']), 1)

    async def test_denied_batch_calls_are_not_retried_automatically(self):
        async def deny():
            raise AppError('授权被拒绝', 'AUTHORIZATION_DENIED')
        batch = [{'id': str(i), 'function': {'name': 'browser_snapshot', 'arguments': '{}'}} for i in range(2)]
        final, calls = await self.runtime([
            {'role': 'assistant', 'content': '', 'tool_calls': batch},
            {'role': 'assistant', 'content': 'stopped'},
        ], on_call=deny)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(t['invocationStatus'] == 'failed' for t in final['chat']['traces']))

    async def test_time_budget_mid_batch_preserves_pairs_and_progress_without_final_model(self):
        seconds = 0
        async def slow():
            nonlocal seconds
            seconds += 2
        notes = {**empty_notes(), 'goal': 'generic goal', 'pending': ['remaining']}
        def call(id, name, args):
            import json
            return {'id': id, 'function': {'name': name, 'arguments': json.dumps(args)}}
        responses = [{'role': 'assistant', 'content': '', 'tool_calls': [call('note', 'task_state_update', {'state': notes}), call('first', 'browser_snapshot', {}), call('skipped', 'browser_snapshot', {})]}]
        fake_time = SimpleNamespace(monotonic=lambda: seconds)
        with patch('dv_agent.execution.time', fake_time), patch('dv_agent.timing.time', fake_time):
            final, calls = await self.runtime(responses, {'maxActiveMs': 1000, 'maxModelRequests': 100}, slow)
        self.assertEqual(len(calls), 1)
        self.assertEqual(final['run']['stopReason'], 'budget_exhausted')
        self.assertEqual(final['run']['finalStopReason'], 'budget_exhausted')
        self.assertEqual(final['run']['status'], 'failed')
        self.assertEqual(final['run']['taskState'], notes)
        tools = {m['tool_call_id']: m for m in final['chat']['messages'] if m['role'] == 'tool'}
        self.assertEqual(set(tools), {'note', 'first', 'skipped'})
        self.assertIn('未执行', tools['skipped']['content'])
        self.assertIn('remaining', final['chat']['messages'][-1]['content'])

    async def test_request_budget_and_saved_notebook_read(self):
        requests = []
        responses = [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'read', 'function': {'name': 'task_state_read', 'arguments': '{}'}}]}]
        prior = {'runId': 'old', 'state': {**empty_notes(), 'goal': 'previous goal'}}
        final, _ = await self.runtime(responses, {'maxActiveMs': 0, 'maxModelRequests': 1}, previous=prior, requests=requests)
        self.assertNotIn('没有可接续的历史任务笔记', requests[0][0]['content'])
        self.assertEqual(final['run']['metrics']['modelRequests'], 1)
        self.assertEqual(final['run']['stopReason'], 'budget_exhausted')
        self.assertTrue(any('previous goal' in m.get('content', '') for m in final['chat']['messages'] if m['role'] == 'tool'))

    def test_budget_snapshot_active_time_watermark(self):
        seconds = 0
        run = {'runId': 'r', 'status': 'running'}
        settings = {'executionLimits': {'maxActiveMs': 1000, 'maxModelRequests': 10}}
        with patch('dv_agent.execution.time', SimpleNamespace(monotonic=lambda: seconds)):
            ledger = ExecutionLedger(run, settings)
            self.assertFalse(ledger.budget_snapshot()['hit80'])
            seconds = 0.8
            snap = ledger.budget_snapshot()
            self.assertTrue(snap['hit80'])
            self.assertGreaterEqual(snap['maxRatio'], 0.8)

    def test_has_active_skill_read_supports_strings_and_truncated_json(self):
        from dv_agent.compact import has_active_skill_read

        def make_chat(file_name, content):
            return {
                'messages': [
                    {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'function': {'name': 'skill_read', 'arguments': json.dumps({'id': 's1', 'file': file_name})}}]},
                    {'role': 'tool', 'tool_call_id': 'c1', 'content': content},
                ]
            }

        self.assertTrue(has_active_skill_read(make_chat('SKILL.md', json.dumps({'text': 'hello'})), 's1', 'SKILL.md'))
        self.assertTrue(has_active_skill_read(make_chat('ref.md', json.dumps('# Markdown')), 's1', 'ref.md'))
        self.assertTrue(has_active_skill_read(make_chat('schema.json', '"' + 'x' * 29999), 's1', 'schema.json'))
        self.assertFalse(has_active_skill_read(make_chat('err.md', json.dumps({'error': 'missing'})), 's1', 'err.md'))
        self.assertFalse(has_active_skill_read(make_chat('dup.md', json.dumps({'deduplicated': True})), 's1', 'dup.md'))

    async def test_transient_images_provenance_transitions_from_new_to_cached(self):
        registry = ToolRegistry()
        async def img_tool(_):
            return {'content': [{'type': 'image', 'data': 'AAAA', 'mimeType': 'image/png'}], 'meta': {'id': 'img-1'}}
        async def noop_tool(_):
            return {'ok': True}
        registry.register({'type': 'function', 'function': {'name': 'mcp_img'}}, img_tool, protocol='mcp', classification="readonly")
        registry.register({'type': 'function', 'function': {'name': 'other'}}, noop_tool, classification="readonly")
        rounds, requests = 0, []
        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            requests.append(copy.deepcopy(messages)); rounds += 1
            if rounds == 1:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': '1', 'function': {'name': 'mcp_img', 'arguments': '{}'}}]}
            if rounds == 2:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': '2', 'function': {'name': 'other', 'arguments': '{}'}}]}
            return {'role': 'assistant', 'content': 'done'}
        async def noop(*_, **__):
            pass
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 't'}, chat, {}, '', registry, rt))
        req2_texts = [p['text'] for p in requests[1][-1]['content'] if p.get('type') == 'text']
        req3_texts = [p['text'] for p in requests[2][-1]['content'] if p.get('type') == 'text']
        self.assertTrue(any('本轮工具新产出图像' in t for t in req2_texts))
        self.assertTrue(any('历史视觉上下文缓存' in t for t in req3_texts))

    async def test_tool_result_spill_threshold_is_12000_with_4000_preview(self):
        registry = ToolRegistry()
        async def mid_tool(_):
            return {'data': 'm' * 9000}
        async def big_tool(_):
            return {'data': 'b' * 15000}
        registry.register({'type': 'function', 'function': {'name': 'mid'}}, mid_tool, classification="readonly")
        registry.register({'type': 'function', 'function': {'name': 'big'}}, big_tool, classification="readonly")
        saved_calls, rounds = [], 0
        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            rounds += 1
            if rounds == 1:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': '1', 'function': {'name': 'mid', 'arguments': '{}'}}]}
            if rounds == 2:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': '2', 'function': {'name': 'big', 'arguments': '{}'}}]}
            return {'role': 'assistant', 'content': 'done'}
        async def host(method, params):
            if method == 'toolResult.save':
                saved_calls.append(params)
                return {'ref': 'ref-1', 'totalChars': len(params['content'])}
            return {}
        async def noop(*_, **__):
            pass
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop, host=host)
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 't'}, chat, {}, '', registry, rt))
        self.assertEqual(len(saved_calls), 1)
        self.assertEqual(saved_calls[0]['tool'], 'big')
        tool_msgs = [m for m in chat['messages'] if m.get('role') == 'tool']
        self.assertEqual(json.loads(tool_msgs[0]['content'])['data'], 'm' * 9000)
        spilled = json.loads(tool_msgs[1]['content'])
        self.assertEqual(spilled['topLevelType'], 'object')
        self.assertIn('data', spilled['structure'])
        self.assertNotIn('preview', spilled)

    def test_budget_watermark_uses_default_safety_max_requests(self):
        run = {'runId': 'r-wm'}
        ledger = ExecutionLedger(run, {'maxModelRequests': 0, 'maxActiveMs': 0})
        self.assertEqual(ledger.effective_max_requests(), 100)
        run['metrics']['modelRequests'] = 79
        self.assertFalse(ledger.budget_snapshot()['hit80'])
        run['metrics']['modelRequests'] = 80
        self.assertTrue(ledger.budget_snapshot()['hit80'])

    async def test_model_client_passes_reasoning_effort_when_configured(self):
        from dv_agent.model import ModelClient

        captured = []
        class FakeResponse:
            is_error = False
            headers = {'content-type': 'application/json'}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def aread(self):
                return json.dumps({'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}).encode('utf-8')

        client = ModelClient()
        client.client = SimpleNamespace(stream=lambda method, url, json, headers: captured.append(json) or FakeResponse())
        async def noop(*_, **__):
            pass
        await client.complete({'baseURL': 'https://example.com/v1', 'model': 'm1'}, 'k', [{'role': 'user', 'content': 'hi'}], [], noop)
        self.assertNotIn('reasoning_effort', captured[0])
        await client.complete({'baseURL': 'https://example.com/v1', 'model': 'm1', 'reasoningEffort': 'low'}, 'k', [{'role': 'user', 'content': 'hi'}], [], noop)
        self.assertEqual(captured[1]['reasoning_effort'], 'low')

    async def test_model_client_strips_reasoning_effort_on_unsupported_provider_400(self):
        from dv_agent.model import ModelClient

        captured = []
        class FakeResponse:
            def __init__(self, fail=False):
                self.is_error = fail
                self.status_code = 400 if fail else 200
                self.headers = {'content-type': 'application/json'}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def aread(self):
                if self.is_error:
                    return json.dumps({'error': {'message': 'Unknown parameter: reasoning_effort'}}).encode('utf-8')
                return json.dumps({'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}).encode('utf-8')

        client = ModelClient()
        def fake_stream(method, url, json, headers):
            captured.append(dict(json))
            return FakeResponse(fail='reasoning_effort' in json)
        client.client = SimpleNamespace(stream=fake_stream)
        async def noop(*_, **__):
            pass
        res = await client.complete({'baseURL': 'https://example.com/v1', 'model': 'm-legacy', 'reasoningEffort': 'medium'}, 'k', [{'role': 'user', 'content': 'hi'}], [], noop)
        self.assertEqual(res['content'], 'ok')
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]['reasoning_effort'], 'medium')
        self.assertNotIn('reasoning_effort', captured[1])
        await client.complete({'baseURL': 'https://example.com/v1', 'model': 'm-legacy', 'reasoningEffort': 'medium'}, 'k', [{'role': 'user', 'content': 'hi2'}], [], noop)
        self.assertEqual(len(captured), 3)
        self.assertNotIn('reasoning_effort', captured[2])

    async def test_ephemeral_warnings_and_task_state_follow_history_for_prefix_cache(self):
        registry = ToolRegistry()
        async def noop_tool(_):
            return {'ok': True}
        registry.register({'type': 'function', 'function': {'name': 'ping'}}, noop_tool, classification="readonly")
        requests, rounds = [], 0
        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            requests.append(copy.deepcopy(messages))
            rounds += 1
            if rounds <= 6:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(rounds), 'function': {'name': 'ping', 'arguments': '{}'}}]}
            return {'role': 'assistant', 'content': 'done'}
        async def noop(*_, **__):
            pass
        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        run = {'runId': 'r', 'tabId': 't', 'taskState': {'step': 'check'}}
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext(run, chat, {}, '', registry, rt))
        # Round 7 has streakWarning injected; history must still immediately follow system prompt
        last_req = requests[-1]
        self.assertEqual(last_req[0]['role'], 'system')
        self.assertEqual(last_req[1], {'role': 'user', 'content': 'go'})
        self.assertTrue(any('[模型记录的任务笔记' in str(m.get('content', '')) for m in last_req[2:]))
        self.assertTrue(any('[执行反馈]' in str(m.get('content', '')) for req in requests for m in req[2:]))

    async def test_parallel_tasks_runs_concurrently_isolates_mutating_tools_and_handles_partial_failure(self):
        from dv_agent.runtime import _run_parallel_tasks

        registry = ToolRegistry()
        active = 0
        max_seen = 0

        async def read_tool(args):
            nonlocal active, max_seen
            active += 1
            max_seen = max(max_seen, active)
            await asyncio.sleep(0.05)
            active -= 1
            return {'val': args.get('v')}

        async def mutating_tool(_):
            return {'mutated': True}

        registry.register({'type': 'function', 'function': {'name': 'mcp_read', 'parameters': {'type': 'object', 'properties': {'v': {'type': 'string'}}}}}, read_tool, classification="readonly")
        registry.register({'type': 'function', 'function': {'name': 'browser_eval', 'parameters': {'type': 'object', 'properties': {}}}}, mutating_tool)
        registry.register({'type': 'function', 'function': {'name': 'parallel_tasks', 'parameters': {'type': 'object', 'properties': {}}}}, mutating_tool)

        seen_tool_lists = []

        async def complete(config, key, messages, tools, delta):
            seen_tool_lists.append([t['function']['name'] for t in tools])
            prompt = messages[1]['content']
            if 'fail-me' in prompt:
                raise AppError('worker boom', 'WORKER_ERR')
            if not any(m.get('role') == 'tool' for m in messages):
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'function': {'name': 'mcp_read', 'arguments': json.dumps({'v': prompt})}}]}
            return {'role': 'assistant', 'content': f'plan:{prompt}'}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        parent_ctx = RunContext({'runId': 'r', 'tabId': 't'}, {'id': 'c', 'messages': [], 'traces': [], 'context': {'limit': 64000}}, {}, '', registry, rt)
        out = await _run_parallel_tasks(parent_ctx, {
            'maxConcurrency': 2,
            'tasks': [
                {'id': 'm1', 'prompt': 'mod-1'},
                {'id': 'm2', 'prompt': 'mod-2'},
                {'id': 'm3', 'prompt': 'fail-me'},
                {'id': 'm4', 'prompt': 'mod-4'},
            ],
        })
        self.assertEqual(max_seen, 2)
        for tool_names in seen_tool_lists:
            self.assertIn('mcp_read', tool_names)
            self.assertNotIn('browser_eval', tool_names)
            self.assertNotIn('parallel_tasks', tool_names)
        by_id = {r['id']: r for r in out['results']}
        for mid, expected_out in (('m1', 'plan:mod-1'), ('m2', 'plan:mod-2'), ('m4', 'plan:mod-4')):
            self.assertTrue(by_id[mid]['ok'])
            self.assertEqual(by_id[mid]['output'], expected_out)
            self.assertEqual(by_id[mid]['status'], 'completed')
            self.assertTrue(by_id[mid].get('workerId'))
        self.assertFalse(by_id['m3']['ok'])
        self.assertEqual(by_id['m3']['error'], 'worker boom')

    async def test_circuit_breaker_blocks_fourth_identical_failure_and_disables_tool_after_six_failures(self):
        registry = ToolRegistry()
        calls = []

        async def flaky_tool(args):
            calls.append(args)
            raise AppError("selector missing")

        registry.register({'type': 'function', 'function': {'name': 'click'}}, flaky_tool, classification="readonly")
        rounds = 0
        tool_lists = []

        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            tool_lists.append([t['function']['name'] for t in tools])
            rounds += 1
            if rounds <= 4:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'same_{rounds}', 'function': {'name': 'click', 'arguments': '{"x":1}'}}]}
            if rounds <= 7:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'diff_{rounds}', 'function': {'name': 'click', 'arguments': json.dumps({"x": rounds})}}]}
            return {'role': 'assistant', 'content': 'recovered'}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': [], 'v3Flags': {'taskConvergence': False}}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        run = {'runId': 'r', 'tabId': 't'}
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext(run, chat, {}, '', registry, rt))
        # First 3 identical calls run; 4th identical call is circuit-broken without invoking flaky_tool.
        # Then rounds 5..7 run 3 more unique-arg failures (total 6 real failures -> tool disabled on round 8).
        self.assertEqual(len(calls), 6)
        self.assertTrue(any(t.get('circuitBroken') for t in chat['traces']))
        self.assertNotIn('click', tool_lists[-1])

    async def test_soft_landing_gives_model_final_summary_before_budget_exhausted(self):
        registry = ToolRegistry()

        async def ok_tool(_):
            return {'ok': True}

        registry.register({'type': 'function', 'function': {'name': 'ping'}}, ok_tool, classification="readonly")
        seen_tools = []
        seen_choices = []

        async def complete(config, key, messages, tools, delta, **kwargs):
            seen_tools.append([t['function']['name'] for t in tools])
            seen_choices.append(kwargs.get('tool_choice'))
            if len(seen_tools) < 3:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'c{len(seen_tools)}', 'function': {'name': 'ping', 'arguments': '{}'}}]}
            return {'role': 'assistant', 'content': '阶段性总结完成'}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(config=SimpleNamespace(settings={'skills': [], 'executionLimits': {'maxModelRequests': 3, 'maxActiveMs': 60000}}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        run = {'runId': 'r', 'tabId': 't'}
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}
        await AgentExecutor().execute(RunContext(run, chat, {}, '', registry, rt))
        self.assertEqual(len(seen_tools), 3)
        self.assertEqual(seen_tools[-1], ['ping'])
        self.assertEqual(seen_choices[-1], 'none')
        self.assertEqual(chat['messages'][-1]['content'], '阶段性总结完成')

    async def test_pre_execution_block_and_caller_errors_do_not_disable_tool(self):
        from dv_agent.execution import ExecutionLedger

        ledger = ExecutionLedger({'runId': 'r', 'executionLimits': {'maxModelRequests': 0, 'maxActiveMs': 0}, 'metrics': {}}, {})
        # 1. Pre-execution locks (e.g. UNCERTAIN_ACTION_BLOCKED) never poison per-arg or tool health
        for _ in range(8):
            flags = ledger.record_call_outcome('browser_evaluate', {'function': '() => 1'}, True, error_code='UNCERTAIN_ACTION_BLOCKED')
            self.assertFalse(flags['repeat_warning'])
            self.assertFalse(flags['tool_disabled'])
        self.assertIsNone(ledger.check_call_circuit('browser_evaluate', {'function': '() => 1'}))

        # 2. Caller script/MCP tool errors block only identical (tool, args) after 4 failures, never disabling the tool
        for i in range(8):
            flags = ledger.record_call_outcome('browser_evaluate', {'function': f'() => err{i}'}, True, error_code='PLAYWRIGHT_MCP_TOOL_ERROR')
            self.assertFalse(flags['tool_disabled'])
        self.assertNotIn('browser_evaluate', ledger.disabled_tools)

        for _ in range(4):
            ledger.record_call_outcome('browser_evaluate', {'function': '() => same_err'}, True, error_code='PLAYWRIGHT_MCP_TOOL_ERROR')
        self.assertNotIn('browser_evaluate', ledger.disabled_tools)
        self.assertIn('相同工具与参数已连续失败 4 次', ledger.check_call_circuit('browser_evaluate', {'function': '() => same_err'}))
        self.assertIsNone(ledger.check_call_circuit('browser_evaluate', {'function': '() => valid_call'}))

    def test_progress_and_stagnation_detection(self):
        ledger = ExecutionLedger({'runId': 'r-prog', 'metrics': {}}, {})
        for i in range(10):
            call_fp, param_fp = ExecutionLedger.compute_call_fingerprint('browser_evaluate', {'step': i})
            res_fp = ExecutionLedger.compute_result_fingerprint({'val': i})
            self.assertIsNone(ledger.record_tool_batch([{'toolIdentity': 'browser_evaluate', 'callFp': call_fp, 'paramFp': param_fp, 'resultFp': res_fp, 'waiting': False, 'passive': False}])['signal'])
        self.assertIsNone(ledger.soft_land_info()[0])

        call_fp, param_fp = ExecutionLedger.compute_call_fingerprint('browser_evaluate', {'step': 0})
        res_fp = ExecutionLedger.compute_result_fingerprint({'val': 0})
        dup_item = {'toolIdentity': 'browser_evaluate', 'callFp': call_fp, 'paramFp': param_fp, 'resultFp': res_fp, 'waiting': False, 'passive': False}
        self.assertIsNone(ledger.record_tool_batch([dup_item])['signal'])
        self.assertIsNone(ledger.record_tool_batch([dup_item])['signal'])
        self.assertEqual(ledger.record_tool_batch([dup_item])['signal'], 'replan')
        self.assertIsNone(ledger.record_tool_batch([dup_item])['signal'])
        self.assertIsNone(ledger.record_tool_batch([dup_item])['signal'])
        self.assertEqual(ledger.record_tool_batch([dup_item])['signal'], 'loop_blocked')
        self.assertEqual(ledger.soft_land_info()[1], 'loop_blocked')

        ledger2 = ExecutionLedger({'runId': 'r-poll', 'metrics': {}}, {})
        for _ in range(8):
            self.assertIsNone(ledger2.record_tool_batch([{'toolIdentity': 'browser_wait', 'callFp': 'w', 'paramFp': 'w', 'resultFp': 'ok', 'waiting': True, 'passive': False}])['signal'])
        self.assertIsNone(ledger2.soft_land_info()[0])

    def test_ask_user_multi_deliverables_and_work_routing(self):
        from dv_agent.control_tools import handle_ask_user
        from dv_agent.research_intent import browser_environment

        self.assertEqual(browser_environment('帮我抓取未知站点数据并整理'), 'work')
        self.assertEqual(browser_environment('分析当前页面上的表格'), 'user')
        self.assertEqual(browser_environment('打开 https://example.com'), 'open')

        run = {'runId': 'r-ask', 'metrics': {}, 'askUserCount': 0}

        class _Sess:
            running = run

            async def wait_interaction(self, _kind, _payload):
                return {'answers': [{'id': 'fmt', 'selectedIds': ['combo']}]}

        res = asyncio.run(handle_ask_user(_Sess(), {
            'questions': [{
                'id': 'fmt',
                'question': '选择输出格式',
                'options': [
                    {
                        'id': 'combo',
                        'label': 'Excel + Word',
                        'documentTargets': [{'format': 'xlsx'}, {'format': 'docx'}],
                    },
                    {'id': 'md', 'label': 'Markdown'},
                ],
            }]
        }))
        self.assertTrue(res['answered'])
        self.assertEqual(len(run.get('deliverables') or []), 2)
        self.assertEqual({d.get('extension') for d in run['deliverables']}, {'.xlsx', '.docx'})
