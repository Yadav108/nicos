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

name = 'MCP tools test setup'
description = 'Devices for the MCP tools test'

includes = ['stdsystem', 'mcp_extra', 'mcp_history']

devices = dict(
    motor1 = device('nicos.devices.generic.VirtualMotor',
        description = 'Sample rotation',
        unit = 'deg',
        curvalue = 12.3,
        abslimits = (-180, 180),
        userlimits = (-10, 90),
    ),
    rot = device('nicos.devices.generic.DeviceAlias',
        alias = 'motor1',
    ),
    Sth = device('nicos.devices.generic.Axis',
        description = 'Sample theta',
        motor = 'motor1',
        coder = 'coder1',
        obs = [],
        precision = 0,
    ),
    coder1 = device('nicos.devices.generic.VirtualCoder',
        description = 'Sample theta encoder',
        motor = 'motor1',
    ),
    # attaches the alias, not the motor, like the demo's tas attaches sth
    Psi = device('nicos.devices.generic.Axis',
        description = 'Sample psi',
        motor = 'rot',
        coder = None,
        obs = [],
        precision = 0,
    ),
    det1 = device('nicos.devices.generic.VirtualTimer',
        description = 'Counting timer',
    ),
    hidden = device('nicos.devices.generic.VirtualMotor',
        description = 'Low-level',
        unit = 'V',
        abslimits = (0, 10),
        visibility = ('metadata',),
    ),
)

help_topics = dict(
    Alignment = '''
Sample alignment
================

Align `Sth <dev:Sth>`_ first, then use `scan <cmd:scan>`_.
See also `Cooling <topic:Cooling>`_.
''',
    Cooling = '''Cooling as the main setup describes it.''',
)
