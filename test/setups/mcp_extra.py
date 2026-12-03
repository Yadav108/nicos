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

name = 'MCP tools test setup: a second loaded setup'
description = 'second setup for the MCP tools tests'

devices = dict(
    temp1 = device('nicos.devices.generic.VirtualTemperature',
        description = 'Sample temperature',
        unit = 'K',
        curvalue = 4.2,
        jitter = 0,
        abslimits = (0, 300),
    ),
    shutter = device('nicos.devices.generic.ManualSwitch',
        description = 'Shutter',
        states = ['open', 'closed'],
    ),
)

# the same topic name as in mcp: both are shown
help_topics = dict(
    Cooling = '''Cool down with temp1.''',
)
