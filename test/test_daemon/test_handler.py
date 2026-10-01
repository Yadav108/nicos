# *****************************************************************************
# NICOS, the Networked Instrument Control System of the MLZ
# Copyright (c) 2009-present by the NICOS contributors (see AUTHORS)
#
# This program is free software; you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation; either version 2 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE.  See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along with
# this program; if not, write to the Free Software Foundation, Inc.,
# 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA
#
# Module authors:
#   Georg Brandl <g.brandl@fz-juelich.de>
#
# *****************************************************************************
"""Unit tests for the `@command` wrapper mechanics of the daemon's
connection handler (nicos.services.daemon.handler), independent of any
real connection or authentication.
"""

from unittest.mock import Mock

import pytest

from nicos.protocols.daemon import STATUS_IDLE, STATUS_RUNNING, \
    CloseConnection
from nicos.services.daemon.handler import command, command_wrappers


class FakeController:
    def __init__(self, status):
        self.status = status


class FakeHandler:
    """Minimal stand-in for ConnectionHandler, providing just what the
    `@command` wrapper touches."""

    def __init__(self, control_ok=True, status=STATUS_IDLE):
        self.replies = []
        self.controller = FakeController(status)
        self.log = Mock()
        self._control_ok = control_ok

    def send_error_reply(self, reason):
        self.replies.append(reason)

    def check_control(self):
        return self._control_ok


def test_wrong_number_of_arguments():
    calls = []

    @command(name='__test_argcount__')
    def dummy(self, a, b=1):
        calls.append((a, b))

    wrapper = command_wrappers['__test_argcount__']
    handler = FakeHandler()

    wrapper(handler, ())  # too few
    wrapper(handler, (1, 2, 3))  # too many
    assert handler.replies == ['invalid number of arguments'] * 2
    assert not calls

    wrapper(handler, (5,))  # within range, uses default for b
    assert calls == [(5, 1)]


def test_needcontrol_denies_without_control():
    calls = []

    @command(needcontrol=True, name='__test_needcontrol_denied__')
    def dummy(self):
        calls.append(True)

    handler = FakeHandler(control_ok=False)
    command_wrappers['__test_needcontrol_denied__'](handler, ())

    assert handler.replies == ['you do not have control of the session']
    assert not calls


def test_needcontrol_allows_with_control():
    calls = []

    @command(needcontrol=True, name='__test_needcontrol_allowed__')
    def dummy(self):
        calls.append(True)

    handler = FakeHandler(control_ok=True)
    command_wrappers['__test_needcontrol_allowed__'](handler, ())

    assert not handler.replies
    assert calls == [True]


def test_needscript_true_denied_while_idle():
    calls = []

    @command(needscript=True, name='__test_needscript_true__')
    def dummy(self):
        calls.append(True)

    handler = FakeHandler(status=STATUS_IDLE)
    command_wrappers['__test_needscript_true__'](handler, ())

    assert handler.replies == ['no script is running']
    assert not calls


def test_needscript_false_denied_while_running():
    calls = []

    @command(needscript=False, name='__test_needscript_false__')
    def dummy(self):
        calls.append(True)

    handler = FakeHandler(status=STATUS_RUNNING)
    command_wrappers['__test_needscript_false__'](handler, ())

    assert handler.replies == ['a script is running']
    assert not calls


def test_exception_in_command_is_caught_and_replied():
    @command(name='__test_exception__')
    def dummy(self):
        raise ValueError('boom')

    handler = FakeHandler()
    command_wrappers['__test_exception__'](handler, ())

    assert handler.replies == ['exception occurred executing command']
    handler.log.exception.assert_called_once()


def test_close_connection_is_not_swallowed():
    @command(name='__test_closeconnection__')
    def dummy(self):
        raise CloseConnection

    handler = FakeHandler()
    with pytest.raises(CloseConnection):
        command_wrappers['__test_closeconnection__'](handler, ())

    assert not handler.replies
