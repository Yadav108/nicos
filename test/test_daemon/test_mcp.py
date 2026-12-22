"""Tests for the daemon's MCP endpoint."""

import asyncio
import json
import logging
from os import path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from nicos import config
from nicos.services.daemon import mcp

from test.utils import daemon_addr


def _echo(context, text=''):
    return 'echo: ' + text


def _fail(context):
    raise RuntimeError('boom')


def _refuse(context):
    raise mcp.ToolError('no cache connection')


ECHO_SCHEMA = {'type': 'object', 'properties': {'text': {'type': 'string'}},
               'additionalProperties': False}
LOGGER = 'test_mcp'


@pytest.fixture
def endpoint():
    daemon = SimpleNamespace(log=logging.getLogger(LOGGER))
    return mcp.McpEndpoint(daemon=daemon, tools=[
        mcp.Tool('echo', 'Echo the text.', ECHO_SCHEMA, _echo),
        mcp.Tool('fail', 'Always fails.', {'type': 'object'}, _fail),
    ])


def _call(endpoint, method, params=None, ident=1):
    message = {'jsonrpc': '2.0', 'id': ident, 'method': method}
    if params is not None:
        message['params'] = params
    return asyncio.run(endpoint.dispatch(message))


def test_initialize(endpoint):
    reply = _call(endpoint, 'initialize', {'protocolVersion': '2025-03-26'})
    result = reply['result']
    assert result['protocolVersion'] == '2025-03-26'
    assert result['serverInfo']['name'] == 'nicos-daemon'
    assert 'get_overview' in result['instructions']
    reply = _call(endpoint, 'initialize', {'protocolVersion': '1999-01-01'})
    assert reply['result']['protocolVersion'] == mcp.PROTOCOL_VERSIONS[0]


def test_notification_gets_no_reply(endpoint):
    message = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
    assert asyncio.run(endpoint.dispatch(message)) is None


def test_ping_and_list(endpoint):
    assert _call(endpoint, 'ping')['result'] == {}
    tools = _call(endpoint, 'tools/list')['result']['tools']
    assert [tool['name'] for tool in tools] == ['echo', 'fail']
    assert tools[0]['inputSchema']['properties']['text']['type'] == 'string'


def test_call_tool(endpoint):
    reply = _call(endpoint, 'tools/call',
                  {'name': 'echo', 'arguments': {'text': 'hi'}})
    assert reply['result'] == {'content': [{'type': 'text', 'text': 'echo: hi'}],
                               'isError': False}


def test_failing_tool_is_reported_not_raised(endpoint):
    reply = _call(endpoint, 'tools/call', {'name': 'fail'})
    assert reply['result']['isError'] is True
    assert 'RuntimeError: boom' in reply['result']['content'][0]['text']


def test_unknown_argument_is_named(endpoint):
    reply = _call(endpoint, 'tools/call',
                  {'name': 'echo', 'arguments': {'filter': 'x', 'text': 'hi'}})
    assert reply['result']['isError'] is True
    assert reply['result']['content'][0]['text'] == \
        "unknown argument 'filter'; allowed: text"
    # tools whose schema allows extra arguments get them
    reply = _call(endpoint, 'tools/call', {'name': 'fail',
                                           'arguments': {'x': 1}})
    assert 'TypeError' in reply['result']['content'][0]['text']


@pytest.mark.parametrize('method, params, code', [
    ('nosuchmethod', None, mcp.METHOD_NOT_FOUND),
    ('tools/call', {'name': 'nosuchtool'}, mcp.INVALID_PARAMS),
    ('tools/call', {'name': 'echo', 'arguments': [1]}, mcp.INVALID_PARAMS),
    ('ping', [1, 2], mcp.INVALID_PARAMS),
])
def test_errors(endpoint, method, params, code):
    assert _call(endpoint, method, params)['error']['code'] == code


def _logged(caplog):
    return [(record.levelno, record.getMessage())
            for record in caplog.records if record.name == LOGGER]


def test_every_call_is_logged(endpoint, caplog):
    caplog.set_level(logging.INFO, LOGGER)
    _call(endpoint, 'tools/call', {'name': 'echo', 'arguments': {'text': 'hi'}})
    (level, message), = _logged(caplog)
    assert level == logging.INFO
    assert message.startswith("[mcp] echo(text='hi') -> echo: hi (8 chars, ")
    assert message.endswith(' s)')


def test_tool_reply_header_is_logged(caplog):
    def reply(context, device):
        return '# get_history | t/value | 14:00:00 to 15:00:00 (CET)\n' \
               '# shown 3 of 3 changes | truncated: no\n14:44:00  4.100'
    endpoint = mcp.McpEndpoint(SimpleNamespace(log=logging.getLogger(LOGGER)),
                               [mcp.Tool('get_history', '', {}, reply)])
    caplog.set_level(logging.INFO, LOGGER)
    _call(endpoint, 'tools/call', {'name': 'get_history',
                                   'arguments': {'device': 't'}})
    (_, message), = _logged(caplog)
    assert message.startswith(
        "[mcp] get_history(device='t') -> get_history | t/value | 14:00:00 "
        "to 15:00:00 (CET); shown 3 of 3 changes | truncated: no (")


def test_errors_are_logged(endpoint, caplog):
    caplog.set_level(logging.INFO, LOGGER)
    endpoint.tools['refuse'] = mcp.Tool('refuse', '', {}, _refuse)
    _call(endpoint, 'tools/call', {'name': 'refuse'})
    _call(endpoint, 'tools/call', {'name': 'fail'})
    _call(endpoint, 'tools/call', {'name': 'echo',
                                   'arguments': {'filter': 'x'}})
    _call(endpoint, 'tools/call', {'name': 'nosuchtool'})
    logged = _logged(caplog)
    assert logged[0][0] == logging.INFO
    assert logged[0][1].startswith('[mcp] refuse() -> error: no cache '
                                   'connection (')
    # a crash is a bug: logged as an error, with the traceback
    assert logged[1] == (logging.ERROR, '[mcp] fail() failed')
    crash = [record for record in caplog.records if record.name == LOGGER][1]
    assert crash.exc_info[0] is RuntimeError
    assert logged[2] == (logging.INFO,
                         "[mcp] echo(filter='x') -> unknown argument filter")
    assert logged[3] == (logging.INFO, "[mcp] unknown tool 'nosuchtool'")


def test_long_arguments_are_cut_in_the_log(endpoint, caplog):
    caplog.set_level(logging.INFO, LOGGER)
    _call(endpoint, 'tools/call', {'name': 'echo',
                                   'arguments': {'text': 'x' * 1000}})
    (_, message), = _logged(caplog)
    assert "echo(text='xxx" in message
    assert "...) -> " in message
    assert len(message) < 600


def test_client_is_logged(endpoint, caplog):
    caplog.set_level(logging.INFO, LOGGER)

    def call(method, params):
        message = {'jsonrpc': '2.0', 'id': 1, 'method': method,
                   'params': params}
        return asyncio.run(endpoint.dispatch(message, '10.1.2.3'))

    call('initialize', {'protocolVersion': '2025-06-18',
                        'clientInfo': {'name': 'test-agent', 'version': '1.0'}})
    call('tools/call', {'name': 'echo', 'arguments': {'text': 'hi'}})
    # a client that does not name itself, or names itself oddly
    call('initialize', {'clientInfo': 'agent'})
    call('initialize', {'clientInfo': {'name': 'x\ny' * 100}})
    logged = [message for _, message in _logged(caplog)]
    assert logged[0] == ("[mcp] 10.1.2.3: initialize: client 'test-agent' "
                         "'1.0', protocol '2025-06-18'")
    assert logged[1].startswith("[mcp] 10.1.2.3: echo(text='hi') -> echo: hi (")
    assert logged[2] == ('[mcp] 10.1.2.3: initialize: client None None, '
                         'protocol None')
    # the name stays on one line and is cut
    assert '\n' not in logged[3]
    assert len(logged[3]) < 200


def test_requested_by(monkeypatch):
    seen = []

    def who(context):
        seen.append(context.requested_by)
        return 'ok'

    daemon = SimpleNamespace(log=logging.getLogger(LOGGER))
    endpoint = mcp.McpEndpoint(daemon=daemon, tools=[
        mcp.Tool('who', 'Who asks.', {'type': 'object'}, who)])

    def call(method, params, client):
        message = {'jsonrpc': '2.0', 'id': 1, 'method': method,
                   'params': params}
        return asyncio.run(endpoint.dispatch(message, client))

    call('initialize', {'clientInfo': {'name': 'agent', 'version': '2.1'}},
         '10.1.2.3')
    call('tools/call', {'name': 'who'}, '10.1.2.3')
    # another address that never named itself
    call('tools/call', {'name': 'who'}, '10.9.9.9')
    # a name that tries to span lines
    call('initialize', {'clientInfo': {'name': 'a\nb', 'version': None}},
         '10.1.2.3')
    call('tools/call', {'name': 'who'}, '10.1.2.3')
    assert seen == ['client at 10.1.2.3: agent 2.1 (unverified)',
                    'client at 10.9.9.9: name unknown (unverified)',
                    'client at 10.1.2.3: a b (unverified)']

    # only the newest addresses are remembered
    monkeypatch.setattr(mcp, 'MAX_CLIENTS', 2)
    for address in ('10.0.0.1', '10.0.0.2', '10.0.0.3'):
        call('initialize', {'clientInfo': {'name': address}}, address)
    assert list(endpoint.client_names) == ['10.0.0.2', '10.0.0.3']


def test_invalid_request(endpoint):
    reply = asyncio.run(endpoint.dispatch({'id': 1, 'method': 'ping'}))
    assert reply['error']['code'] == mcp.INVALID_REQUEST
    reply = asyncio.run(endpoint.dispatch([1, 2]))
    assert reply['error']['code'] == mcp.INVALID_REQUEST


def _post(body):
    request = Request('http://%s/mcp' % daemon_addr, data=body,
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=5) as response:
        return response.status, response.read()


def test_mcp_over_http(daemon):
    status, body = _post(json.dumps({
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-06-18',
                   'clientInfo': {'name': 'test-agent',
                                  'version': '1.0'}}}).encode())
    assert status == 200
    assert json.loads(body)['result']['serverInfo']['name'] == 'nicos-daemon'
    # logged in the daemon's log file, with the address of the client
    with open(path.join(config.logging_path, 'daemon', 'current'),
              encoding='utf-8') as f:
        assert "[mcp] 127.0.0.1: initialize: client 'test-agent' '1.0', " \
               "protocol '2025-06-18'" in f.read()

    status, _ = _post(json.dumps({
        'jsonrpc': '2.0', 'method': 'notifications/initialized'}).encode())
    assert status == 202

    status, body = _post(b'{not json')
    assert json.loads(body)['error']['code'] == mcp.PARSE_ERROR
