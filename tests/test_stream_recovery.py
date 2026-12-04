"""Streaming regressions with controlled upstreams; no external requests."""
import asyncio
import json
from unittest.mock import patch
import httpx
import proxy

BODY = {'model': 'DeepSeek-V4.1-Flash', 'stream': True,
        'messages': [{'role': 'user', 'content': 'hi'}]}
TOOLS = [{'type': 'function', 'function': {'name': 'read', 'parameters': {'type': 'object'}}}]

async def checks():
    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            for block in [b': ping\r', b'\nevent: message\r\ndata: {\r\n', b'data: "x":1}\r\n\r', b'\ndata: [DONE]\n\n']:
                yield block
    response = httpx.Response(200, stream=Wire())
    frames = [data async for data in proxy.sse_data(response)]
    assert json.loads(frames[0]) == {'x': 1} and frames[1:] == ['[DONE]']
    count = 0
    closed = []
    async def slow(payload):
        nonlocal count
        count += 1
        try:
            yield {'choices': []}
            if count == 1:
                await asyncio.Event().wait()
            yield {'choices': [{'delta': {'content': 'ok'}}]}
            yield {'__done__': True}
        finally:
            closed.append(count)
    transport = httpx.ASGITransport(app=proxy.app, client=('127.0.0.1', 1))
    async with httpx.AsyncClient(transport=transport, base_url='http://local') as c:
        with patch.object(proxy, 'token_state', return_value={'present': True}), patch.object(proxy, 'FIRST_BYTE_WAIT', .03), patch.object(proxy, '_upstream_stream', slow):
            r = await c.post('/v1/chat/completions', json=BODY)
            assert r.status_code == 200 and '"ok"' in r.text and count == 2 and closed == [1, 2]
            count = 0
            with patch.object(proxy, 'HEARTBEAT_INTERVAL', .01), patch.object(proxy, 'TOOL_REQUEST_TIMEOUT', .08):
                r = await c.post('/v1/chat/completions', json=dict(BODY, tools=TOOLS))
                assert r.text.startswith(': keepalive') and '"error"' in r.text and r.text.endswith('[DONE]\n\n')
                assert proxy.STATS['upstreamActive'] == 0
    print('PASS: CRLF/multiline SSE, first-frame timeout and retry, slow tool heartbeat/deadline/slot cleanup')

asyncio.run(checks())
