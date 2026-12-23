import copy
import json
import unittest
import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry
from dv_agent.compact import compact_history, estimate_message_tokens, image_catalog
from dv_agent.model import ModelClient
from dv_agent.errors import AppError


class ChatImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsupported_image_input_is_actionable_without_exposing_provider_body(self):
        model = ModelClient.__new__(ModelClient)
        model.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(400, json={'error': {'code': 'UnsupportedImage', 'message': 'private fixture-key raw response'}})))
        try:
            with self.assertRaises(AppError) as caught:
                await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, 'fixture-key', [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAA'}}]}], [], AsyncMock())
            self.assertIn('图片仍保留', str(caught.exception))
            self.assertNotIn('fixture-key', str(caught.exception))
            self.assertNotIn('raw response', str(caught.exception))
            with self.assertRaises(AppError) as text_error:
                await model.complete({'model': 'fixture', 'baseURL': 'https://example.test'}, '', [{'role': 'user', 'content': 'text'}], [], AsyncMock())
            self.assertNotIn('图片', str(text_error.exception))
        finally:
            await model.close()

    async def test_direct_five_images_and_reread_are_deduplicated_without_binary_checkpoints(self):
        images = [{'id': str(i), 'name': f'{i}.png', 'width': 1, 'height': 1} for i in range(5)]
        def result(meta):
            return {'meta': meta, 'content': [{'type': 'image', 'mimeType': 'image/png', 'data': 'IMAGE_BYTES_' + meta['id']}]}
        resolve_calls = []
        async def host_dispatch(method, payload=None, **_kwargs):
            if method == 'image.resolve':
                resolve_calls.append(payload)
                return [result(meta) for meta in images]
            return None
        host = AsyncMock(side_effect=host_dispatch)
        registry = ToolRegistry()
        registry.register({'type': 'function', 'function': {'name': 'readImage'}}, AsyncMock(return_value=result(images[0])))
        requests = []
        async def complete(config, key, messages, tools, delta):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'reread', 'function': {'name': 'readImage', 'arguments': '{"source":{"type":"attachment","id":"0"}}'}}]}
            return {'role': 'assistant', 'content': 'done'}
        chat = {'id': 'c', 'messages': [{'role': 'user', 'content': '', 'attachments': images}], 'traces': []}
        rt = SimpleNamespace(host=host, config=SimpleNamespace(settings={'skills': []}), model=SimpleNamespace(complete=complete), checkpoint=AsyncMock(), event=AsyncMock())
        await AgentExecutor().execute(RunContext({'runId': 'r', 'tabId': 'blank'}, chat, {}, '', registry, rt))
        self.assertEqual(resolve_calls, [{'runId': 'r', 'attachmentIds': [str(i) for i in range(5)]}])
        for request in requests:
            urls = [part['image_url']['url'] for message in request if isinstance(message.get('content'), list) for part in message['content'] if part['type'] == 'image_url']
            self.assertEqual(len(urls), 5)
            self.assertEqual(len(set(urls)), 5)
            self.assertTrue(all('attachments' not in message for message in request))
        self.assertNotIn('IMAGE_BYTES', json.dumps(chat))
        self.assertNotIn('base64', json.dumps(chat))
        self.assertIn('"id": "0"', json.dumps(chat))

    async def test_historical_images_are_references_and_survive_manual_compaction(self):
        attachment = {'id': 'old-image', 'name': 'old.png'}
        chat = {'messages': [{'role': 'user', 'content': 'old', 'attachments': [attachment]}, {'role': 'assistant', 'content': 'observed'}, {'role': 'user', 'content': 'continue'}]}
        client = SimpleNamespace(complete=AsyncMock(return_value={'content': 'summary without image ID'}))
        before = copy.deepcopy(chat['messages'])
        history, _ = await compact_history(chat, {'role': 'system', 'content': 'system'}, client, {}, '', manual=True)
        self.assertIn('old-image', json.dumps(history))
        self.assertEqual(chat['messages'], before)
        self.assertNotIn('image_url', json.dumps(history))
        client.complete.reset_mock()
        history2, _ = await compact_history(chat, {'role': 'system', 'content': 'system'}, client, {}, '')
        self.assertIn('old-image', json.dumps(history2))
        client.complete.assert_not_awaited()

    def test_image_context_estimates_count_images_without_counting_base64_as_text(self):
        image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 100000}}
        self.assertEqual(estimate_message_tokens({'content': [image]}), 1608)
        self.assertGreater(estimate_message_tokens({'content': [image, {'type': 'text', 'text': 'caption'}]}), 1608)

    async def test_local_readImage_references_are_preserved_without_interpreting_unrelated_tool_data(self):
        messages = [
            {'role': 'assistant', 'tool_calls': [{'id': 'a', 'function': {'name': 'readImage'}}, {'id': 'b', 'function': {'name': 'other'}}]},
            {'role': 'tool', 'tool_call_id': 'a', 'content': json.dumps({'meta': {'id': 'local-image', 'name': 'local.png'}, '_attachedImages': 1})},
            {'role': 'tool', 'tool_call_id': 'b', 'content': json.dumps({'meta': {'id': 'unrelated'}})},
        ]
        for name in ('readImage', 'readimage'):
            with self.subTest(name=name):
                messages[0]['tool_calls'][0]['function']['name'] = name
                self.assertEqual(image_catalog(messages), [{'id': 'local-image', 'name': 'local.png'}])
                chat = {'messages': [{'role': 'user', 'content': 'read local image'}, *copy.deepcopy(messages), {'role': 'user', 'content': 'continue'}]}
                before = copy.deepcopy(chat['messages'])
                client = SimpleNamespace(complete=AsyncMock(return_value={'content': 'summary without image ID'}))
                history, _ = await compact_history(chat, {'role': 'system', 'content': 'system'}, client, {}, '', manual=True)
                self.assertIn('local-image', json.dumps(history))
                self.assertEqual(chat['messages'], before)

    async def test_readImage_imageRef_falls_back_to_host_attachment(self):
        from dv_agent.browser_tools import register_browser_tools

        calls = []

        async def host(method, payload=None, **_kwargs):
            calls.append((method, payload))
            if method == 'browser.run' and payload['args']['source']['type'] == 'attachment':
                return {
                    'tabId': 't1',
                    'result': {'meta': {'id': 'att-123', 'name': 'shot.png'}, 'content': []},
                }
            raise AppError('not found', 'ATTACHMENT_NOT_FOUND')

        registry = ToolRegistry()
        session = SimpleNamespace(media=None, context=None)
        run = {'runId': 'r1', 'tabId': 't1'}
        register_browser_tools(
            registry,
            session,
            run,
            host,
            [{'type': 'function', 'function': {'name': 'readImage', 'parameters': {'type': 'object'}}}],
        )
        handler = registry.entries['readImage'][1]
        res = await handler({'source': {'type': 'imageRef', 'id': 'att-123'}})
        self.assertEqual(res['meta']['id'], 'att-123')
        self.assertTrue(any(m == 'browser.run' and p['args']['source'] == {'type': 'attachment', 'id': 'att-123'} for m, p in calls))

