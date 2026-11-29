# This file is part of Cockpit.
#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

"""The disks of macOS, as UDisks2 objects on the internal bus of the bridge.

macOS has no UDisks2.  This exports the parts of its D-Bus API that the
storage page reads, from diskutil(8):

  physical disk           Drive, and the Block of the whole disk
  partition               Block with Partition
  APFS volume             Block with Filesystem, and APFS.Volume: the
                          container it lives in, which is a partition

The synthesized disks of APFS containers are not exported: the storage page
shows the volumes of a container below the partition that holds it.  Only
reads.
"""

import asyncio
import logging
import os
import plistlib
import re
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

from cockpit._vendor.systemd_ctypes import bus
from cockpit._vendor.systemd_ctypes.bustypes import Variant

logger = logging.getLogger(__name__)

PREFIX = '/org/freedesktop/UDisks2'
REFRESH_INTERVAL = 30  # seconds, while someone watches

# GPT partition types, by the name diskutil gives them
GPT_TYPES = {
    'Apple_APFS': '7c3457ef-0000-11aa-aa11-00306543ecac',
    'Apple_APFS_ISC': '69646961-6700-11aa-aa11-00306543ecac',
    'Apple_APFS_Recovery': '52637672-7900-11aa-aa11-00306543ecac',
    'Apple_HFS': '48465300-0000-11aa-aa11-00306543ecac',
    'Apple_Boot': '426f6f74-0000-11aa-aa11-00306543ecac',
    'EFI': 'c12a7328-f81f-11d2-ba4b-00a0c93ec93b',
    'Microsoft Basic Data': 'ebd0a0a2-b9e5-4433-87c0-68b6b72699c7',
    'Linux Filesystem': '0fc63daf-8483-4772-8e79-3d69d8477de4',
}

# MBR partition types
DOS_TYPES = {'DOS_FAT_32': '0x0c', 'DOS_FAT_16': '0x06', 'Windows_NTFS': '0x07', 'Linux': '0x83'}

# filesystem types, like blkid calls them
FS_TYPES = {'apfs': 'apfs', 'hfs': 'hfsplus', 'msdos': 'vfat', 'exfat': 'exfat', 'ntfs': 'ntfs'}


def diskutil(*args: str) -> Dict[str, Any]:
    try:
        output = subprocess.run(['diskutil', *args, ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=False, timeout=20).stdout
        return plistlib.loads(output) if output else {}
    except (subprocess.TimeoutExpired, plistlib.InvalidFileException, ValueError, OSError) as exc:
        logger.debug('diskutil %s failed: %s', args, exc)
        return {}


def object_name(text: str) -> str:
    """Something that can be part of a D-Bus object path"""
    return re.sub(r'[^A-Za-z0-9_]', '_', text) or '_'


def block_path(disk: str) -> str:
    return f'{PREFIX}/block_devices/{object_name(disk)}'


def device_number(disk: str) -> int:
    try:
        return os.stat(f'/dev/{disk}').st_rdev
    except OSError:
        return 0


def scan() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """All objects, as {path: {interface: {property: value}}}, without signatures"""
    listing = diskutil('list', '-plist')
    objects: Dict[str, Dict[str, Dict[str, Any]]] = {}

    # the partitions that hold APFS containers: container → physical store
    stores = {}
    for disk in listing.get('AllDisksAndPartitions', []):
        for store in disk.get('APFSPhysicalStores', []):
            stores[disk['DeviceIdentifier']] = store['DeviceIdentifier']

    def block(disk: str, size: int, drive: str, **props: Any) -> Dict[str, Any]:
        device = f'/dev/{disk}'.encode() + b'\0'
        return {
            'Device': device, 'PreferredDevice': device, 'Symlinks': [], 'DeviceNumber': device_number(disk),
            'Id': '', 'Size': size, 'ReadOnly': False, 'Drive': drive,
            'MDRaid': '/', 'MDRaidMember': '/', 'CryptoBackingDevice': '/',
            'IdUsage': '', 'IdType': '', 'IdVersion': '', 'IdLabel': '', 'IdUUID': '',
            'Configuration': [], 'HintPartitionable': False, 'HintSystem': True, 'HintIgnore': False,
            'HintAuto': False, 'HintName': '', 'HintIconName': '', 'HintSymbolicIconName': '',
            'UserspaceMountOptions': [], **props,
        }

    def filesystem(mount_point: Optional[str], size: int) -> Dict[str, Any]:
        return {'MountPoints': [mount_point.encode() + b'\0'] if mount_point else [], 'Size': size}

    infos: Dict[str, Dict[str, Any]] = {}

    def disk_info(name: str) -> Dict[str, Any]:
        if name not in infos:
            infos[name] = diskutil('info', '-plist', name)
        return infos[name]

    def fstab(mount_point: Optional[str], uuid: str, fstype: str, *, internal: bool) -> List[Any]:
        """macOS mounts its volumes by itself; the storage page knows that
        as a mount point in /etc/fstab, so it gets one.  Booting doesn't
        need the ones on external disks."""
        if not mount_point:
            return []
        opts = 'defaults' if internal else 'nofail'
        entry = {'fsname': f'UUID={uuid}', 'dir': mount_point, 'type': fstype, 'opts': opts}
        return [('fstab', {**{key: Variant(value.encode() + b'\0', 'ay') for key, value in entry.items()},
                           'freq': Variant(0, 'i'), 'passno': Variant(0, 'i')})]

    for disk in listing.get('AllDisksAndPartitions', []):
        name = disk['DeviceIdentifier']
        if disk.get('Content') == 'Apple_APFS_Container':
            # the volumes of an APFS container
            container = block_path(stores[name]) if name in stores else '/'
            store_disk = re.sub(r's\d+$', '', stores.get(name, name))
            internal = bool(disk_info(store_disk).get('Internal'))
            for volume in disk.get('APFSVolumes', []):
                vol = volume['DeviceIdentifier']
                # the volumes of a container have no size of their own: they share its space
                objects[block_path(vol)] = {
                    'Block': block(vol, volume.get('CapacityInUse', 0), '/',
                                   IdUsage='filesystem', IdType='apfs', IdLabel=volume.get('VolumeName', ''),
                                   IdUUID=volume.get('VolumeUUID', ''), HintName=volume.get('VolumeName', ''),
                                   HintIgnore=True, HintSystem=internal,
                                   Configuration=fstab(volume.get('MountPoint'), volume.get('VolumeUUID', ''),
                                                       'apfs', internal=internal)),
                    'Filesystem': filesystem(volume.get('MountPoint'), volume.get('Size', 0)),
                    'APFS.Volume': {'Container': container, 'Name': volume.get('VolumeName', ''),
                                    'OSInternal': bool(volume.get('OSInternal')),
                                    # the sealed snapshot of the system volume, like disk3s1s1
                                    'Snapshot': re.fullmatch(r'disk\d+s\d+s\d+', vol) is not None,
                                    'CapacityInUse': volume.get('CapacityInUse', 0)},
                }
            continue

        info = disk_info(name)
        drive_id = object_name(f"{info.get('MediaName', '')}-{name}")
        drive = f'{PREFIX}/drives/{drive_id}'
        removable = bool(info.get('RemovableMedia') or info.get('Removable'))
        objects[drive] = {'Drive': {
            'Vendor': '', 'Model': info.get('MediaName', ''), 'Revision': '', 'Serial': '', 'WWN': '',
            'Id': drive_id, 'Configuration': {}, 'Media': '', 'MediaCompatibility': [],
            'MediaRemovable': removable, 'MediaAvailable': True, 'MediaChangeDetected': True,
            'Size': disk.get('Size', 0), 'TimeDetected': 0, 'TimeMediaDetected': 0,
            'Optical': False, 'OpticalBlank': False, 'OpticalNumTracks': 0, 'OpticalNumAudioTracks': 0,
            'OpticalNumDataTracks': 0, 'OpticalNumSessions': 0,
            'RotationRate': 0 if info.get('SolidState') else -1,
            'ConnectionBus': 'usb' if info.get('BusProtocol') == 'USB' else '',
            'Seat': 'seat0', 'Removable': removable, 'Ejectable': bool(info.get('Ejectable')),
            # "diskutil eject" unmounts and lets go of a disk, so that it can be unplugged
            'SortKey': name, 'CanPowerOff': bool(info.get('Ejectable')) and not info.get('Internal'), 'SiblingId': '',
        }}

        scheme = disk.get('Content', '')
        whole = block_path(name)
        partitions = []
        for number, part in enumerate(disk.get('Partitions', []), start=1):
            pname = part['DeviceIdentifier']
            path = block_path(pname)
            partitions.append(path)
            pinfo = diskutil('info', '-plist', pname)
            content = part.get('Content', '')
            fstype = FS_TYPES.get(pinfo.get('FilesystemType', ''), pinfo.get('FilesystemType', ''))
            props: Dict[str, Any] = {'HintName': part.get('VolumeName', ''), 'HintSystem': not removable}
            if content == 'Apple_APFS' or pname in stores.values():
                props.update(IdUsage='other', IdType='apfs_container')
            elif fstype:
                props.update(IdUsage='filesystem', IdType=fstype, IdLabel=part.get('VolumeName', ''),
                             IdUUID=part.get('VolumeUUID', ''),
                             Configuration=fstab(part.get('MountPoint'), part.get('VolumeUUID', ''),
                                                 pinfo.get('FilesystemType', fstype),
                                                 internal=bool(info.get('Internal'))))
            objects[path] = {
                'Block': block(pname, part.get('Size', 0), drive, **props),
                'Partition': {
                    'Number': number,
                    'Type': (DOS_TYPES if scheme == 'FDisk_partition_scheme' else GPT_TYPES).get(content, content),
                    'Flags': 0, 'Offset': pinfo.get('PartitionMapPartitionOffset', 0), 'Size': part.get('Size', 0),
                    'Name': part.get('VolumeName', ''), 'UUID': part.get('DiskUUID', ''), 'Table': whole,
                    'IsContainer': False, 'IsContained': False,
                },
            }
            if fstype and fstype != 'apfs':
                objects[path]['Filesystem'] = filesystem(part.get('MountPoint'), pinfo.get('TotalSize', 0))

        objects[whole] = {'Block': block(name, disk.get('Size', 0), drive, HintPartitionable=True,
                                         HintSystem=not removable)}
        if scheme in ('GUID_partition_scheme', 'FDisk_partition_scheme'):
            objects[whole]['PartitionTable'] = {
                'Partitions': partitions, 'Type': 'gpt' if scheme == 'GUID_partition_scheme' else 'dos'}

    objects[f'{PREFIX}/Manager'] = MANAGER
    return objects


MANAGER = {'Manager': {
    'Version': '2.10.0', 'SupportedFilesystems': sorted(set(FS_TYPES.values())),
    'SupportedEncryptionTypes': [], 'DefaultEncryptionType': '',
}}


# The types of the properties that we export, by interface
SIGNATURES: Dict[str, Dict[str, str]] = {
    'Manager': {'Version': 's', 'SupportedFilesystems': 'as', 'SupportedEncryptionTypes': 'as',
                'DefaultEncryptionType': 's'},
    'Drive': {
        'Vendor': 's', 'Model': 's', 'Revision': 's', 'Serial': 's', 'WWN': 's', 'Id': 's', 'Configuration': 'a{sv}',
        'Media': 's', 'MediaCompatibility': 'as', 'MediaRemovable': 'b', 'MediaAvailable': 'b',
        'MediaChangeDetected': 'b', 'Size': 't', 'TimeDetected': 't', 'TimeMediaDetected': 't', 'Optical': 'b',
        'OpticalBlank': 'b', 'OpticalNumTracks': 'u', 'OpticalNumAudioTracks': 'u', 'OpticalNumDataTracks': 'u',
        'OpticalNumSessions': 'u', 'RotationRate': 'i', 'ConnectionBus': 's', 'Seat': 's', 'Removable': 'b',
        'Ejectable': 'b', 'SortKey': 's', 'CanPowerOff': 'b', 'SiblingId': 's',
    },
    'Block': {
        'Device': 'ay', 'PreferredDevice': 'ay', 'Symlinks': 'aay', 'DeviceNumber': 't', 'Id': 's', 'Size': 't',
        'ReadOnly': 'b', 'Drive': 'o', 'MDRaid': 'o', 'MDRaidMember': 'o', 'CryptoBackingDevice': 'o',
        'IdUsage': 's', 'IdType': 's', 'IdVersion': 's', 'IdLabel': 's', 'IdUUID': 's',
        'Configuration': 'a(sa{sv})', 'HintPartitionable': 'b', 'HintSystem': 'b', 'HintIgnore': 'b',
        'HintAuto': 'b', 'HintName': 's', 'HintIconName': 's', 'HintSymbolicIconName': 's',
        'UserspaceMountOptions': 'as',
    },
    'PartitionTable': {'Partitions': 'ao', 'Type': 's'},
    'Partition': {
        'Number': 'u', 'Type': 's', 'Flags': 't', 'Offset': 't', 'Size': 't', 'Name': 's', 'UUID': 's',
        'Table': 'o', 'IsContainer': 'b', 'IsContained': 'b',
    },
    'Filesystem': {'MountPoints': 'aay', 'Size': 't'},
    'APFS.Volume': {'Container': 'o', 'Name': 's', 'OSInternal': 'b', 'Snapshot': 'b', 'CapacityInUse': 't'},
}


async def run_diskutil(*args: str) -> str:
    """Run diskutil to change something; its complaint is the error"""
    process = await asyncio.create_subprocess_exec('diskutil', *args, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        message = (stderr or stdout).decode(errors='replace').strip()
        raise bus.BusError('org.freedesktop.UDisks2.Error.Failed', message or f'diskutil {args[0]} failed')
    return stdout.decode(errors='replace')


class FilesystemMethods:
    """Mounting and unmounting, where macOS wants it: in /Volumes"""
    @bus.Interface.Method(['s'], ['a{sv}'])
    async def mount(self: 'UDisksObject', _options: object) -> str:
        await run_diskutil('mount', self.device)
        await self.manager.refresh()
        mount_points = self.data['Filesystem']['MountPoints']
        return mount_points[0].rstrip(b'\0').decode() if mount_points else ''

    @bus.Interface.Method([], ['a{sv}'])
    async def unmount(self: 'UDisksObject', _options: object) -> None:
        await run_diskutil('unmount', self.device)
        await self.manager.refresh()


class DriveMethods:
    @bus.Interface.Method([], ['a{sv}'])
    async def power_off(self: 'UDisksObject', _options: object) -> None:
        if not self.data['Drive']['CanPowerOff']:
            raise bus.BusError('org.freedesktop.UDisks2.Error.NotSupported', 'This drive can not be ejected')
        await run_diskutil('eject', self.data['Drive']['SortKey'])
        await self.manager.refresh()


class ManagerMethods:
    """What the storage page asks the manager: nothing can be formatted,
    resized or added here yet"""
    @bus.Interface.Method(['b', 's'], ['s'])
    @staticmethod
    def can_format(_fstype: str) -> Tuple[bool, str]:
        return False, ''

    @bus.Interface.Method(['b', 't', 's'], ['s'])
    @staticmethod
    def can_resize(_fstype: str) -> Tuple[bool, int, str]:
        return False, 0, ''

    @bus.Interface.Method([], ['s', 'b'])
    @staticmethod
    def enable_module(name: str, _enable: object) -> None:
        raise bus.BusError('org.freedesktop.UDisks2.Error.NotSupported', f'No {name} module on macOS')


def interface_class(short: str) -> type:
    """A bus.Interface for org.freedesktop.UDisks2.SHORT, whose properties
    come from the 'data' of the object"""
    namespace: Dict[str, Any] = {}
    for name, signature in SIGNATURES[short].items():
        prop = bus.Interface.Property(signature, name=name)

        def getter(self: 'UDisksObject', short: str = short, name: str = name) -> Any:
            return self.data[short][name]

        prop.getter(getter)
        namespace[f'_{name}'] = prop
    methods = {'Manager': ManagerMethods, 'Filesystem': FilesystemMethods, 'Drive': DriveMethods}.get(short)
    if methods:
        namespace.update({key: value for key, value in vars(methods).items()
                          if isinstance(value, bus.Interface.Method)})
    return type('org_freedesktop_UDisks2_' + short.replace('.', '_'), (bus.Interface,), namespace)


INTERFACES = {short: interface_class(short) for short in SIGNATURES}
_classes: Dict[Tuple[str, ...], type] = {}


class UDisksObject(bus.Object):
    data: Dict[str, Dict[str, Any]]
    manager: 'UDisks'

    @property
    def device(self) -> str:
        return self.data['Block']['Device'].rstrip(b'\0').decode()


def make_object(data: Dict[str, Dict[str, Any]]) -> UDisksObject:
    shorts = tuple(sorted(data))
    if shorts not in _classes:
        bases = tuple(INTERFACES[short] for short in shorts)
        _classes[shorts] = type('UDisks_' + '_'.join(s.replace('.', '_') for s in shorts), (*bases, UDisksObject), {})
    obj = _classes[shorts]()
    obj.data = data
    return obj


def variants(data: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Variant]]:
    return {
        f'org.freedesktop.UDisks2.{short}': {
            name: Variant(value, SIGNATURES[short][name]) for name, value in props.items()
        }
        for short, props in data.items()
    }


class UDisks(bus.Object, interface='org.freedesktop.DBus.ObjectManager'):
    """The ObjectManager at /org/freedesktop/UDisks2, which exports the rest"""
    interfaces_added = bus.Interface.Signal('o', 'a{sa{sv}}')
    interfaces_removed = bus.Interface.Signal('o', 'as')

    def __init__(self, add_object: Callable[[str, bus.BaseObject], Any]) -> None:
        self.add_object = add_object
        self.objects: Dict[str, Tuple[UDisksObject, Any]] = {}
        self.timer: Optional[asyncio.TimerHandle] = None
        self.lock = asyncio.Lock()
        # the disks are only read once somebody asks: that takes a moment
        self.update({f'{PREFIX}/Manager': MANAGER}, emit=False)

    def update(self, objects: Dict[str, Dict[str, Dict[str, Any]]], *, emit: bool) -> None:
        for path in list(self.objects):
            if path not in objects or set(objects[path]) != set(self.objects[path][0].data):
                obj, slot = self.objects.pop(path)
                slot.cancel()
                if emit:
                    self.interfaces_removed(path, [f'org.freedesktop.UDisks2.{s}' for s in obj.data])
        for path, data in objects.items():
            if path in self.objects:
                obj = self.objects[path][0]
                for short, props in data.items():
                    changed = {name: Variant(value, SIGNATURES[short][name])
                               for name, value in props.items() if obj.data[short][name] != value}
                    obj.data[short] = props
                    if changed and emit:
                        obj.properties_changed(f'org.freedesktop.UDisks2.{short}', changed, [])
            else:
                obj = make_object(data)
                obj.manager = self
                self.objects[path] = (obj, self.add_object(path, obj))
                if emit:
                    self.interfaces_added(path, variants(data))

    async def refresh(self, *, if_idle: bool = False) -> None:
        """Look again.  After a change, always, after the one that is
        running; every now and then, only when not already looking."""
        if if_idle and self.lock.locked():
            return
        async with self.lock:
            objects = await asyncio.get_running_loop().run_in_executor(None, scan)
            self.update(objects, emit=True)

    def schedule(self) -> None:
        def tick() -> None:
            asyncio.get_running_loop().create_task(self.refresh(if_idle=True))
            self.schedule()
        self.timer = asyncio.get_running_loop().call_later(REFRESH_INTERVAL, tick)

    @bus.Interface.Method(['a{oa{sa{sv}}}'])
    def get_managed_objects(self) -> Dict[str, Dict[str, Dict[str, Variant]]]:
        if self.timer is None:
            # first use: look now, and from now on, every now and then
            self.update(scan(), emit=False)
            self.schedule()
        return {path: variants(obj.data) for path, (obj, _slot) in self.objects.items()}


def export(add_object: Callable[[str, bus.BaseObject], Any]) -> List[Any]:
    """Export the UDisks2 objects of this machine on a bus"""
    manager = UDisks(add_object)
    return [add_object(PREFIX, manager)]
