# This file is part of Cockpit.
#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

"""libvirt on macOS, like libvirt-dbus does it, on the internal bus of the bridge.

cockpit-machines talks to libvirt through libvirt-dbus, which needs a D-Bus
daemon: there is none on macOS.  This exports the parts of the libvirt-dbus
API that cockpit-machines uses for qemu:///session, the libvirt of the user,
from virsh(1): the connection, its domains, networks and storage pools, and
their lifecycle events.

Like libvirt-dbus, GetAll and Domain.GetStats return each value in a variant
in a variant; cockpit-machines expects that.
"""

import asyncio
import logging
import os
import re
import socket
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from cockpit._vendor.systemd_ctypes import bus, introspection
from cockpit._vendor.systemd_ctypes.bustypes import Variant

logger = logging.getLogger(__name__)

URI = 'qemu:///session'
ROOT = '/org/libvirt/QEMU'

# virDomainState and the lifecycle events, as virsh writes them
DOMAIN_STATES = ['no state', 'running', 'blocked', 'paused', 'in shutdown', 'shut off', 'crashed', 'pmsuspended']
DOMAIN_EVENTS = ['Defined', 'Undefined', 'Started', 'Suspended', 'Resumed', 'Stopped', 'Shutdown', 'PMSuspended',
                 'Crashed']
NETWORK_EVENTS = ['Defined', 'Undefined', 'Started', 'Stopped']
POOL_EVENTS = ['Defined', 'Undefined', 'Started', 'Stopped', 'Created', 'Deleted']

# virDomainXMLFlags
XML_SECURE, XML_INACTIVE = 1, 2


class LibvirtError(bus.BusError):
    def __init__(self, message: str) -> None:
        super().__init__('org.libvirt.Error', message)


async def virsh(*args: str, stdin: Optional[str] = None) -> str:
    process = await asyncio.create_subprocess_exec(
        'virsh', '-q', '-c', URI, *args, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={**os.environ, 'LC_ALL': 'C'})
    stdout, stderr = await process.communicate(stdin.encode() if stdin is not None else None)
    if process.returncode != 0:
        message = stderr.decode(errors='replace').strip()
        raise LibvirtError(re.sub(r'^error: ', '', message, flags=re.M) or f'virsh {args[0]} failed')
    return stdout.decode(errors='replace')


async def virsh_with_file(command: str, xml: str, *args: str) -> str:
    """virsh commands that take XML want it in a file"""
    with tempfile.NamedTemporaryFile('w', suffix='.xml') as file:
        file.write(xml)
        file.flush()
        return await virsh(command, *args, file.name)


def encode_uuid(uuid: str) -> str:
    """libvirt-dbus's object path element for a UUID"""
    return '_' + uuid.replace('-', '_')


def parse_fields(text: str) -> Dict[str, str]:
    """'Name:   test' lines, like dominfo prints them"""
    return {key.strip(): value.strip() for key, _, value in (line.partition(':') for line in text.splitlines())
            if value}


def version_number(text: str) -> int:
    major, minor, micro = [*map(int, re.findall(r'\d+', text)), 0, 0, 0][:3]
    return major * 1000000 + minor * 1000 + micro


def double_variants(props: Dict[str, Tuple[str, Any]]) -> Dict[str, Variant]:
    """libvirt-dbus wraps the values of GetAll and GetStats in a variant twice"""
    return {name: Variant(Variant(value, signature), 'v') for name, (signature, value) in props.items()}


class Properties(bus.Interface, interface='org.freedesktop.DBus.Properties'):
    """Like libvirt-dbus: GetAll returns a variant in a variant"""
    properties_changed = bus.Interface.Signal('s', 'a{sv}', 'as')

    def props(self, interface: str) -> Dict[str, Tuple[str, Any]]:
        raise NotImplementedError

    @bus.Interface.Method(['v'], ['s', 's'])
    def get(self, interface: str, name: str) -> Variant:
        props = self.props(interface)
        if name not in props:
            raise bus.BusError('org.freedesktop.DBus.Error.UnknownProperty', f'No property {name}')
        signature, value = props[name]
        return Variant(value, signature)

    @bus.Interface.Method(['a{sv}'], ['s'])
    def get_all(self, interface: str) -> Dict[str, Variant]:
        return double_variants(self.props(interface))


class LibvirtObject(bus.org_freedesktop_DBus_Introspectable, bus.org_freedesktop_DBus_Peer, Properties,
                    bus.BaseObject, bus.Interface):
    """bus.Object, with the Properties of libvirt-dbus"""
    message_received = bus.Object.message_received
    info: Dict[str, str]

    async def update(self) -> None:
        raise NotImplementedError


class Domain(LibvirtObject, interface='org.libvirt.Domain'):
    def __init__(self, connect: 'Connect', uuid: str) -> None:
        self.connect = connect
        self.uuid = uuid
        self.info: Dict[str, str] = {}

    def props(self, interface: str) -> Dict[str, Tuple[str, Any]]:
        info = self.info
        return {
            'Name': ('s', info.get('Name', '')),
            'UUID': ('s', self.uuid),
            'Id': ('u', int(info['Id']) if info.get('Id', '-').isdigit() else 0xffffffff),
            'Active': ('b', info.get('State') not in ('shut off', None)),
            'Persistent': ('b', info.get('Persistent') == 'yes'),
            'Autostart': ('b', info.get('Autostart') == 'enable'),
            'OSType': ('s', info.get('OS Type', 'hvm')),
            'SchedulerType': ('(si)', ('', 0)),
            'Updated': ('b', False),
        }

    async def update(self) -> None:
        self.info = parse_fields(await virsh('dominfo', self.uuid))

    async def act(self, *args: str) -> None:
        await virsh(*args, self.uuid)
        await self.connect.refresh()

    @bus.Interface.Method(['s'], ['u'], name='GetXMLDesc')
    async def get_xml_desc(self, flags: int) -> str:
        return await virsh('dumpxml', *(['--inactive'] if flags & XML_INACTIVE else []),
                           *(['--security-info'] if flags & XML_SECURE else []), self.uuid)

    @bus.Interface.Method(['(ii)'], ['u'])
    async def get_state(self, _flags: int) -> Tuple[int, int]:
        state = (await virsh('domstate', self.uuid)).strip()
        return (DOMAIN_STATES.index(state) if state in DOMAIN_STATES else 0, 0)

    @bus.Interface.Method(['a{sv}'], ['u', 'u'])
    async def get_stats(self, _stats: int, _flags: int) -> Dict[str, Variant]:
        stats: Dict[str, Tuple[str, Any]] = {}
        output = await virsh('domstats', '--state', '--balloon', '--vcpu', '--block', self.uuid)
        for key, _, value in (line.strip().partition('=') for line in output.splitlines()):
            if key and value:
                stats[key] = ('t', int(value)) if value.isdigit() else ('s', value)
        return double_variants(stats)

    @bus.Interface.Method([], ['u'])
    async def create(self, _flags: int) -> None:
        await self.act('start')

    @bus.Interface.Method([], ['u'])
    async def shutdown(self, _flags: int) -> None:
        await self.act('shutdown')

    @bus.Interface.Method([], ['u'])
    async def destroy(self, _flags: int) -> None:
        await self.act('destroy')

    @bus.Interface.Method([], ['u'])
    async def reboot(self, _flags: int) -> None:
        await self.act('reboot')

    @bus.Interface.Method([], ['u'])
    async def reset(self, _flags: int) -> None:
        await self.act('reset')

    @bus.Interface.Method()
    async def suspend(self) -> None:
        await self.act('suspend')

    @bus.Interface.Method()
    async def resume(self) -> None:
        await self.act('resume')

    @bus.Interface.Method([], ['u'], name='InjectNMI')
    async def inject_nmi(self, _flags: int) -> None:
        await self.act('inject-nmi')

    @bus.Interface.Method([], ['u'])
    async def undefine(self, _flags: int) -> None:
        await self.act('undefine', '--nvram')

    @bus.Interface.Method([], ['s', 'u'])
    async def rename(self, name: str, _flags: int) -> None:
        await virsh('domrename', self.uuid, name)
        await self.connect.refresh()

    @bus.Interface.Method([], ['t', 'u'])
    async def set_memory(self, memory: int, _flags: int) -> None:
        await virsh('setmem', self.uuid, f'{memory}KiB', '--config')

    @bus.Interface.Method(['a(ssa(isu))'], ['u', 'u'])
    async def interface_addresses(self, source: int, _flags: int) -> List[Any]:
        sources = ['lease', 'agent', 'arp']
        output = await virsh('domifaddr', '--source', sources[source] if source < 3 else 'lease', self.uuid)
        interfaces: Dict[str, Tuple[str, str, List[Any]]] = {}
        name = mac = ''
        for line in output.splitlines():
            fields = line.split()
            if len(fields) == 4:
                name, mac = fields[0], fields[1]
            if len(fields) >= 3 and '/' in fields[-1]:
                address, _, prefix = fields[-1].partition('/')
                kind = 1 if fields[-2] == 'ipv6' else 0
                interfaces.setdefault(name, (name, mac, []))[2].append((kind, address, int(prefix)))
        return list(interfaces.values())

    @bus.Interface.Method([], ['s', 'u'])
    async def update_device(self, xml: str, _flags: int) -> None:
        await virsh_with_file('update-device', xml, self.uuid, '--config')

    @bus.Interface.Method([], ['s', 'u'])
    async def detach_device(self, xml: str, _flags: int) -> None:
        await virsh_with_file('detach-device', xml, self.uuid, '--config')

    @bus.Interface.Method(['ao'], ['u'])
    @staticmethod
    def list_domain_snapshots(_flags: int) -> List[str]:
        return []  # not yet


def simple_class(kind: str, interface: str) -> type:
    """A network or storage pool: what virsh says about it, and its XML.
    Each needs its own class body: the members belong to its interface."""

    class Simple(LibvirtObject, interface=interface):
        def __init__(self, connect: 'Connect', uuid: str) -> None:
            self.connect = connect
            self.uuid = uuid
            self.info = {}

        def props(self, _interface: str) -> Dict[str, Tuple[str, Any]]:
            info = self.info
            props = {
                'Name': ('s', info.get('Name', '')),
                'UUID': ('s', self.uuid),
                'Active': ('b', info.get('Active', info.get('State')) in ('yes', 'running')),
                'Persistent': ('b', info.get('Persistent') == 'yes'),
                'Autostart': ('b', info.get('Autostart') == 'yes'),
            }
            if kind == 'net':
                props['BridgeName'] = ('s', info.get('Bridge', ''))
            return props

        async def update(self) -> None:
            self.info = parse_fields(await virsh(f'{kind}-info', self.uuid))

        async def act(self, command: str) -> None:
            await virsh(f'{kind}-{command}', self.uuid)
            await self.connect.refresh()

        @bus.Interface.Method(['s'], ['u'], name='GetXMLDesc')
        async def get_xml_desc(self, flags: int) -> str:
            return await virsh(f'{kind}-dumpxml', *(['--inactive'] if flags else []), self.uuid)

        @bus.Interface.Method()
        async def destroy(self) -> None:
            await self.act('destroy')

        @bus.Interface.Method()
        async def undefine(self) -> None:
            await self.act('undefine')

        if kind == 'net':
            @bus.Interface.Method()
            async def create(self) -> None:
                await self.act('start')
        else:
            @bus.Interface.Method([], ['u'])
            async def create(self, _flags: int) -> None:
                await self.act('start')

            @bus.Interface.Method([], ['u'])
            async def refresh(self, _flags: int) -> None:
                await virsh('pool-refresh', self.uuid)

            @bus.Interface.Method(['ao'], ['u'])
            @staticmethod
            def list_storage_volumes(_flags: int) -> List[str]:
                return []  # not yet

    return Simple


Network = simple_class('net', 'org.libvirt.Network')
StoragePool = simple_class('pool', 'org.libvirt.StoragePool')


class Connect(LibvirtObject, interface='org.libvirt.Connect'):
    domain_event = bus.Interface.Signal('o', 'i', 'i')
    network_event = bus.Interface.Signal('o', 'i')
    storage_pool_event = bus.Interface.Signal('o', 'i', 'i')

    def __init__(self, add_object: Callable[[str, bus.BaseObject], Any]) -> None:
        self.add_object = add_object
        self.objects: Dict[str, Tuple[LibvirtObject, Any]] = {}
        self.versions: Dict[str, int] = {}
        self.lock = asyncio.Lock()
        self.events: Optional[asyncio.Task[None]] = None

    def props(self, interface: str) -> Dict[str, Tuple[str, Any]]:
        if not self.versions:
            # first thing that cockpit-machines asks: no time to wait for an async virsh
            output = subprocess.run(['virsh', '-c', URI, 'version'], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, check=False, timeout=30).stdout
            lib = re.search(r'Using library: libvirt ([\d.]+)', output)
            hv = re.search(r'Running hypervisor: \S+ ([\d.]+)', output)
            self.versions = {'lib': version_number(lib[1]) if lib else 0,
                             'hv': version_number(hv[1]) if hv else 0}
        return {
            'Encrypted': ('b', False), 'Secure': ('b', True), 'Hostname': ('s', socket.gethostname()),
            'LibVersion': ('t', self.versions.get('lib', 0)), 'Version': ('t', self.versions.get('hv', 0)),
        }

    def paths(self, kind: str) -> List[str]:
        return [path for path in self.objects if path.startswith(f'{ROOT}/{kind}/')]

    async def refresh(self) -> None:
        """Look again at all domains, networks and pools of the connection"""
        async with self.lock:
            found: Dict[str, Tuple[type, str]] = {}
            for kind, cls, command in (('domain', Domain, 'list'), ('network', Network, 'net-list'),
                                       ('storagepool', StoragePool, 'pool-list')):
                for uuid in (await virsh(command, '--all', '--uuid')).split():
                    found[f'{ROOT}/{kind}/{encode_uuid(uuid)}'] = (cls, uuid)

            for path in list(self.objects):
                if path not in found:
                    self.objects.pop(path)[1].cancel()
            for path, (cls, uuid) in found.items():
                if path not in self.objects:
                    obj = cls(self, uuid)
                    self.objects[path] = (obj, self.add_object(path, obj))
                obj = self.objects[path][0]
                try:
                    await obj.update()  # type: ignore[attr-defined]
                except LibvirtError as exc:
                    logger.debug('%s: %s', path, exc)

        if self.events is None:
            self.events = asyncio.get_running_loop().create_task(self.watch_events())

    async def watch_events(self) -> None:
        """Forward the events of libvirt.  The shell stops virsh when the
        bridge goes away and closes its stdin; nothing else would."""
        script = f'virsh -q -c {URI} event --all --loop & pid=$!; cat >/dev/null; kill $pid'
        process = await asyncio.create_subprocess_exec('sh', '-c', script, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.DEVNULL)
        assert process.stdout is not None
        while line := (await process.stdout.readline()).decode(errors='replace'):
            # event 'lifecycle' for domain 'test': Started Booted
            match = re.match(r"event '(\S+)' for (domain|network|storage pool) '(.*)': (\w+)", line)
            if not match:
                continue
            what, kind, name, event = match.groups()
            await self.refresh()
            path = next((p for p, (obj, _slot) in self.objects.items()
                         if getattr(obj, 'info', {}).get('Name') == name), None)
            if path is None and kind == 'domain':
                continue
            if kind == 'domain' and what == 'lifecycle' and event in DOMAIN_EVENTS and path:
                self.domain_event(path, DOMAIN_EVENTS.index(event), 0)
            elif kind == 'network' and event in NETWORK_EVENTS and path:
                self.network_event(path, NETWORK_EVENTS.index(event))
            elif kind == 'storage pool' and event in POOL_EVENTS and path:
                self.storage_pool_event(path, POOL_EVENTS.index(event), 0)

    def lookup(self, kind: str, name: str) -> str:
        for path in self.paths(kind):
            if self.objects[path][0].info.get('Name') == name:  # type: ignore[attr-defined]
                return path
        raise LibvirtError(f'no {kind} with matching name {name!r}')

    @bus.Interface.Method(['ao'], ['u'])
    async def list_domains(self, _flags: int) -> List[str]:
        await self.refresh()
        return self.paths('domain')

    @bus.Interface.Method(['ao'], ['u'])
    async def list_networks(self, _flags: int) -> List[str]:
        await self.refresh()
        return self.paths('network')

    @bus.Interface.Method(['ao'], ['u'])
    async def list_storage_pools(self, _flags: int) -> List[str]:
        await self.refresh()
        return self.paths('storagepool')

    @bus.Interface.Method(['ao'], ['u'])
    @staticmethod
    def list_node_devices(_flags: int) -> List[str]:
        return []  # the session of a user has no node devices

    @bus.Interface.Method(['o'], ['s'])
    async def domain_lookup_by_name(self, name: str) -> str:
        await self.refresh()
        return self.lookup('domain', name)

    @bus.Interface.Method(['o'], ['s'])
    async def network_lookup_by_name(self, name: str) -> str:
        await self.refresh()
        return self.lookup('network', name)

    @bus.Interface.Method(['o'], ['s'])
    async def storage_pool_lookup_by_name(self, name: str) -> str:
        await self.refresh()
        return self.lookup('storagepool', name)

    @bus.Interface.Method(['o'], ['s'], name='DomainDefineXML')
    async def domain_define_xml(self, xml: str) -> str:
        await virsh_with_file('define', xml)
        await self.refresh()
        return self.lookup('domain', ElementTree.fromstring(xml).findtext('name', ''))

    @bus.Interface.Method(['s'])
    @staticmethod
    async def get_capabilities() -> str:
        return await virsh('capabilities')

    @bus.Interface.Method(['s'], ['s', 's', 's', 's', 'u'])
    @staticmethod
    async def get_domain_capabilities(emulator: str, arch: str, machine: str, virttype: str, _flags: int) -> str:
        args = [f'--{key}={value}' for key, value in (('emulatorbin', emulator), ('arch', arch),
                                                          ('machine', machine), ('virttype', virttype)) if value]
        return await virsh('domcapabilities', *args)

    @bus.Interface.Method(['a{st}'], ['i', 'u'])
    @staticmethod
    async def node_get_memory_stats(_cell: int, _flags: int) -> Dict[str, int]:
        # libvirt can't tell on macOS; cockpit-machines wants the total, in KiB
        memsize = await asyncio.create_subprocess_exec('sysctl', '-n', 'hw.memsize', stdout=asyncio.subprocess.PIPE)
        stdout, _ = await memsize.communicate()
        return {'total': int(stdout or 0) // 1024}


def export(add_object: Callable[[str, bus.BaseObject], Any]) -> List[Any]:
    """Export libvirt of the user on a bus"""
    return [add_object(ROOT, Connect(add_object))]


__all__ = ['export', 'introspection']
