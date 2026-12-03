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
                        self.assertIn('browser_screenshot', messages[0]['content'])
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


if __name__ == '__main__':
    unittest.main()
