#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
from typing import List, Tuple

import pytest

from cockpit import libvirt_macos as lv
from cockpit._vendor.systemd_ctypes import bus

UUID = '2cc59ca0-d9ee-4d45-bd28-8eb4d00a70dd'
PATH = f'{lv.ROOT}/domain/_2cc59ca0_d9ee_4d45_bd28_8eb4d00a70dd'

# what virsh says about a machine that runs
OUTPUTS = {
    'list': UUID,
    'net-list': '',
    'pool-list': '',
    'dominfo': 'Id:             2\nName:           test\nUUID:           ' + UUID + '\nOS Type:        hvm\n'
               'State:          running\nPersistent:     yes\nAutostart:      disable\n',
    'domstate': 'running\n',
    'domstats': "Domain: 'test'\n  state.state=1\n  balloon.current=131072\n  vcpu.current=1\n  vcpu.0.time=42\n",
    'dumpxml': '<domain><name>test</name></domain>',
}


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, ...]]:
    commands: List[Tuple[str, ...]] = []

    async def virsh(*args: str, stdin: object = None) -> str:
        await asyncio.sleep(0)
        commands.append(args)
        return OUTPUTS.get(args[0], '')

    async def no_events(self: lv.Connect) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(lv, 'virsh', virsh)
    monkeypatch.setattr(lv.Connect, 'watch_events', no_events)
    monkeypatch.setattr(lv.Connect, 'props', lambda self, iface: {'LibVersion': ('t', 12009000)})
    return commands


def test_domains(ran: List[Tuple[str, ...]]) -> None:
    async def run() -> None:
        client, server = bus.Bus.new_pair()
        slots = lv.export(server.add_object)

        async def call(path: str, iface: str, method: str, signature: str = '', *args: object) -> Tuple[object, ...]:
            return await client.call_method_async(None, path, iface, method, signature, *args)

        assert await call(lv.ROOT, 'org.libvirt.Connect', 'ListDomains', 'u', 0) == ([PATH],)
        assert await call(lv.ROOT, 'org.libvirt.Connect', 'DomainLookupByName', 's', 'test') == (PATH,)

        # like libvirt-dbus, GetAll and GetStats return a variant in a variant
        props, = await call(PATH, 'org.freedesktop.DBus.Properties', 'GetAll', 's', 'org.libvirt.Domain')
        assert props['Name'].type.typestring == 'v'
        assert props['Name'].value.value == 'test'
        assert props['Active'].value.value is True
        assert props['Id'].value.value == 2
        assert props['Autostart'].value.value is False
        name, = await call(PATH, 'org.freedesktop.DBus.Properties', 'Get', 'ss', 'org.libvirt.Domain', 'Name')
        assert name.value == 'test'

        assert await call(PATH, 'org.libvirt.Domain', 'GetState', 'u', 0) == ((1, 0),)
        stats, = await call(PATH, 'org.libvirt.Domain', 'GetStats', 'uu', 0, 0)
        assert stats['vcpu.0.time'].value.value == 42
        assert 'Domain' not in stats
        assert await call(PATH, 'org.libvirt.Domain', 'GetXMLDesc', 'u', 2) == (OUTPUTS['dumpxml'],)

        await call(PATH, 'org.libvirt.Domain', 'Shutdown', 'u', 0)
        assert ('shutdown', UUID) in ran
        assert ('dumpxml', '--inactive', UUID) in ran

        del slots

    asyncio.run(run())
