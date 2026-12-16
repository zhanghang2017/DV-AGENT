import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dv_agent.context import ExecutionConfig
from dv_agent.runtime import TaskRuntime
from dv_agent.timing import ResponseClock
from dv_agent.errors import AppError
from dv_agent.compact import compact_history, _format_for_summary


class ResponseTimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_immediate_stop_saves_terminal_timing_before_executor_starts(self):
        commits = []

        async def host(method, args, **kwargs):
            if method == 'run.checkpoint':
                commits.append(copy.deepcopy(args))
                return {'sequence': args['sequence']}
            return ''

        async def noop(*args, **kwargs):
            pass

        runtime = TaskRuntime(ExecutionConfig({'skills': [], 'mcp': []}, host), None,
                              SimpleNamespace(tools=lambda: []), host, noop, noop, [])
        runtime.executors['agent'] = SimpleNamespace(execute=lambda _: asyncio.sleep(100))
        await runtime.start({'run': {'runId': 'r', 'kind': 'agent', 'chatId': 'c', 'status': 'pending'},
                             'chat': {'id': 'c', 'messages': [{'role': 'user', 'content': 'go'}], 'traces': []},
                             'model': {'id': 'm'}, 'config': {'skills': [], 'mcp': []}})
        await runtime.stop()
        self.assertEqual(commits[-1]['run']['status'], 'cancelled')
        self.assertEqual(commits[-1]['chat']['messages'][-1]['responseTiming']['status'], 'cancelled')
        self.assertEqual(runtime.runs, {})

    async def test_monotonic_clock_pauses_idempotently_and_freezes(self):
        seconds = 0
        with patch('dv_agent.timing.time', SimpleNamespace(monotonic=lambda: seconds)), patch('dv_agent.timing.now', return_value=100):
            clock = ResponseClock(500)
            seconds = 2
            self.assertEqual(clock.snapshot('waiting_permission')['elapsedMs'], 2500)
            seconds = 12
            self.assertEqual(clock.snapshot('waiting_permission')['elapsedMs'], 2500)
            seconds = 17
            self.assertEqual(clock.snapshot('running')['elapsedMs'], 2500)
            seconds = 18
            self.assertEqual(clock.snapshot('succeeded')['elapsedMs'], 3500)
            seconds = 100
            self.assertEqual(clock.snapshot('succeeded')['elapsedMs'], 3500)

    async def test_runtime_final_metadata_counts_tools_but_excludes_authorization(self):
        for status in ('succeeded', 'failed', 'cancelled'):
            with self.subTest(status=status):
                seconds = 0
                commits = []

                async def host(method, args, **kwargs):
                    if method == 'credential.model':
                        return ''
                    if method == 'run.checkpoint':
                        commits.append(copy.deepcopy(args))
                        return {'sequence': args['sequence']}
                    return True

                async def noop(*args, **kwargs):
                    pass

                runtime = TaskRuntime(ExecutionConfig({'skills': [], 'mcp': []}, host), None,
                                      SimpleNamespace(tools=lambda: []), host, noop, noop, [])

                class Executor:
                    async def execute(self, context):
                        nonlocal seconds
                        context.chat['messages'].append({'role': 'assistant', 'content': 'intermediate'})
                        seconds += 2  # Model and tool work.
                        await context.runtime.checkpoint()
                        await runtime.permission(True)
                        seconds += 9
                        await runtime.permission(True)  # Duplicate browser/MCP notification.
                        seconds += 3
                        await runtime.permission(False)
                        seconds += 1.25
                        context.chat['messages'].append({'role': 'assistant', 'content': 'answer'})
                        if status == 'failed':
                            raise AppError('fixture failure')
                        if status == 'cancelled':
                            raise asyncio.CancelledError()

                runtime.register_executor('fixture', Executor())
                previous = {'role': 'assistant', 'content': 'old', 'responseTiming': {
                    'runId': 'previous', 'elapsedMs': 1000, 'status': 'succeeded'}}
                with patch('dv_agent.timing.time', SimpleNamespace(monotonic=lambda: seconds)):
                    await runtime.start({'run': {'runId': 'r', 'kind': 'fixture', 'chatId': 'c',
                                                 'modelId': 'm', 'status': 'pending'},
                                         'chat': {'id': 'c', 'messages': [previous, {'role': 'user', 'content': 'go'}], 'traces': []},
                                         'model': {'id': 'm'}, 'config': {'skills': [], 'mcp': []}})
                    await runtime.runs['r'].task
                final = commits[-1]
                self.assertEqual(final['run']['status'], status)
                self.assertEqual(final['run']['timing']['elapsedMs'], 3250)
                self.assertEqual(final['chat']['messages'][0], previous)
                footers = [m['responseTiming'] for m in final['chat']['messages'][2:] if 'responseTiming' in m]
                self.assertEqual(footers, [{'runId': 'r', 'elapsedMs': 3250, 'status': status}])
                self.assertEqual(runtime.runs, {})

    async def test_model_and_summary_never_receive_timing_metadata(self):
        original = {'role': 'assistant', 'content': 'hello', 'responseTiming': {
            'runId': 'timing-secret', 'elapsedMs': 2345, 'status': 'succeeded'}}
        chat = {'messages': [original]}
        messages, _ = await compact_history(chat, {'role': 'system', 'content': 'system'}, None, {}, '')
        self.assertEqual(messages, [{'role': 'assistant', 'content': 'hello'}])
        self.assertNotIn('timing-secret', _format_for_summary('', chat['messages']))
        self.assertEqual(chat['messages'], [original])
