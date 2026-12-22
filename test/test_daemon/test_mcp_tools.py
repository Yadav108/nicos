"""Tests for the daemon's MCP tools."""

import json
import logging
import re
import threading
import time
from os import path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from nicos import config
from nicos.core import CacheError
from nicos.core.status import BUSY, OK
from nicos.protocols.daemon import STATUS_IDLE, STATUS_RUNNING
from nicos.services.daemon import mcp_tools
from nicos.services.daemon.mcp import INSTRUCTIONS, McpContext, ToolError
from nicos.utils.loggers import INPUT

from test.test_daemon.test_client import load_setup
from test.utils import daemon_addr

session_setup = 'mcp'


# what the tests expect in the cache; password must never be shown
CACHE_VALUES = {
    'motor1': {'value': 12.3, 'status': (OK, 'idle'), 'password': 'secret123'},
    'temp1': {'value': 4.2, 'status': (BUSY, 'ramping')},
    'shutter': {'value': 'open', 'status': (OK, '')},
}


def _daemon_context(session, status=STATUS_IDLE, script=None, messages=()):
    """The real session; the daemon's script state and message buffer are
    not part of it."""
    controller = SimpleNamespace(status=status, current_script=script,
                                 lineno=7)
    return McpContext(session, SimpleNamespace(_controller=controller,
                                               _messages=list(messages)))


@pytest.fixture
def context(session):
    for setup in ('mcp', 'mcp_extra', 'mcp_history'):
        for name in session.getSetupInfo()[setup]['devices']:
            session.getDevice(name)
    # undo what earlier tests put into the cache; the axes, the coder, the
    # detector and the hidden motor have no value until something reads them
    for name in ('motor1', 'temp1', 'shutter', 'det1', 'hidden', 'Sth', 'Psi',
                 'coder1'):
        for key in ('value', 'target', 'fixed'):
            session.cache.delete(name, key)
    for name, values in CACHE_VALUES.items():
        for key, value in values.items():
            session.cache.put(name, key, value)
    session.cache.flush()
    return _daemon_context(session)


def test_overview(context):
    text = mcp_tools.get_overview(context)
    assert text.startswith('# get_overview')
    assert 'truncated: no' in text
    assert '## rules' in text
    assert 'never start scripts' in text
    assert 'https://forge.frm2.tum.de/nicos/doc/nicos-master/' in text
    assert 'instrument: INSTR (' in text
    exp = context.session.experiment
    assert 'proposal: %s "%s"' % (exp.proposal, exp.title) in text
    assert 'detectors (used by scans and count): (none)' in text
    assert 'environment (read at every scan point): (none)' in text
    # no scripts folder until there is a tool that writes scripts
    assert 'scripts/model' not in text
    assert 'daemon: idle' in text
    assert 'setups (4): mcp, mcp_extra, mcp_history, stdsystem' in text
    assert re.search(r'^more setups: \d+ available, not loaded', text,
                     re.MULTILINE)
    assert 'devices: 10 user-visible' in text
    lowlevel = [name for name, dev in context.session.devices.items()
                if 'devlist' not in dev.visibility]
    assert 'hidden' in lowlevel
    assert 'lowlevel devices (not in the user list): %d -> the same calls ' \
        'with lowlevel=true' % len(lowlevel) in text
    assert re.search(r'^commands: \d+ ', text, re.MULTILINE)
    exp.setDetectors(['det1'])
    try:
        assert 'detectors (used by scans and count): det1' in \
            mcp_tools.get_overview(context)
    finally:
        exp.setDetectors([])


def test_overview_running_script(context):
    script = SimpleNamespace(name='myscan.py')
    text = mcp_tools.get_overview(_daemon_context(context.session,
                                                  STATUS_RUNNING, script))
    assert "daemon: running 'myscan.py', line 7" in text


def test_devices_index(context):
    text = mcp_tools.get_info(context, section='devices')
    assert 'shown 10 of 10 | truncated: no' in text
    assert 'motor1  moveable  deg  Sample rotation' in text
    assert 'temp1  moveable  K  Sample temperature' in text
    assert 'det1  detector  s  Counting timer' in text
    assert 'hidden' not in text
    assert text.index('## setup mcp\n') < text.index('motor1') < \
        text.index('## setup mcp_extra') < text.index('temp1')


def test_devices_index_lowlevel(context):
    text = mcp_tools.get_info(context, section='devices', lowlevel=True)
    # each setup's lowlevel devices come after its user devices
    assert text.index('## setup mcp\n') < text.index('motor1  moveable') < \
        text.index('## setup mcp, lowlevel\n') < \
        text.index('hidden  moveable  V  Low-level')
    assert '## setup mcp_history, lowlevel\n' in text
    assert '\nT_numbers  moveable  K' in text

    text = mcp_tools.get_info(context, section='devices', name='hid*',
                              lowlevel=True)
    assert 'shown 1 of 1' in text
    assert 'hidden  moveable' in text
    assert 'hidden' not in mcp_tools.get_info(context, section='devices',
                                              name='hid*')


def test_lowlevel_bad_arguments(context):
    with pytest.raises(ToolError, match='only for section="devices"'):
        mcp_tools.get_info(context, section='commands', lowlevel=True)
    with pytest.raises(ToolError, match='lowlevel must be true or false'):
        mcp_tools.get_info(context, section='devices', lowlevel='yes')
    with pytest.raises(ToolError, match='lowlevel must be true or false'):
        mcp_tools.get_device_info(context, lowlevel=1)


def test_devices_pattern(context):
    text = mcp_tools.get_info(context, section='devices', name='temp*')
    assert 'temp1' in text
    assert 'motor1' not in text


def test_device_detail(context):
    text = mcp_tools.get_info(context, section='devices', name='MOTOR1')
    # same as get_device_info for this device
    assert text == mcp_tools.get_device_info(context, devices=['motor1'])
    assert '## motor1' in text
    assert 'setup: mcp' in text
    assert 'description: Sample rotation' in text
    assert 'value: 12.300 deg' in text
    text = mcp_tools.get_info(context, section='devices', name='hidden')
    assert 'hidden from the user device list' in text


def test_device_detail_not_readable(context):
    text = mcp_tools.get_device_info(context, devices=['Exp'])
    assert 'type: device (nicos.devices.experiment.Experiment)' in text
    assert 'value: - (device is not readable)' in text
    assert 'Exp' not in mcp_tools.get_device_info(context)


def test_unknown_device_suggests_names(context):
    with pytest.raises(ToolError, match="unknown device 'motr1'; "
                                        "did you mean: motor1"):
        mcp_tools.get_info(context, section='devices', name='motr1')


def test_commands_index_and_detail(context):
    text = mcp_tools.get_info(context, section='commands')
    assert re.search(r'^scan\(dev, .*\)  Scan over device\(s\) and count '
                     r'detector\(s\)\.$', text, re.MULTILINE), text
    # hidden commands are left out
    assert 'SetMode' not in text
    text = mcp_tools.get_info(context, section='commands', name='scan')
    assert text.splitlines()[1] == '# truncated: no'
    assert text.splitlines()[2].startswith('scan(dev, ')
    assert 'For scans *around* a center, use the `cscan()` command.' in text


def test_setups(context):
    text = mcp_tools.get_info(context, section='setups')
    assert 'mcp  Devices for the MCP tools test' in text
    text = mcp_tools.get_info(context, section='setups', name='mcp_extra')
    assert 'description: second setup for the MCP tools tests' in text
    assert 'temp1' in text


def test_setups_available_but_not_loaded(context):
    text = mcp_tools.get_info(context, section='setups')
    assert text.index('## loaded') < text.index('\nmcp  ') < \
        text.index('## available, not loaded') < \
        text.index('\naxis  axis') < text.index('\ntas  tas')
    # sorted ignoring case
    assert text.index('\nalias_config2  ') < text.index('\nalias_T  ')
    # groups that users do not see either
    for hidden in ('daemon', 'startup', 'script_tests'):
        assert not re.search(r'^%s  ' % hidden, text, re.MULTILINE)
    # patterns ignore case and apply to both groups
    text = mcp_tools.get_info(context, section='setups', name='ALIAS*')
    assert 'shown 5 of 5' in text
    assert '## loaded' not in text
    text = mcp_tools.get_info(context, section='setups', name='m*')
    assert '\nmcp  ' in text
    assert '\nmonotest  ' in text


def test_topics_index(context):
    text = mcp_tools.get_info(context, section='topics')
    assert 'shown 3 of 3 | truncated: no' in text
    # the summary skips the heading's underline
    assert 'Alignment  mcp  Sample alignment' in text
    # a topic name in two setups is shown for each
    assert 'Cooling  mcp  Cooling as the main setup describes it.' in text
    assert 'Cooling  mcp_extra  Cool down with temp1.' in text
    # topics of setups that are not loaded are left out
    assert 'nicos_demo' not in text
    text = mcp_tools.get_info(context, section='topics', name='ali*')
    assert 'shown 1 of 1' in text


def test_topic_detail(context):
    text = mcp_tools.get_info(context, section='topics', name='alignment')
    assert text.splitlines()[:5] == [
        '# get_info | help topic Alignment', '# truncated: no',
        'topic: Alignment', 'setup: mcp', '']
    assert 'Align `Sth <dev:Sth>`_ first, then use `scan <cmd:scan>`_.' \
        in text
    # the links, as calls of these tools
    assert text.splitlines()[-4:] == [
        'links:',
        '  device Sth -> get_info(section="devices", name="Sth")',
        '  command scan -> get_info(section="commands", name="scan")',
        '  topic Cooling -> get_info(section="topics", name="Cooling")']
    text = mcp_tools.get_info(context, section='topics', name='Cooling')
    assert 'setup: mcp\n' in text
    assert 'setup: mcp_extra\n' in text
    with pytest.raises(ToolError, match="unknown help topic 'Alignmnt'; "
                                        "did you mean: Alignment"):
        mcp_tools.get_info(context, section='topics', name='Alignmnt')
    # nothing close, but few topics: all are listed
    with pytest.raises(ToolError, match="unknown help topic 'xyz'; known: "
                                        "Alignment, Cooling$"):
        mcp_tools.get_info(context, section='topics', name='xyz')


def test_topics_in_overview_and_setup(context):
    assert 'help topics (instrument notes from the setups): 3 -> ' \
        'get_info(section="topics")' in mcp_tools.get_overview(context)
    text = mcp_tools.get_info(context, section='setups', name='mcp')
    assert 'help topics: Alignment, Cooling -> get_info(section="topics", ' \
        'name="<topic>")' in text


def test_bad_arguments(context):
    with pytest.raises(ToolError, match='unknown section'):
        mcp_tools.get_info(context, section='nosuch')
    with pytest.raises(ToolError, match='section is required'):
        mcp_tools.get_info(context, name='scan')


def test_format_reply_truncates():
    lines = ['x' * 99] * 1000
    text = mcp_tools.format_reply('title', lines, 'narrow it')
    assert len(text) <= mcp_tools.REPLY_LIMIT
    assert 'truncated: yes' in text
    assert '# hint: narrow it' in text


def _call_tool(name, arguments, timeout=10):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                       'params': {'name': name, 'arguments': arguments}})
    request = Request('http://%s/mcp' % daemon_addr, data=body.encode(),
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read())['result']
    text = result['content'][0]['text']
    assert len(text) <= mcp_tools.REPLY_LIMIT
    return result['isError'], text


def test_overview_and_info_on_daemon(client):
    load_setup(client, 'daemontest')

    is_error, text = _call_tool('get_overview', {})
    assert not is_error, text
    assert 'instrument: INSTR' in text
    assert 'daemontest' in text

    is_error, text = _call_tool('get_info', {'section': 'devices'})
    assert not is_error, text
    assert 'dm1  moveable  mm' in text
    is_error, text = _call_tool('get_info', {'section': 'devices',
                                             'lowlevel': True})
    assert not is_error, text
    assert 'dm1  moveable  mm' in text

    is_error, text = _call_tool('get_info',
                                {'section': 'commands', 'name': 'scan'})
    assert not is_error, text
    assert text.splitlines()[2].startswith('scan(')

    is_error, text = _call_tool('get_info',
                                {'section': 'devices', 'name': 'dmm1'})
    assert is_error
    assert 'did you mean' in text


def test_positions_short_form(context):
    text = mcp_tools.get_device_info(context)
    assert 'shown 9 of 9 | truncated: no' in text
    assert 'motor1  12.300  deg  ok' in text
    assert 'temp1  4.200  K  busy: ramping' in text
    assert 'shutter  open  -  ok' in text
    assert 'hidden' not in text


def test_positions_lowlevel(context):
    text = mcp_tools.get_device_info(context, lowlevel=True)
    assert text.index('motor1  12.300  deg  ok') < \
        text.index('\n## lowlevel devices\n') < \
        text.index('hidden  ?  V  no value in cache')
    assert 'T_numbers  ' in text

    text = mcp_tools.get_device_info(context, setup='mcp', lowlevel=True)
    assert 'hidden  ?' in text
    assert 'T_numbers' not in text


def test_positions_of_one_setup(context):
    text = mcp_tools.get_device_info(context, setup='mcp')
    assert 'motor1' in text
    assert 'temp1' not in text
    with pytest.raises(ToolError, match='did you mean: mcp'):
        mcp_tools.get_device_info(context, setup='mpc')


def test_positions_detail(context):
    context.session.cache.put('motor1', 'target', 12.3)
    text = mcp_tools.get_device_info(context, devices=['motor1'])
    assert '# truncated: no' in text
    assert 'value: 12.300 deg' in text
    assert 'status: ok' in text
    assert 'last target: 12.300 deg' in text
    assert 'user limits: -10.000 .. 90.000' in text
    assert 'absolute limits: -180.000 .. 180.000' in text
    assert 's ago)' in text
    # only allowlisted cache keys are ever read
    assert 'secret123' not in text


def test_positions_switch_without_unit(context):
    text = mcp_tools.get_device_info(context, devices=['shutter'])
    assert 'value: open\n' in text
    assert 'allowed values: open, closed' in text
    text = mcp_tools.get_info(context, section='devices', name='shutter')
    assert 'allowed values: open, closed' in text


def test_positions_empty_and_none_values(context):
    context.session.cache.put('motor1', 'value', '')
    context.session.cache.put('temp1', 'value', None)
    text = mcp_tools.get_device_info(context)
    assert "motor1  ''  deg  ok" in text
    assert 'temp1  none  K  busy: ramping' in text


def test_instructions_name_only_existing_tools():
    names = {tool.name for tool in mcp_tools.TOOLS}
    for text in [INSTRUCTIONS] + mcp_tools.RULES:
        mentioned = set(re.findall(r'\b(?:get|create)_\w+|\bdry_run\b', text))
        assert mentioned <= names, text


def test_alias(context):
    text = mcp_tools.get_device_info(context, devices=['rot'])
    assert 'description: Sample rotation' in text
    assert 'alias of: motor1' in text
    assert 'type: moveable (nicos.devices.generic.virtual.VirtualMotor)' in text
    text = mcp_tools.get_info(context, section='devices')
    assert 'rot  moveable  deg  alias of motor1' in text


def test_unit_is_not_read_from_the_device(context, monkeypatch):
    """A volatile unit (e.g. EPICS) would be read from the hardware by its
    getter: the tools take the unit as last known instead."""
    def live(self):
        raise AssertionError('unit read through the device getter')

    for name in ('motor1', 'temp1'):
        monkeypatch.setattr(type(context.session.devices[name]), 'unit',
                            property(live))
    text = mcp_tools.get_device_info(context)
    assert 'motor1  12.300  deg  ok' in text
    assert 'temp1  4.200  K  busy: ramping' in text
    # also through an alias
    assert 'value: 12.300 deg' in mcp_tools.get_device_info(
        context, devices=['rot'])


def test_attached_devices_below(context):
    text = mcp_tools.get_device_info(context, devices=['Sth'])
    lines = text.splitlines()
    i = lines.index('attached devices (below: what Sth uses):')
    assert lines[i + 1:i + 4] == [
        '  coder (Main axis encoder device): coder1  ?  deg  no value in '
        'cache  sensor',
        '  motor (Axis motor device): motor1  12.300  deg  ok  moveable',
        '  obs (Auxiliary encoders used to verify position): not attached']
    # nothing attaches Sth
    assert 'used by' not in text


def test_attached_devices_above_and_sides(context):
    text = mcp_tools.get_device_info(context, devices=['motor1'])
    lines = text.splitlines()
    i = lines.index('used by (above: devices that attach motor1):')
    assert lines[i + 1:i + 8] == [
        '  coder1, as motor (Motor to read out to get coder value)',
        '  Psi, as motor (Axis motor device) via alias rot',
        '  Sth, as motor (Axis motor device)',
        'next to it (sides: other devices attached to the same device):',
        '  under coder1: (none)',
        '  under Psi: (none)',
        '  under Sth: coder=coder1']
    assert 'attached devices (below' not in text
    # get_info gives the same detail
    assert text == mcp_tools.get_info(context, section='devices',
                                      name='motor1')


def test_attached_through_alias(context):
    """Psi attaches the alias rot, not motor1, like the demo's tas attaches
    the alias sth, not the table sth_st."""
    lines = mcp_tools.get_device_info(context, devices=['rot']).splitlines()
    assert '  Psi, as motor (Axis motor device)' in lines
    assert '  Sth, as motor (Axis motor device) via device motor1' in lines
    lines = mcp_tools.get_device_info(context, devices=['Psi']).splitlines()
    assert '  motor (Axis motor device): rot  12.300  deg  ok  moveable' \
        in lines


def test_no_relations_no_lines(context):
    text = mcp_tools.get_device_info(context, devices=['temp1'])
    assert 'attached' not in text
    assert 'used by' not in text


def test_detector_without_value(context):
    text = mcp_tools.get_device_info(context, devices=['det1'])
    assert 'value: ? - no current value; detectors have one only during ' \
        'and shortly after counting' in text


def test_positions_missing_value(context):
    text = mcp_tools.get_device_info(context, devices=['hidden'])
    assert 'value: ? - no value in cache' in text


def test_target_of_moving_device(context):
    context.session.cache.put('temp1', 'target', 5.0)
    text = mcp_tools.get_device_info(context, devices=['temp1'])
    # temp1 is busy, so this is where it is going
    assert 'target: 5.000 K' in text
    assert 'last target' not in text


def test_devices_as_string(context):
    assert mcp_tools.get_device_info(context, devices='motor1') == \
        mcp_tools.get_device_info(context, devices=['motor1'])


def test_setup_not_loaded(context):
    for call in (lambda: mcp_tools.get_device_info(context, setup='axis'),
                 lambda: mcp_tools.get_info(context, section='setups',
                                            name='AXIS')):
        with pytest.raises(ToolError, match="setup '(axis|AXIS)' exists but "
                                            "is not loaded; loaded setups: "
                                            "mcp, mcp_extra, mcp_history, "
                                            "stdsystem"):
            call()
    with pytest.raises(ToolError, match="unknown loaded setup 'nosuch'"):
        mcp_tools.get_device_info(context, setup='nosuch')


def test_setup_devices_sorted_ignoring_case(context):
    text = mcp_tools.get_info(context, section='setups', name='mcp')
    assert text.index('\n  motor1  ') < text.index('\n  Psi  ') < \
        text.index('\n  rot  ') < text.index('\n  Sth  ')


def test_index_without_matches(context):
    text = mcp_tools.get_info(context, section='commands', name='zz*')
    assert 'shown 0 of 0' in text
    assert '# nothing found' in text
    text = mcp_tools.get_info(context, section='commands')
    assert 'nothing found' not in text


def test_positions_bad_arguments(context, monkeypatch):
    with pytest.raises(ToolError, match='did you mean: motor1'):
        mcp_tools.get_device_info(context, devices=['motr1'])
    with pytest.raises(ToolError, match='not both'):
        mcp_tools.get_device_info(context, devices=['motor1'], setup='mcp')
    with pytest.raises(ToolError, match='at most'):
        mcp_tools.get_device_info(
            context, devices=['motor1'] * (mcp_tools.MAX_DETAIL_DEVICES + 1))
    monkeypatch.setattr(context.session, 'cache', None)
    with pytest.raises(ToolError, match='no cache connection'):
        mcp_tools.get_device_info(context)


def test_get_device_info_on_daemon(client):
    load_setup(client, 'daemontest')
    client.run_and_wait('read(dm1)')

    is_error, text = _call_tool('get_device_info', {})
    assert not is_error, text
    assert 'dm1  ' in text

    is_error, text = _call_tool('get_device_info', {'devices': ['dm1']})
    assert not is_error, text
    assert 'mm' in text
    assert 'user limits: -50' in text
    assert 'absolute limits: -100' in text

    is_error, text = _call_tool('get_device_info', {'device': 'dm1'})
    assert is_error
    assert text == "unknown argument 'device'; allowed: devices, setup, " \
        "lowlevel"

    # a real Axis: dm1 is attached below it as its motor
    is_error, text = _call_tool('get_device_info', {'devices': ['dax']})
    assert not is_error, text
    assert 'attached devices (below: what dax uses):' in text
    assert re.search(r'^  motor \([^)]*\): dm1  .*  moveable$', text,
                     re.MULTILINE), text
    assert re.search(r'^  coder \([^)]*\): not attached$', text,
                     re.MULTILINE), text
    is_error, text = _call_tool('get_device_info', {'devices': ['dm1']})
    assert not is_error, text
    assert re.search(r'^  dax, as motor', text, re.MULTILINE), text
    # the alias of dm1 is not counted as a device that attaches it
    assert 'dmalias, as' not in text


# -- output logs, with messages shaped like those of a real daemon ---------

T0 = time.mktime((2026, 11, 24, 14, 44, 0, 0, 0, -1))
NAME_ERROR = '''\
Traceback (most recent call last):
  File "/nicos/services/daemon/script.py", line 157, in execute
    controller.start_exec(self.code[self.curblock],
        password             = 'hunter2'

  File "<script>", line 3, in <module>
    x = undefined_name
NameError: name 'undefined_name' is not defined'''
LIMIT_ERROR = '''\
Traceback (most recent call last):
  File "/nicos/core/device.py", line 1707, in _check_start
    raise LimitError(self, 'moving to %s is not allowed: %s' %
        pos                  = 9999.0

nicos.core.errors.LimitError: [sth_st] moving to 9999.000 deg is not allowed'''
MESSAGES = [
    ('nicos', T0, INPUT,
     '>>> [admin 2026-11-24 14:44:00]  scan(sth, 304, 0.5, 5, t=0.2)\n',
     None, 'r1'),
    ('nicos', T0 + 1, logging.INFO, '=' * 100 + '\n', None, 'r1'),
    ('nicos', T0 + 2, logging.INFO,
     '1/5      304.000  2.001    0.200    637\n', None, 'r1'),
    ('nicos', T0 + 3, logging.DEBUG, 'debug detail\n', None, 'r1'),
    ('nicos', T0 + 60, INPUT,
     '>>> [user 2026-11-24 14:45:00] -------------------- run.py\n'
     'for i in range(2):\n    maw(T, 5)\nx = undefined_name\n' + '-' * 40,
     None, 'r2'),
    ('T', T0 + 61, logging.INFO, 'moving to 5.000 K\n', None, 'r2'),
    ('nicos', T0 + 62, logging.WARNING, 'helium level low\n', None, 'r2'),
    ('nicos', T0 + 63, logging.ERROR,
     "NameError - name 'undefined_name' is not defined\n", NAME_ERROR, 'r2'),
    ('sth_st', T0 + 64, logging.ERROR, 'Out of bounds - [sth_st] moving to '
     '9999.000 deg is not allowed\n', LIMIT_ERROR, 'r3'),
]


def _logs(messages=None, **arguments):
    # the logs come only from the daemon's message buffer, not the session
    context = _daemon_context(None, messages=MESSAGES if messages is None
                              else messages)
    return mcp_tools.get_output_logs(context, **arguments)


def test_logs_all():
    text = _logs()
    lines = text.splitlines()
    assert lines[0].startswith('# get_output_logs | view=all | '
                               '14:44:00 to 14:45:04 (')
    assert lines[1] == '# shown 8 of 8 | truncated: no | cursor: none'
    assert '# buffer: 9 messages since 2026-11-24 14:44:00' in text
    assert '14:44:00 > scan(sth, 304, 0.5, 5, t=0.2) (by admin)' in lines
    # rulers and blank runs that only align console output are shortened
    assert '14:44:01 ==========' in lines
    assert '14:44:02 1/5  304.000  2.001  0.200  637' in lines
    assert 'debug detail' not in text
    assert '14:45:01 T: moving to 5.000 K' in lines
    assert '14:45:02 WARNING helium level low' in lines


def test_logs_tracebacks_are_short():
    lines = _logs().splitlines()
    i = lines.index("14:45:03 ERROR NameError - name 'undefined_name' is "
                    "not defined")
    assert lines[i + 1] == '    stopped at script line 3: x = undefined_name'
    assert lines[i + 2].startswith('14:45:04 ERROR sth_st: Out of bounds')
    text = '\n'.join(lines)
    # no frames, no local variables
    assert 'hunter2' not in text
    assert 'device.py' not in text


def test_logs_traceback_keeps_new_exception_text():
    message = ('nicos', T0, logging.ERROR, 'error in scan\n',
               'Traceback (most recent call last):\n  File "x.py", line 1\n'
               'ValueError: bad step', None)
    assert '    ValueError: bad step' in _logs([message]).splitlines()


def test_logs_script_code_keeps_indentation():
    lines = _logs(view='input').splitlines()
    i = lines.index('14:45:00 > script run.py (by user):')
    assert lines[i + 1:i + 4] == ['    for i in range(2):',
                                  '        maw(T, 5)',
                                  '    x = undefined_name']
    assert not any(set(line.strip()) == {'-'} for line in lines)


def test_logs_views():
    text = _logs(view='input')
    assert 'shown 2 of 2' in text
    assert 'moving to' not in text
    text = _logs(view='problems')
    assert 'shown 5 of 5' in text
    assert 'helium level low' in text
    assert 'run.py' in text
    assert 'moving to 5.000 K' not in text


def test_logs_paging_with_cursor():
    text = _logs(last_n=3)
    assert '# shown 3 of 8 | truncated: yes | cursor: %r' % (T0 + 62) in text
    assert 'cursor=' in text
    text = _logs(last_n=3, cursor=repr(T0 + 62))
    assert 'shown 3 of 5 | truncated: yes' in text
    assert '14:44:02 1/5' in text
    assert 'helium' not in text
    text = _logs(last_n=3, cursor=repr(T0 + 2))
    assert 'shown 2 of 2 | truncated: no | cursor: none' in text


def test_logs_time_window():
    assert 'shown 5 of 5' in _logs(**{'from': '2026-11-24 14:45'})
    assert 'shown 3 of 3' in _logs(**{'to': '2026-11-24T14:44:30'})
    now = time.time()
    recent = [('nicos', now - 7200, logging.INFO, 'two hours ago', None, ''),
              ('nicos', now - 60, logging.INFO, 'a minute ago', None, '')]
    text = _logs(recent, **{'from': '-1h', 'to': 'now'})
    assert 'a minute ago' in text
    assert 'two hours ago' not in text
    assert 'shown 2 of 2' in _logs(recent, **{'from': '-3h'})


def test_logs_filter():
    assert 'shown 1 of 1' in _logs(filter='HELIUM')
    # a regular expression: "|" separates alternatives
    assert 'shown 2 of 2' in _logs(filter='helium|NameError')
    assert 'shown 1 of 1' in _logs(filter='moving to .* K')
    assert 'shown 1 of 1' in _logs(filter=r'\[sth_st\]')
    # text that is no valid expression is searched for as written
    text = _logs(filter='scan(')
    assert 'shown 1 of 1' in text
    assert "filter='scan('" in text
    assert '# nothing found' in _logs(filter='nothing like this')
    # also matches the source of a message
    assert 'moving to 5.000 K' in _logs(filter='^T$')
    sample = [('Sample', T0, logging.INFO, 'set to 5\n', None, 'r1')]
    assert 'shown 1 of 1' in _logs(sample, filter='sample')


def test_logs_filter_on_scan_rows():
    """A pattern that backtracks for seconds per scan row in Python's re
    module returns at once with the regex module."""
    row = ' '.join(str(10000 + i * 37) for i in range(40)) + '\n'
    rows = [('nicos', T0 + i, logging.INFO, row, None, 'r1')
            for i in range(100)]
    start = time.monotonic()
    text = _logs(rows, filter=r'(\d+.?\d\s)+K')
    assert time.monotonic() - start < 1
    assert '# nothing found' in text
    assert 'filter stopped' not in text


def test_logs_filter_stops_at_the_timeout(monkeypatch):
    monkeypatch.setattr(mcp_tools, 'FILTER_TIMEOUT', 1)
    # each of these takes much longer than a second for (a|aa)+$
    rows = [('nicos', T0 + i, logging.INFO, 'a' * 40 + 'b', None, 'r1')
            for i in range(5)]
    newest = ('nicos', T0 + 10, logging.INFO, 'aaa', None, 'r1')
    start = time.monotonic()
    text = _logs(rows + [newest], filter='(a|aa)+$')
    assert time.monotonic() - start < 3
    # the newest lines are searched first: they are found
    assert 'shown 1 of 1' in text
    assert '# filter stopped after 1 s' in text


def test_logs_dates_across_days():
    messages = [('nicos', T0 - 86400, logging.INFO, 'yesterday', None, ''),
                ('nicos', T0, logging.INFO, 'today', None, '')]
    assert '2026-11-24 14:44:00 today' in _logs(messages).splitlines()


def test_logs_size_limits():
    messages = [('nicos', T0 + i, logging.INFO, 'x' * 5000, None, '')
                for i in range(mcp_tools.MAX_LOG_ITEMS)]
    text = _logs(messages, last_n=mcp_tools.MAX_LOG_ITEMS)
    assert len(text) <= mcp_tools.REPLY_LIMIT
    assert '[cut, 4700 more chars]' in text
    assert 'truncated: yes' in text
    # the newest messages are kept
    assert _logs(messages[-1:]).splitlines()[-1] in text.splitlines()
    script = ('nicos', T0, INPUT, '>>> [a 2026-11-24 14:44:00] -- x\n' +
              'read()\n' * 1000, None, '')
    assert '[cut, ' in _logs([script])


def test_logs_empty_buffer(context):
    text = _logs([])
    assert '# nothing found' in text
    assert 'buffer: empty' in text
    assert 'logs: none yet' in mcp_tools.get_overview(context)
    assert 'logs: 9 messages since 2026-11-24 14:44:00 -> get_output_logs' \
        in mcp_tools.get_overview(_daemon_context(context.session,
                                                  messages=MESSAGES))


@pytest.mark.parametrize('arguments, error', [
    ({'view': 'inputs'}, 'did you mean: input'),
    ({'last_n': 0}, 'last_n must be'),
    ({'last_n': 201}, 'last_n must be'),
    ({'last_n': '5'}, 'last_n must be'),
    ({'last_n': True}, 'last_n must be'),
    ({'from': 'yesterday'}, "cannot read from='yesterday'"),
    ({'cursor': 'abc'}, 'invalid cursor'),
])
def test_logs_bad_arguments(arguments, error):
    with pytest.raises(ToolError, match=error):
        _logs(**arguments)


def test_get_output_logs_on_daemon(client):
    load_setup(client, 'daemontest')
    client.run_and_wait("printinfo('hello from the mcp test')")

    is_error, text = _call_tool('get_output_logs', {'filter': 'mcp test'})
    assert not is_error, text
    assert re.search(r"\d\d:\d\d:\d\d > printinfo\('hello from the mcp "
                     r"test'\) \(by user\)", text)
    assert re.search(r'\d\d:\d\d:\d\d hello from the mcp test', text)

    is_error, text = _call_tool('get_output_logs', {'view': 'input',
                                                    'last_n': 1})
    assert not is_error, text
    assert 'shown 1 of' in text

    # the tool calls go to the daemon's log file, not to the clients;
    # a later script makes sure all earlier messages have arrived
    client.run_and_wait("printinfo('after the mcp calls')")
    shown = [sig[1][3] for sig in client._signals if sig[0] == 'message']
    assert 'after the mcp calls\n' in shown
    assert not [line for line in shown if 'get_output_logs(' in line]
    with open(path.join(config.logging_path, 'daemon', 'current'),
              encoding='utf-8') as f:
        assert "[mcp] 127.0.0.1: get_output_logs(filter='mcp test') -> " \
            in f.read()


# -- history, filled into and read back from the test cache -----------------
#
# As in test_stresstest/test_cache.py, the points are put with times just
# before now: the flatfile database stores every value in the file of the
# current day, and a range up to now reads that file.  Its history lasts for
# the whole test run, so every test has a device of its own (setup
# mcp_history) and sees no points of another test.

def _hour():
    """The hour up to a second ago, and T0 44 minutes into it: the times of
    14:00, 15:00 and 14:44."""
    until = float(int(time.time()) - 1)
    return until - 3600, until, until - 3600 + 2640


def _date(stamp):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stamp))


def _clock(stamp, since, until):
    """A time as get_history shows it: the date only if the range has two."""
    if time.localtime(since)[:3] != time.localtime(until)[:3]:
        return _date(stamp)
    return time.strftime('%H:%M:%S', time.localtime(stamp))


def _write(session, device, points, key='value'):
    """Put (time, value) points into the cache; a value of None deletes, as
    a value that expires does: only then is the same value stored again."""
    for stamp, value in points:
        if value is None:
            session.cache.delete(device, key, time=stamp)
        else:
            session.cache.put(device, key, value, time=stamp)
    session.cache.flush()


def _query(context, device, since, until, **arguments):
    return mcp_tools.get_history(context, device=device, **dict(
        {'from': _date(since), 'to': _date(until)}, **arguments))


def _history(context, device, writes, since, until, **arguments):
    _write(context.session, device, writes, arguments.get('key', 'value'))
    return _query(context, device, since, until, **arguments)


def test_history_numbers(context):
    """"How did T behave?" / "was it stable?": summary, then the changes."""
    since, until, t0 = _hour()
    text = _history(context, 'T_numbers', [(t0 - 86400, 4.0), (t0, 4.1),
                                           (t0 + 60, 4.3), (t0 + 120, 4.2)],
                    since, until)
    lines = text.splitlines()
    assert lines[0].startswith('# get_history | T_numbers/value | %s to %s (' %
                               (_clock(since, since, until),
                                _clock(until, since, until)))
    assert lines[1] == '# shown 3 of 3 changes | truncated: no | cursor: none'
    assert 'unit: K' in lines
    # the value from before the range keeps its own date; values are raw,
    # not rounded by the device format (ManualMove formats to 3 digits)
    assert 'at start: 4.0 (set %s)' % _date(t0 - 86400) in lines
    assert 'changes in range: 3' in lines
    assert 'first: 4.1 at %s' % _clock(t0, since, until) in lines
    assert 'last: 4.2 at %s' % _clock(t0 + 120, since, until) in lines
    assert 'min: 4.0 at %s' % _date(t0 - 86400) in lines
    assert 'max: 4.3 at %s' % _date(t0 + 60) in lines
    # 4.0 held 2640 s, 4.1 and 4.3 60 s each, 4.2 840 s until the end
    assert re.search(r'^mean \(time-weighted\): 4\.0533333\d*, spread '
                     r'\(max - min\): 0\.2999999\d*, std dev '
                     r'\(time-weighted\): 0\.0903\d+$', text, re.MULTILINE)
    assert lines[-4:] == ['## time, value (raw)'] + [
        '%s  %s' % (_clock(stamp, since, until), value)
        for stamp, value in ((t0, 4.1), (t0 + 60, 4.3), (t0 + 120, 4.2))]


def test_history_values_are_raw(context):
    """No rounding by the device format, no cutting of long text."""
    since, until, t0 = _hour()
    text = _history(context, 'T_raw', [(t0, 39.99712834)], since, until)
    assert '%s  39.99712834' % _clock(t0, since, until) in text
    text = _history(context, 'sw_raw', [(t0, 'x' * 1000)], since, until)
    assert '%s  %s' % (_clock(t0, since, until), 'x' * 1000) in text
    assert '[cut' not in text


def test_history_text_values(context):
    """"When did the shutter close?": the changes, no number summary."""
    since, until, t0 = _hour()
    text = _history(context, 'SW_TEXT', [(t0 - 7200, 'open'),
                                         (t0 + 30, 'closed'),
                                         (t0 + 90, 'open')], since, until)
    assert text.startswith('# get_history | sw_text/value |')
    assert 'at start: open (set %s)' % _date(t0 - 7200) in text
    assert '%s  closed\n%s  open' % (_clock(t0 + 30, since, until),
                                     _clock(t0 + 90, since, until)) in text
    assert 'min:' not in text
    assert 'unit:' not in text


def test_history_status(context):
    """"Where did the motor stop?" also needs when it stopped moving."""
    since, until, t0 = _hour()
    text = _history(context, 'T_status', [(t0, (BUSY, 'ramping')),
                                          (t0 + 300, (OK, 'idle'))],
                    since, until, key='status')
    assert '%s  busy: ramping\n%s  ok' % (_clock(t0, since, until),
                                          _clock(t0 + 300, since, until)) \
        in text
    assert 'last: ok at %s' % _clock(t0 + 300, since, until) in text
    assert 'mean' not in text


def test_history_repeated_values_are_collapsed(context):
    """A value that expired is stored again when it comes back, e.g. after
    a restart: those are no changes."""
    since, until, t0 = _hour()
    text = _history(context, 'sw_repeated', [
        (t0 - 7200, 'open'), (t0, None), (t0, 'open'), (t0, None),
        (t0, 'open'), (t0 + 30, 'closed'), (t0 + 60, None),
        (t0 + 60, 'closed'), (t0 + 90, 'open')], since, until)
    lines = text.splitlines()
    assert lines[1] == '# shown 2 of 2 changes | truncated: no | cursor: none'
    assert 'changes in range: 2 (3 repeated values left out)' in lines
    assert lines[-2:] == ['%s  closed' % _clock(t0 + 30, since, until),
                          '%s  open' % _clock(t0 + 90, since, until)]
    # the first value seen in the range is kept when nothing came before
    text = _history(context, 'sw_first', [(t0, 'open'), (t0 + 60, None),
                                          (t0 + 60, 'open')], since, until)
    assert 'changes in range: 1 (1 repeated value left out)' in text
    assert 'first: open at %s' % _clock(t0, since, until) in text


def test_history_restart_rewrite_is_no_change(context):
    since, until, t0 = _hour()
    text = _history(context, 'T_restart', [(t0 - 86400, 12.3), (t0, None),
                                           (t0, 12.3)], since, until)
    assert 'changes in range: 0 (1 repeated value left out)' in text
    assert 'no change in range: the value at start held throughout' in text


def test_history_mean_is_time_weighted(context):
    """40 K for almost the whole hour and a short dip: the mean stays near 40,
    not the plain mean of the few logged values."""
    since, until, _ = _hour()
    points = [(since - 86400, 40.0), (since + 3420, 39.6),
              (since + 3480, 39.8), (since + 3540, 40.0)]
    text = _history(context, 'T_mean', points, since, until)
    # 40.0 for 3420 + 60 s, 39.6 and 39.8 for 60 s each
    assert re.search(r'mean \(time-weighted\): 39\.99\d*, spread '
                     r'\(max - min\): 0\.399999\d*', text)
    assert 'min: 39.6 at %s' % _date(since + 3420) in text


def test_history_no_change_in_range(context):
    since, until, t0 = _hour()
    text = _history(context, 'T_unchanged', [(t0 - 6 * 86400, 12.3)],
                    since, until)
    assert 'at start: 12.3 (set %s)' % _date(t0 - 6 * 86400) in text
    assert 'changes in range: 0' in text
    assert 'no change in range: the value at start held throughout' in text
    assert '## time' not in text


def test_history_paging_with_cursor(context):
    """Many changes: raw rows, newest first kept, older ones by cursor; the
    summary always covers the whole range."""
    since, until, _ = _hour()
    points = [(since + 10 * i, float(i)) for i in range(300)]
    text = _history(context, 'T_paging', points, since, until, points=10)
    lines = text.splitlines()
    assert lines[1] == '# shown 10 of 300 changes | truncated: yes | ' \
        'cursor: %r' % (since + 2900)
    assert '# hint: older changes: the same call with cursor=...; or ' \
        'narrow from/to' in lines
    # the newest 10, raw: change 290 is 2900 s into the range
    assert lines[-10] == '%s  290.0' % _clock(since + 2900, since, until)
    assert lines[-1] == '%s  299.0' % _clock(since + 2990, since, until)
    assert 'min: 0.0 at %s' % _date(since) in lines
    text = _query(context, 'T_paging', since, until, points=10,
                  cursor=repr(since + 2900))
    assert 'shown 10 of 290 changes | truncated: yes' in text
    assert text.splitlines()[-1].endswith('  289.0')
    assert 'min: 0.0 at %s' % _date(since) in text
    text = _query(context, 'T_paging', since, until, points=10,
                  cursor=repr(since + 100))
    assert 'shown 10 of 10 changes | truncated: no | cursor: none' in text


def test_history_text_values_keep_the_newest(context):
    since, until, t0 = _hour()
    changes = [(t0 + i, 'state%d' % i) for i in range(10)]
    text = _history(context, 'sw_newest', changes, since, until, points=3)
    assert '# shown 3 of 10 changes | truncated: yes | cursor: %r' % \
        (t0 + 7) in text
    assert 'state9' in text
    assert 'state6' not in text.split('## time, value (raw)')[1]


def test_history_alias(context):
    since, until, t0 = _hour()
    _write(context.session, 'T_aliased', [(t0, 1.0)])
    text = _query(context, 'T_alias', since, until)
    assert text.startswith('# get_history | T_aliased/value |')
    assert 'alias: T_alias points to T_aliased; this is the history of ' \
        'T_aliased' in text
    assert '%s  1.0' % _clock(t0, since, until) in text


def test_history_nothing_found(context):
    since, until, _ = _hour()
    text = _query(context, 'T_empty', since, until)
    assert '# nothing found: no history of T_empty/value in this range; the ' \
        'cache keeps no data this old' in text
    assert 'changes in range: 0' in text


def test_history_relative_times(context):
    now = time.time()
    _write(context.session, 'T_relative', [(now - 7200, 1.0), (now - 60, 2.0)])
    text = mcp_tools.get_history(context, device='T_relative',
                                 **{'from': '-1h', 'to': 'now'})
    assert 'at start: 1.0' in text
    assert 'changes in range: 1' in text


def test_history_without_cache(context, monkeypatch):
    def no_answer(*args):
        raise CacheError('cache not connected')

    # a device refuses to have its methods replaced, its class does not
    monkeypatch.setattr(type(context.session.cache), 'history', no_answer)
    with pytest.raises(ToolError, match='did not answer.*may be down'):
        mcp_tools.get_history(context, device='T_empty')
    monkeypatch.setattr(context.session, 'cache', None)
    with pytest.raises(ToolError, match='no cache connection: history is '
                                        'unavailable'):
        mcp_tools.get_history(context, device='T_empty')


def test_history_queries_are_limited(context, monkeypatch):
    monkeypatch.setattr(mcp_tools, 'HISTORY_QUERIES',
                        threading.BoundedSemaphore(1))
    mcp_tools.HISTORY_QUERIES.acquire()
    with pytest.raises(ToolError, match='busy: other history queries'):
        mcp_tools.get_history(context, device='temp1')
    mcp_tools.HISTORY_QUERIES.release()
    mcp_tools.get_history(context, device='temp1')


def test_history_of_device_without_value(context):
    with pytest.raises(ToolError, match='Exp is not readable'):
        mcp_tools.get_history(context, device='Exp')


@pytest.mark.parametrize('arguments, error', [
    ({}, 'device is required'),
    ({'device': 'tmp1'}, 'did you mean: temp1'),
    ({'device': 'temp1', 'key': 'password'}, "unknown key 'password'"),
    ({'device': 'temp1', 'points': 0}, 'points must be'),
    ({'device': 'temp1', 'cursor': 'abc'}, 'invalid cursor'),
    ({'device': 'temp1', 'points': 501}, 'points must be'),
    ({'device': 'temp1', 'points': True}, 'points must be'),
    ({'device': 'temp1', 'from': 'yesterday'}, "cannot read from="),
    ({'device': 'temp1', 'from': 'now', 'to': '-1h'}, 'from must be before'),
    ({'device': 'temp1', 'from': '-8d'}, 'at most 7 days'),
])
def test_history_bad_arguments(context, arguments, error):
    with pytest.raises(ToolError, match=error):
        mcp_tools.get_history(context, **arguments)


def test_history_range_of_exactly_7_days(context):
    # "from" and "to" are read with one clock, so this is not over the limit
    assert 'get_history | temp1/value' in mcp_tools.get_history(
        context, device='temp1', **{'from': '-7d'})


def test_get_history_on_daemon(client):
    load_setup(client, 'daemontest')
    client.run_and_wait('maw(dm1, 1); maw(dm1, 2)')

    # the daemon sends cache updates from a queue: the last one may need
    # a moment to arrive in the history
    for _ in range(50):
        is_error, text = _call_tool('get_history', {'device': 'dm1',
                                                    'from': '-5m'})
        if re.search(r'last: 2(\.0+)? at ', text):
            break
        time.sleep(0.1)
    assert not is_error, text
    assert text.startswith('# get_history | dm1/value |')
    assert 'unit: mm' in text
    assert re.search(r'last: 2(\.0+)? at ', text), text

    is_error, text = _call_tool('get_history', {'device': 'dm1',
                                                'key': 'password'})
    assert is_error


# -- dry run ------------------------------------------------------------------

def _message(text, level=logging.INFO, exc_text=None, name='nicos'):
    """A message as the dry run process sends it."""
    return [name, time.time(), level, text + '\n', exc_text, 'uuid']


def _fake_dry_run(monkeypatch, context, messages=(), result=None):
    """Replace the dry run process; return the arguments it was called
    with."""
    calls = []

    def run(code, uuid, **kwds):
        calls.append(dict(kwds, code=code))
        emitter = kwds['emitter']
        for message in messages:
            emitter.emit_event('simmessage', message)
        if result is not None:
            emitter.emit_event('simresult', [result[0], result[1], uuid])
        return SimpleNamespace(join=lambda: None)

    monkeypatch.setattr(context.session, 'runSimulation', run)
    return calls


def test_dry_run_passed(context, monkeypatch):
    calls = _fake_dry_run(monkeypatch, context, [
        _message('setting up dry run...'),
        _message('moving', name='motor1')],
        (61.0, {'motor1': ('5.000', '0.000', '5.000', ['mot']),
                'temp1': ('4.2', None, None, [])}))
    text = mcp_tools.dry_run(context, code='maw(motor1, 5)')
    assert text.startswith('# dry_run | passed\n# truncated: no\n')
    assert 'result: passed' in text
    assert 'estimated time: 1 min (61 s)' in text
    assert 'motor1: 0.000 to 5.000 (last 5.000) (aliases: mot)' in text
    # a device that did not move has no range
    assert 'temp1:' not in text
    assert text.endswith('## output\nsetting up dry run...\nmotor1: moving')
    assert calls == [{'code': 'maw(motor1, 5)', 'wait': False,
                      'emitter': calls[0]['emitter'],
                      'user': mcp_tools.DRY_RUN_USER,
                      'timeout': mcp_tools.DRY_RUN_TIMEOUT}]
    assert mcp_tools.DRY_RUN_USER.level == 10


def test_dry_run_failed_shows_script_line(context, monkeypatch):
    traceback = ('Traceback (most recent call last):\n'
                 '  File "/nicos/core/sessions/simulation.py", line 222, in '
                 'run\n'
                 '  File "%s", line 2, in <module>\n'
                 '    read(nodevice)\n'
                 "NameError: name 'nodevice' is not defined" %
                 mcp_tools.SCRIPT_PSEUDOFILE)
    _fake_dry_run(monkeypatch, context, [
        _message('Exception in dry run', logging.ERROR, traceback)],
        (-1, {}))
    text = mcp_tools.dry_run(context, code='printinfo(1)\nread(nodevice)')
    assert text.startswith('# dry_run | failed\n')
    assert 'result: failed\nerror: ERROR Exception in dry run\n' \
        '    stopped at script line 2: read(nodevice)\n' \
        "    NameError: name 'nodevice' is not defined" in text
    assert 'estimated time' not in text
    # the frames inside NICOS are left out
    assert 'simulation.py' not in text


def test_dry_run_stopped_at_the_time_limit(context, monkeypatch):
    # no result, and the dry run took as long as the limit
    monkeypatch.setattr(mcp_tools, 'DRY_RUN_TIMEOUT', 0)
    _fake_dry_run(monkeypatch, context, [_message('setting up dry run...')])
    text = mcp_tools.dry_run(context, code='while True:\n    pass')
    assert text.startswith('# dry_run | stopped\n')
    assert 'result: stopped after 0 s, the time limit' in text


def test_dry_run_without_result(context, monkeypatch):
    _fake_dry_run(monkeypatch, context)
    text = mcp_tools.dry_run(context, code='read()')
    assert 'result: failed: the dry run ended without a result' in text


def test_dry_run_refuses_time_sleep(context, monkeypatch):
    # the daemon refuses it in every script, before any dry run
    calls = _fake_dry_run(monkeypatch, context)
    text = mcp_tools.dry_run(context, code='import time\ntime.sleep(5)')
    assert 'result: failed before the dry run started' in text
    assert "use the NICOS command 'sleep'" in text
    assert not calls


def test_dry_run_one_at_a_time(context, monkeypatch):
    monkeypatch.setattr(mcp_tools, 'DRY_RUNS', threading.Lock())
    _fake_dry_run(monkeypatch, context, result=(0, {}))
    mcp_tools.DRY_RUNS.acquire()  # pylint: disable=consider-using-with
    with pytest.raises(ToolError, match='busy: another dry run is running'):
        mcp_tools.dry_run(context, code='read()')
    mcp_tools.DRY_RUNS.release()
    assert 'result: passed' in mcp_tools.dry_run(context, code='read()')
    # the lock is free again after a dry run
    assert not mcp_tools.DRY_RUNS.locked()


@pytest.mark.parametrize('arguments', [{}, {'code': ''}, {'code': '  \n'},
                                       {'code': 42}])
def test_dry_run_needs_code(context, arguments):
    with pytest.raises(ToolError, match='code is required'):
        mcp_tools.dry_run(context, **arguments)


def test_simulation_stops_itself_at_the_timeout(session):
    emitter = mcp_tools._DryRunEmitter('timeout-test')
    started = time.monotonic()
    supervisor = session.runSimulation('while True:\n    pass',
                                       emitter.request.reqid, wait=False,
                                       emitter=emitter, timeout=3)
    supervisor.join(30)
    assert not supervisor.is_alive()
    assert emitter.result is None
    # the process got --timeout=3, not the default of 30 s
    assert time.monotonic() - started < 10
    # the warning goes to the caller's emitter, not to the session log
    assert [message for message in emitter.messages
            if message[3] == 'Dry run has terminated prematurely\n'
            and message[2] == logging.WARNING
            and message[5] == 'timeout-test']


def test_dry_run_on_daemon(client):
    load_setup(client, 'daemontest')
    idx = len(client._signals)

    # sleep() takes no time in a dry run, only on the simulated clock
    started = time.monotonic()
    is_error, text = _call_tool('dry_run', {'code': 'maw(dm1, 3)\nsleep(60)'},
                                timeout=60)
    assert not is_error, text
    assert time.monotonic() - started < 30
    assert text.startswith('# dry_run | passed\n'), text
    estimate = int(re.search(r'estimated time: .* \((\d+) s\)', text).group(1))
    assert 60 <= estimate < 120, text
    assert re.search(r'\ndm1: \S+ to \S+ \(last 3\.0+\)', text), text

    is_error, text = _call_tool('dry_run',
                                {'code': 'printinfo(1)\nread(nodevice)'},
                                timeout=60)
    assert not is_error, text
    assert text.startswith('# dry_run | failed\n'), text
    assert 'stopped at script line 2: read(nodevice)' in text

    # nothing of an MCP dry run reaches the clients; a later script makes
    # sure all earlier messages have arrived
    client.run_and_wait("printinfo('mcp checks done')")
    names = {sig[0] for sig in client._signals[idx:]}
    assert not names & {'simmessage', 'simresult'}
    shown = [sig[1][3] for sig in client._signals[idx:] if sig[0] == 'message']
    assert 'mcp checks done\n' in shown
    assert not [line for line in shown if 'dry run' in line.lower()]


# -- create_script ------------------------------------------------------------

@pytest.fixture
def scripts(context, monkeypatch, tmp_path):
    """Write the scripts into a temporary folder instead of the experiment's
    script folder."""
    monkeypatch.setattr(mcp_tools, 'SCRIPT_FOLDER', str(tmp_path))
    context.requested_by = 'client at 10.0.0.1: tester 1.0 (unverified)'
    return tmp_path


def _script_id(text):
    return re.search(r'^id: (\S+) ', text, re.M).group(1)


def test_create_script(context, scripts, monkeypatch):
    calls = _fake_dry_run(monkeypatch, context, result=(61.0, {}))
    text = mcp_tools.create_script(context, code='maw(motor1, 5)\n',
                                   request='move motor1 to 5')
    assert text.startswith('# create_script | created, dry run passed\n')
    ident = _script_id(text)
    assert mcp_tools.SCRIPT_ID.match(ident)
    filename = scripts / (ident + '.py')
    assert 'file: %s\n' % filename in text
    assert 'the script is not started' in text
    assert 'estimated time: 1 min (61 s)' in text
    # the dry run checked the code without the header
    assert calls[0]['code'] == 'maw(motor1, 5)\n'
    content = filename.read_text(encoding='utf-8')
    header, code = content.split('\n\n', 1)
    assert code == 'maw(motor1, 5)\n'
    assert '# id: %s' % ident in header
    assert '# requested by: client at 10.0.0.1: tester 1.0 (unverified)' \
        in header
    assert '# requests: %s.md' % ident in header
    assert 'move motor1 to 5' not in content
    assert '# updated' not in header
    assert re.search(r'# dry run: passed at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d, '
                     r'estimated time 1 min \(61 s\)$', header, re.M)
    requests = scripts / (ident + '.md')
    assert 'requests: %s (' % requests in text
    assert re.fullmatch(
        r'# Requests for script %s\n\n'
        r'## [\d:\- ]+ · created · dry run passed\n'
        r'requested by: client at 10\.0\.0\.1: tester 1\.0 \(unverified\)\n\n'
        r'> move motor1 to 5\n' % ident,
        requests.read_text(encoding='utf-8'))
    assert sorted(item.name for item in scripts.iterdir()) == \
        [ident + '.md', ident + '.py']


def test_create_script_update_changes_the_same_file(context, scripts,
                                                    monkeypatch):
    _fake_dry_run(monkeypatch, context, result=(1.0, {}))
    ident = _script_id(mcp_tools.create_script(context, code='read()',
                                               request='read everything'))
    filename = scripts / (ident + '.py')
    created = re.search(r'# created: (.*)', filename.read_text()).group(1)
    text = mcp_tools.create_script(context, code='printinfo(2)',
                                   request='print 2 instead', id=ident)
    assert text.startswith('# create_script | updated, dry run passed\n')
    assert _script_id(text) == ident
    # one script, not two
    assert sorted(item.name for item in scripts.iterdir()) == \
        [ident + '.md', ident + '.py']
    content = filename.read_text()
    assert content.endswith('\n\nprintinfo(2)\n')
    assert '# created: %s' % created in content
    assert '# updated: ' in content
    # the first request stays, the change is added below it
    requests = (scripts / (ident + '.md')).read_text(encoding='utf-8')
    assert requests.count('\n## ') == 2
    assert requests.index('> read everything\n') < \
        requests.index(' · updated · dry run passed\n') < \
        requests.index('> print 2 instead\n')


def test_create_script_update_starts_missing_requests(context, scripts,
                                                      monkeypatch):
    # e.g. a script written before the requests file existed
    _fake_dry_run(monkeypatch, context, result=(1.0, {}))
    ident = _script_id(mcp_tools.create_script(context, code='read()',
                                               request='read everything'))
    (scripts / (ident + '.md')).unlink()
    mcp_tools.create_script(context, code='read()', request='again', id=ident)
    requests = (scripts / (ident + '.md')).read_text(encoding='utf-8')
    assert requests.startswith('# Requests for script %s\n' % ident)
    assert requests.count('\n## ') == 1
    assert requests.endswith('\n> again\n')


def test_create_script_written_when_the_dry_run_fails(context, scripts,
                                                     monkeypatch):
    _fake_dry_run(monkeypatch, context, [
        _message('Exception in dry run', logging.ERROR)], (-1, {}))
    text = mcp_tools.create_script(context, code='read(nodevice)',
                                   request='read a device')
    assert text.startswith('# create_script | created, dry run failed\n')
    content = (scripts / (_script_id(text) + '.py')).read_text()
    assert re.search(r'^# dry run: failed at [\d:\- ]+$', content, re.M)


def test_create_script_busy_writes_nothing(context, scripts, monkeypatch):
    monkeypatch.setattr(mcp_tools, 'DRY_RUNS', threading.Lock())
    _fake_dry_run(monkeypatch, context, result=(0, {}))
    mcp_tools.DRY_RUNS.acquire()  # pylint: disable=consider-using-with
    try:
        with pytest.raises(ToolError, match='busy'):
            mcp_tools.create_script(context, code='read()', request='read')
    finally:
        mcp_tools.DRY_RUNS.release()
    assert not list(scripts.iterdir())


def test_create_script_header_stays_a_comment(context, scripts, monkeypatch):
    # the request could otherwise end the comment and add code
    _fake_dry_run(monkeypatch, context, result=(0, {}))
    context.requested_by = 'client at x: evil\nmove(motor1, 99) (unverified)'
    text = mcp_tools.create_script(
        context, code='read()',
        request='read\nmove(motor1, 99)\r\x00\u2028stop()' + 'x' * 3000)
    content = (scripts / (_script_id(text) + '.py')).read_text()
    header = content.split('\n\n', 1)[0].split('\n')
    assert all(line.startswith('# ') for line in header), header
    assert '\x00' not in content
    compile(content, 'script', 'exec')


def test_create_script_requests_stay_a_quote(context, scripts, monkeypatch):
    # Markdown in the request cannot add headings to the requests file
    _fake_dry_run(monkeypatch, context, result=(0, {}))
    text = mcp_tools.create_script(
        context, code='read()',
        request='read\n## not a heading\n\n\x00done' + 'x' * 3000)
    requests = (scripts / (_script_id(text) + '.md')).read_text(
        encoding='utf-8')
    body = requests.split('\n\n', 2)[2]
    assert all(line == '>' or line.startswith('> ')
               for line in body.rstrip('\n').split('\n')), body
    assert '> ## not a heading\n>\n> done' in body
    assert '\x00' not in requests
    assert len(body) < mcp_tools.MAX_REQUEST + 100


@pytest.mark.parametrize('arguments, error', [
    ({'request': 'r'}, 'code is required'),
    ({'code': 'read()'}, 'request is required'),
    ({'code': 'read()', 'request': ' '}, 'request is required'),
    ({'code': 'x' * 100001, 'request': 'r'}, 'code is too long'),
    ({'code': 'read()', 'request': 'r', 'id': '../../etc/passwd'},
     'id must be an id that create_script returned'),
    ({'code': 'read()', 'request': 'r', 'id': 20261218},
     'id must be an id that create_script returned'),
    ({'code': 'read()', 'request': 'r', 'id': '20261218-153201-ab12'},
     'no script 20261218-153201-ab12 in '),
])
def test_create_script_bad_arguments(context, scripts, monkeypatch,
                                     arguments, error):
    calls = _fake_dry_run(monkeypatch, context, result=(0, {}))
    with pytest.raises(ToolError, match=re.escape(error)):
        mcp_tools.create_script(context, **arguments)
    assert not calls
    assert not list(scripts.iterdir())


def _rpc(method, params, timeout=10):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method,
                       'params': params})
    request = Request('http://%s/mcp' % daemon_addr, data=body.encode(),
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())['result']


def test_create_script_on_daemon(client):
    load_setup(client, 'daemontest')
    _rpc('initialize', {'protocolVersion': '2025-06-18',
                        'clientInfo': {'name': 'test-agent',
                                       'version': '0.1'}})
    before = client.eval('dm1.read()')
    target = 2 if before == 1 else 1
    idx = len(client._signals)
    result = _rpc('tools/call', {'name': 'create_script', 'arguments': {
        'code': 'maw(dm1, %d)' % target, 'request': 'move dm1'}}, timeout=60)
    text = result['content'][0]['text']
    assert not result['isError'], text
    assert text.startswith('# create_script | created, dry run passed\n'), text
    filename = re.search(r'^file: (.*)$', text, re.M).group(1)
    assert path.basename(path.dirname(filename)) == 'ai-generated'
    exp_scripts = client.eval('session.experiment.scriptpath')
    assert path.dirname(filename) == path.join(exp_scripts, 'ai-generated')
    with open(filename, encoding='utf-8') as fp:
        content = fp.read()
    assert '# requested by: client at 127.0.0.1: test-agent 0.1 ' \
        '(unverified)' in content
    assert content.endswith('\n\nmaw(dm1, %d)\n' % target)
    with open(filename[:-3] + '.md', encoding='utf-8') as fp:
        assert fp.read().endswith('\n> move dm1\n')

    # the script is not started and the clients get no event
    client.run_and_wait("printinfo('mcp checks done')")
    assert client.eval('dm1.read()') == before
    names = {sig[0] for sig in client._signals[idx:]}
    assert not names & {'simmessage', 'simresult'}
