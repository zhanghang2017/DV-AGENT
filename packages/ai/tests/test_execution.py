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
        self.assertFalse(ledger.repeat_notice('provider:A', {'a': 1, 'b': 2}, True))
        self.assertFalse(ledger.repeat_notice('provider:A', {'b': 2, 'a': 1}, True))
        self.assertTrue(ledger.repeat_notice('provider:A', {'a': 1, 'b': 2}, True))
        self.assertFalse(ledger.repeat_notice('provider:B', {'a': 1, 'b': 2}, True))
        self.assertFalse(ledger.repeat_notice('provider:A', {'a': 1, 'b': 2}, False))
        self.assertFalse(ledger.repeat_notice('provider:A', {'a': 1, 'b': 2}, True))
        for _ in range(3):
            self.assertFalse(ledger.repeat_notice('reader', {'ok': False}, False))
        self.assertFalse(ledger.repeat_notice('script', {'script': 'x()'}, True))
        self.assertFalse(ledger.repeat_notice('script', {'script': 'x( )'}, True))
        self.assertFalse(ledger.repeat_notice('script', {'script': 'x()'}, True))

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
            registry.register({'type': 'function', 'function': {'name': name}}, handler, protocol=protocol)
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
                         [{'type': 'function', 'function': {'name': 'arbitrary'}}])
        await rt.start({'run': {'runId': 'r', 'kind': 'agent', 'chatId': 'c', 'status': 'pending', 'tabId': 't'},
                        'chat': {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []}, 'model': {'id': 'm'},
                        'previousTaskState': previous, 'config': {'skills': [], 'mcp': [], 'executionLimits': limits or {'maxActiveMs': 0, 'maxModelRequests': 100}}})
        await rt.task
        return commits[-1], calls

    async def test_independent_generic_calls_use_one_round_in_order_without_notebook(self):
        requests = []
        batch = [{'id': str(i), 'function': {'name': 'arbitrary', 'arguments': json.dumps({'query': i})}} for i in range(2)]
        final, calls = await self.runtime([
            {'role': 'assistant', 'content': '', 'tool_calls': batch},
            {'role': 'assistant', 'content': 'done'},
        ], requests=requests)
        self.assertEqual(final['run']['status'], 'succeeded')
        self.assertEqual([call['args']['query'] for call in calls], [0, 1])
        self.assertEqual(final['run']['metrics']['toolCalls'], 2)
        records = final['run']['modelRequests']
        self.assertEqual(records[0]['outputToolNames'], ['arbitrary', 'arbitrary'])
        self.assertEqual(records[0]['outputToolCount'], 2)
        self.assertEqual(records[1]['outputToolCount'], 0)
        self.assertIn('没有可接续的历史任务笔记', requests[0][0]['content'])
        self.assertEqual(final['run']['taskState'], empty_notes())

    async def test_cancellation_stops_remaining_batch_and_preserves_tool_pairs(self):
        async def cancel():
            raise asyncio.CancelledError()
        batch = [{'id': str(i), 'function': {'name': 'arbitrary', 'arguments': '{}'}} for i in range(2)]
        final, calls = await self.runtime([{'role': 'assistant', 'content': '', 'tool_calls': batch}], on_call=cancel)
        self.assertEqual(final['run']['status'], 'cancelled')
        self.assertEqual(len(calls), 1)
        results = [m for m in final['chat']['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], ['0', '1'])
        self.assertEqual(len(final['chat']['traces']), 1)

    async def test_denied_batch_calls_are_not_retried_automatically(self):
        async def deny():
            raise AppError('授权被拒绝', 'AUTHORIZATION_DENIED')
        batch = [{'id': str(i), 'function': {'name': 'arbitrary', 'arguments': '{}'}} for i in range(2)]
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
        responses = [{'role': 'assistant', 'content': '', 'tool_calls': [call('note', 'task_state_update', {'state': notes}), call('first', 'arbitrary', {}), call('skipped', 'arbitrary', {})]}]
        fake_time = SimpleNamespace(monotonic=lambda: seconds)
        with patch('dv_agent.execution.time', fake_time), patch('dv_agent.timing.time', fake_time):
            final, calls = await self.runtime(responses, {'maxActiveMs': 1000, 'maxModelRequests': 100}, slow)
        self.assertEqual(len(calls), 1)
        self.assertEqual(final['run']['stopReason'], 'budget_exhausted')
        self.assertEqual(final['run']['status'], 'cancelled')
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
