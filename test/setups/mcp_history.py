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
#   Aryan Yadav <a.yadav@fz-juelich.de>
#
# *****************************************************************************

name = 'MCP tools test setup: history'
description = 'Devices for the MCP history tests, one per test'

# The cache keeps the history of the whole test run: with a device of its
# own, no history test sees the points of another.  They are hidden from the
# user device list, so the other tests do not see them either.
_number = dict(unit = 'K', abslimits = (-1000, 1000), visibility = ())
_text = dict(states = ['open', 'closed'], visibility = ())

devices = dict(
    T_numbers = device('nicos.devices.generic.ManualMove', **_number),
    T_raw = device('nicos.devices.generic.ManualMove', **_number),
    T_status = device('nicos.devices.generic.ManualMove', **_number),
    T_restart = device('nicos.devices.generic.ManualMove', **_number),
    T_mean = device('nicos.devices.generic.ManualMove', **_number),
    T_unchanged = device('nicos.devices.generic.ManualMove', **_number),
    T_paging = device('nicos.devices.generic.ManualMove', **_number),
    T_relative = device('nicos.devices.generic.ManualMove', **_number),
    T_empty = device('nicos.devices.generic.ManualMove', **_number),
    T_aliased = device('nicos.devices.generic.ManualMove', **_number),
    T_alias = device('nicos.devices.generic.DeviceAlias',
        alias = 'T_aliased',
        visibility = (),
    ),
    sw_raw = device('nicos.devices.generic.ManualSwitch', **_text),
    sw_text = device('nicos.devices.generic.ManualSwitch', **_text),
    sw_repeated = device('nicos.devices.generic.ManualSwitch', **_text),
    sw_first = device('nicos.devices.generic.ManualSwitch', **_text),
    sw_newest = device('nicos.devices.generic.ManualSwitch', **_text),
)
