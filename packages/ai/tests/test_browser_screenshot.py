import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry


class BrowserScreenshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_screenshot_enters_vision_request_without_persisting_base64(self):
        for fail_model in (False, True):
            with self.subTest(fail_model=fail_model):
                requests = []

                async def complete(model, key, messages, tools, delta):
                    requests.append(messages)
                    if len(requests) == 1:
                        self.assertIn('browser_screenshot', [t['function']['name'] for t in tools])
                        return {'role': 'assistant', 'content': '', 'tool_calls': [{
                            'id': 'capture', 'type': 'function', 'function': {
                                'name': 'browser_screenshot', 'arguments': '{}'}}]}
                    parts = messages[-1]['content']
                    self.assertIn('image_url', [part['type'] for part in parts])
                    self.assertEqual(parts[-1]['image_url']['url'], 'data:image/png;base64,SCREENSHOT_BYTES')
                    self.assertIn('https://page.test', json.dumps(messages))
                    if fail_model:
                        raise RuntimeError('vision unsupported')
                    return {'role': 'assistant', 'content': 'verified'}

                registry = ToolRegistry()
                registry.register({'type': 'function', 'function': {
                    'name': 'browser_screenshot', 'parameters': {'type': 'object', 'properties': {}}}},
                    AsyncMock(return_value={
                        'path': '/data/screenshots/test.png', 'url': 'https://page.test',
                        'width': 100, 'height': 200, 'fullPage': False,
                        'content': [{'type': 'image', 'mimeType': 'image/png', 'data': 'SCREENSHOT_BYTES'}]}))
                runtime = SimpleNamespace(
                    config=SimpleNamespace(settings={'skills': []}),
                    model=SimpleNamespace(complete=complete), checkpoint=AsyncMock(), event=AsyncMock())
                chat = {'id': 'chat', 'messages': [{'role': 'user', 'content': 'inspect page'}], 'traces': []}
                context = RunContext({'runId': 'run', 'tabId': 'bound'}, chat,
                                     {'contextWindow': 131072}, '', registry, runtime)
                if fail_model:
                    with self.assertRaisesRegex(RuntimeError, 'vision unsupported'):
                        await AgentExecutor().execute(context)
                else:
                    await AgentExecutor().execute(context)
                persisted = json.dumps(chat)
                self.assertNotIn('SCREENSHOT_BYTES', persisted)
                self.assertNotIn('base64', persisted)
                self.assertIn('/data/screenshots/test.png', persisted)

    async def test_consecutive_screenshots_only_keep_latest_image(self):
        requests = []
        shots = ['FIRST_SHOT', 'SECOND_SHOT']

        async def complete(model, key, messages, tools, delta):
            requests.append(messages)
            if len(requests) <= 2:
                return {'role': 'assistant', 'content': '', 'tool_calls': [{
                    'id': f'cap_{len(requests)}', 'type': 'function', 'function': {
                        'name': 'browser_screenshot', 'arguments': '{}'}}]}
            return {'role': 'assistant', 'content': 'done'}

        registry = ToolRegistry()
        registry.register({'type': 'function', 'function': {
            'name': 'browser_screenshot', 'parameters': {'type': 'object', 'properties': {}}}},
            AsyncMock(side_effect=[
                {'path': '/1.png', 'content': [{'type': 'image', 'mimeType': 'image/png', 'data': shots[0]}]},
                {'path': '/2.png', 'content': [{'type': 'image', 'mimeType': 'image/png', 'data': shots[1]}]},
            ]))
        runtime = SimpleNamespace(
            config=SimpleNamespace(settings={'skills': []}),
            model=SimpleNamespace(complete=complete), checkpoint=AsyncMock(), event=AsyncMock())
        chat = {'id': 'chat', 'messages': [{'role': 'user', 'content': 'check'}], 'traces': []}
        context = RunContext({'runId': 'run', 'tabId': 'bound'}, chat, {'contextWindow': 131072}, '', registry, runtime)
        await AgentExecutor().execute(context)
        final_images = [p['image_url']['url'] for p in requests[-1][-1]['content'] if p.get('type') == 'image_url']
        self.assertEqual(final_images, ['data:image/png;base64,SECOND_SHOT'])


if __name__ == '__main__':
    unittest.main()
