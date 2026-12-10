"""HTTP and browser-style JSON WebSocket coverage for the daemon."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.request import urlopen

import pytest
from websocket import ABNF, WebSocketTimeoutException, create_connection

from nicos.clients import websocket as client_websocket
from nicos.protocols.daemon import ProtocolError, websocket as wire
from nicos.protocols.daemon.websocket import PROTO_VERSION, WS_PATH
from nicos.services.daemon import webserver

from test.utils import daemon_addr


def _request(ws, ident, name, args):
    ws.send(json.dumps({
        'type': 'command', 'id': ident, 'name': name,
        'args': {'kind': 'native', 'data': args},
    }))
    while True:
        message = json.loads(ws.recv())
        if message['type'] == 'reply' and message['id'] == ident:
            return message


def test_http_and_json_websocket(daemon):
    with urlopen('http://%s/healthz' % daemon_addr, timeout=5) as response:
        assert response.read() == b'ok'

    ws = create_connection('ws://%s%s' % (daemon_addr, WS_PATH), timeout=5,
                           subprotocols=['nicos.json.v1'])
    try:
        banner = json.loads(ws.recv())
        assert banner['type'] == 'banner'
        assert banner['payload']['data']['protocol_version'] == PROTO_VERSION

        reply = _request(ws, 1, 'authenticate', [dict(login='guest', passwd='',
                                                      display='')])
        assert reply['ok']
        assert reply['payload']['data']['user_level'] is not None

        reply = _request(ws, 2, 'getversion', [])
        assert reply['ok']
        assert isinstance(reply['payload']['data'], str)

        reply = _request(ws, 3, 'eval', ["b'abc'", False])
        assert reply['ok']
        assert reply['payload'] == {'kind': 'bytes', 'data': 'YWJj'}

        reply = _request(ws, 4, 'eval', ['int', False])
        assert not reply['ok']
        assert 'unsupported payload type type' in reply['payload']['data']
    finally:
        ws.close()


def test_server_closes_client_with_full_outgoing_queue(monkeypatch):
    scheduled = []
    loop = SimpleNamespace(is_running=lambda: False,
                           call_soon_threadsafe=lambda *args: scheduled.append(args))
    daemon = SimpleNamespace(_controller=None, log=Mock())
    server = SimpleNamespace(daemon=daemon, loop=loop)
    handler = webserver.Handler(server, Mock(), [], 'msgpack')
    message = wire.EventError('status', 'unavailable')
    size = len(wire.encode(message, 'msgpack'))
    monkeypatch.setattr(webserver, 'OUTGOING_BYTES_LIMIT', size)

    handler.enqueue(message)
    assert handler.out_bytes == size
    assert len(scheduled) == 1
    handler.enqueue(message)
    assert handler.closed
    assert handler.out_bytes == size
    assert len(scheduled) == 1


def test_network_delivery_error_does_not_escape_event_emit():
    daemon = SimpleNamespace(log=Mock())
    server = webserver.Server(daemon, ('localhost', 0))
    broken = Mock(encoding='msgpack')
    broken.enqueue_encoded.side_effect = OSError('socket disappeared')
    healthy = Mock(encoding='msgpack')
    server.handlers.update((broken, healthy))

    server.emit('status', {'state': 'idle'}, [])

    broken.close.assert_called_once()
    healthy.enqueue_encoded.assert_called_once()


def test_event_is_encoded_once_per_encoding(monkeypatch):
    daemon = SimpleNamespace(log=Mock())
    server = webserver.Server(daemon, ('localhost', 0))
    targets = [Mock(encoding=enc) for enc in ('msgpack', 'msgpack', 'json')]
    masked = Mock(encoding='msgpack')
    masked.wants_event.return_value = False
    server.handlers.update(targets + [masked])
    encode = Mock(wraps=webserver.encode_event)
    monkeypatch.setattr(webserver, 'encode_event', encode)
    blob = memoryview(b'abcd')

    server.emit('livedata', {'n': 1}, [blob])

    assert sorted(c.args[3] for c in encode.call_args_list) == ['json', 'msgpack']
    masked.enqueue_encoded.assert_not_called()
    for target in targets:
        encoded = target.enqueue_encoded.call_args.args[0]
        event = wire.decode(encoded, target.encoding)
        assert event.name == 'livedata'
        assert wire.unpack_payload(event.payload, target.encoding) == {'n': 1}
    assert wire.decode(targets[0].enqueue_encoded.call_args.args[0],
                       'msgpack').blobs == [b'abcd']

    encode.reset_mock()
    for target in targets:
        target.wants_event.return_value = False
    server.emit('livedata', {'n': 1}, [blob])
    encode.assert_not_called()


def test_unencodable_event_becomes_event_error():
    message = wire.decode(webserver.encode_event('x', object(), [], 'json'),
                          'json')
    assert isinstance(message, wire.EventError)


def _authenticate(ws, login, passwd):
    json.loads(ws.recv())  # banner
    return _request(ws, 1, 'authenticate', [dict(login=login, passwd=passwd,
                                                 display='')])


def _connect():
    return create_connection('ws://%s%s' % (daemon_addr, WS_PATH), timeout=5,
                             subprotocols=['nicos.json.v1'])


def test_login_failure_reply_is_delivered(daemon):
    ws = _connect()
    try:
        reply = _authenticate(ws, 'user', 'wrong')
        assert not reply['ok']
        assert 'password' in reply['payload']['data']
    finally:
        ws.close()


def test_invalid_payload_gets_error_reply(daemon):
    ws = _connect()
    try:
        assert _authenticate(ws, 'guest', '')['ok']
        ws.send(json.dumps({
            'type': 'command', 'id': 2, 'name': 'getversion',
            'args': {'kind': 'pickle', 'data': 'garbage'},
        }))
        reply = json.loads(ws.recv())
        assert reply['id'] == 2 and not reply['ok']
        assert 'invalid command arguments' in reply['payload']['data']
        # the connection stays usable
        assert _request(ws, 3, 'getversion', [])['ok']
    finally:
        ws.close()


def _write(messages, flush_now):
    sent = []

    async def send(data):
        sent.append(data)

    async def close():
        sent.append('closed')

    async def run():
        ws = SimpleNamespace(send_bytes=send, close=close)
        server = SimpleNamespace(loop=asyncio.get_running_loop(),
                                 daemon=SimpleNamespace(_controller=None,
                                                        log=Mock()))
        handler = webserver.Handler(server, ws, '', 'msgpack')
        for data, is_reply in messages:
            handler.out_bytes += len(data)
            handler._enqueue_on_loop(data, is_reply)
        if flush_now:
            handler._close_on_loop(flush=True)
        writer = asyncio.create_task(handler.write_loop())
        await asyncio.sleep(0.01)
        handler._close_on_loop(flush=True)
        await writer
        assert handler.out_bytes == 0

    asyncio.run(run())
    return sent


def test_replies_are_sent_before_events():
    messages = [(b'event1', False), (b'event2', False), (b'reply', True)]
    assert _write(messages, False) == [b'reply', b'event1', b'event2', 'closed']
    # a flushing close still sends pending replies, but drops events
    assert _write(messages, True) == [b'reply', 'closed']


def test_client_event_queue_is_bounded_and_cleared_on_failure(monkeypatch):
    transport = client_websocket.ClientTransport()
    transport.closed = False
    transport.sock = Mock()
    transport.sock.recv_data.return_value = (
        ABNF.OPCODE_BINARY, wire.encode(wire.EventError('status', 'new'),
                                        'msgpack'))
    monkeypatch.setattr(client_websocket, 'EVENT_BYTES_LIMIT', 10)
    event = wire.EventError('status', 'unavailable')

    transport.queue_event(event, 10)
    with pytest.raises(ProtocolError, match='event queue full'):
        transport.queue_event(event, 1)
    transport.read_loop()

    transport.sock.close.assert_called_once()
    assert transport.event_bytes == 0
    with pytest.raises(ProtocolError, match='event queue full'):
        transport.recv_event()


def test_client_detects_unresponsive_connection(monkeypatch):
    transport = client_websocket.ClientTransport()
    transport.closed = False
    transport.sock = Mock()
    transport.sock.recv_data.side_effect = WebSocketTimeoutException()
    ticks = iter((0, 31, 62))
    monkeypatch.setattr(client_websocket, 'monotonic', lambda: next(ticks))

    transport.read_loop()

    transport.sock.ping.assert_called_once()
    with pytest.raises(ProtocolError, match='did not answer WebSocket ping'):
        transport.recv_event()
