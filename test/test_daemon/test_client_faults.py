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
"""Tests for the client's connection-fault handling (nicos.clients.base)."""

import socket

import pytest

from nicos.clients.base import ErrorResponse, NicosClient
from nicos.protocols.daemon import ProtocolError


class _RecordingClient(NicosClient):
    """A NicosClient that only records signals, without ever connecting."""

    def __init__(self):
        NicosClient.__init__(self, print)
        self.recorded = []

    def signal(self, name, *args):
        self.recorded.append((name,) + args)


@pytest.mark.parametrize('err, signal_name, message, closes', [
    (ErrorResponse('bad command'), 'error',
     'Error from daemon: bad command.', False),
    (ProtocolError('wrong frame type'), 'broken',
     'Communication error: wrong frame type.', True),
    (socket.timeout(), 'broken',
     'Connection to server timed out.', True),
    (OSError(32, 'Broken pipe'), 'broken',
     'Server connection broken: Broken pipe.', True),
    (KeyboardInterrupt(), 'broken',
     'Server communication interrupted by user.', True),
    (ValueError('unexpected'), 'broken',
     'Exception occurred: unexpected.', True),
], ids=['error-response', 'protocol-error', 'timeout', 'os-error',
       'keyboard-interrupt', 'generic-exception'])
def test_handle_error(err, signal_name, message, closes):
    client = _RecordingClient()
    client.isconnected = True

    client.handle_error(err)

    assert client.recorded[0] == (signal_name, message)
    if closes:
        # anything but a plain command error tears the connection down
        assert client.isconnected is False
        assert ('disconnected',) in client.recorded
    else:
        assert client.isconnected is True
        assert ('disconnected',) not in client.recorded


def test_disconnect_on_broken_connection(lenient_client):
    """Simulate an unexpected connection loss (daemon crash, network drop,
    ...) and check that the client notices and tears itself down, even
    though it never asked to disconnect.
    """
    client = lenient_client
    idx = len(client._signals)

    # sever the connection at the transport level, without going through
    # NicosClient.disconnect() -- this is what a real broken connection
    # looks like from the client's point of view
    client.transport.disconnect()

    for name, _data, _exc in client.iter_signals(idx, timeout=5.0):
        if name == 'disconnected':
            break
    else:
        raise AssertionError('client did not detect the broken connection')

    assert not client.isconnected
    assert any(name == 'broken' for name, _data, _exc in client._signals[idx:])
