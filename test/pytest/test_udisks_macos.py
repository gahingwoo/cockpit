#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
from typing import Any, Dict

import pytest

from cockpit import udisks_macos as u
from cockpit._vendor.systemd_ctypes import bus

# what diskutil says about an internal disk with an APFS container, and a USB stick
LISTING = {
    'AllDisksAndPartitions': [
        {'Content': 'GUID_partition_scheme', 'DeviceIdentifier': 'disk0', 'Size': 500_000_000_000, 'Partitions': [
            {'Content': 'Apple_APFS', 'DeviceIdentifier': 'disk0s2', 'DiskUUID': 'E44B', 'Size': 494_000_000_000},
        ]},
        {'Content': 'Apple_APFS_Container', 'DeviceIdentifier': 'disk3', 'Size': 494_000_000_000,
         'APFSPhysicalStores': [{'DeviceIdentifier': 'disk0s2'}],
         'APFSVolumes': [
             {'DeviceIdentifier': 'disk3s5', 'VolumeName': 'Data', 'VolumeUUID': '2A4E',
              'MountPoint': '/System/Volumes/Data', 'CapacityInUse': 400_000_000_000,
              'Size': 494_000_000_000, 'OSInternal': False},
             {'DeviceIdentifier': 'disk3s3', 'VolumeName': 'Recovery', 'VolumeUUID': '563D',
              'CapacityInUse': 1_000_000_000, 'Size': 494_000_000_000, 'OSInternal': True},
         ]},
        {'Content': 'FDisk_partition_scheme', 'DeviceIdentifier': 'disk4', 'Size': 8_000_000_000, 'Partitions': [
            {'Content': 'DOS_FAT_32', 'DeviceIdentifier': 'disk4s1', 'MountPoint': '/Volumes/STICK',
             'Size': 7_900_000_000, 'VolumeName': 'STICK', 'VolumeUUID': '3CD0'},
        ]},
    ],
}

INFO: Dict[str, Dict[str, Any]] = {
    'disk0': {'MediaName': 'APPLE SSD', 'Internal': True, 'SolidState': True, 'BusProtocol': 'Apple Fabric'},
    'disk0s2': {'PartitionMapPartitionOffset': 524312576},
    'disk4': {'MediaName': 'DataTraveler 2.0', 'Internal': False, 'RemovableMedia': True, 'Ejectable': True,
              'BusProtocol': 'USB'},
    'disk4s1': {'PartitionMapPartitionOffset': 1048576, 'FilesystemType': 'msdos', 'TotalSize': 7_800_000_000},
}


@pytest.fixture
def fake_diskutil(monkeypatch: pytest.MonkeyPatch) -> None:
    def diskutil(*args: str) -> Dict[str, Any]:
        if args[0] == 'list':
            return LISTING
        return INFO.get(args[-1], {})
    monkeypatch.setattr(u, 'diskutil', diskutil)
    monkeypatch.setattr(u, 'device_number', lambda disk: 0)


def test_scan(fake_diskutil: None) -> None:
    objects = u.scan()

    # the drives, with partition tables
    drives = [path for path in objects if '/drives/' in path]
    assert len(drives) == 2
    usb = objects[u.block_path('disk4')]
    assert usb['PartitionTable']['Type'] == 'dos'
    assert objects[usb['Block']['Drive']]['Drive']['ConnectionBus'] == 'usb'

    # the partition that holds the APFS container
    store = objects[u.block_path('disk0s2')]
    assert (store['Block']['IdUsage'], store['Block']['IdType']) == ('other', 'apfs_container')
    assert store['Partition']['Type'] == '7c3457ef-0000-11aa-aa11-00306543ecac'
    assert store['Partition']['Offset'] == 524312576

    # its volumes, but not the synthesized disk of the container
    assert u.block_path('disk3') not in objects
    data = objects[u.block_path('disk3s5')]
    assert data['APFS.Volume']['Container'] == u.block_path('disk0s2')
    assert data['Block']['Size'] == 400_000_000_000  # what it uses, not the size of the container
    assert data['Block']['HintIgnore']
    assert not data['APFS.Volume']['Snapshot']
    assert data['Filesystem']['MountPoints'] == [b'/System/Volumes/Data\0']
    (kind, entry), = data['Block']['Configuration']
    assert kind == 'fstab'
    assert entry['dir'].value == b'/System/Volumes/Data\0'
    assert entry['opts'].value == b'defaults\0'

    # not mounted: no mount point in "fstab" either
    assert objects[u.block_path('disk3s3')]['Block']['Configuration'] == []

    # a filesystem on an external disk doesn't hold up booting
    stick = objects[u.block_path('disk4s1')]
    assert stick['Block']['IdType'] == 'vfat'
    assert stick['Partition']['Type'] == '0x0c'
    assert stick['Block']['Configuration'][0][1]['opts'].value == b'nofail\0'


def test_exported(fake_diskutil: None) -> None:
    async def run() -> None:
        client, server = bus.Bus.new_pair()
        slots = u.export(server.add_object)

        # the manager is there before anything was read
        version, = await client.call_method_async(None, f'{u.PREFIX}/Manager', 'org.freedesktop.DBus.Properties',
                                                  'Get', 'ss', 'org.freedesktop.UDisks2.Manager', 'Version')
        assert version.value == '2.10.0'
        assert await client.call_method_async(None, f'{u.PREFIX}/Manager', 'org.freedesktop.UDisks2.Manager',
                                              'CanFormat', 's', 'apfs') == (False, '')

        objects, = await client.call_method_async(None, u.PREFIX, 'org.freedesktop.DBus.ObjectManager',
                                                  'GetManagedObjects')
        ifaces = objects[u.block_path('disk3s5')]
        assert set(ifaces) == {'org.freedesktop.UDisks2.Block', 'org.freedesktop.UDisks2.Filesystem',
                               'org.freedesktop.UDisks2.APFS.Volume'}
        assert ifaces['org.freedesktop.UDisks2.Block']['Device'].value == b'/dev/disk3s5\0'

        mount_points, = await client.call_method_async(None, u.block_path('disk4s1'),
                                                       'org.freedesktop.DBus.Properties', 'Get', 'ss',
                                                       'org.freedesktop.UDisks2.Filesystem', 'MountPoints')
        assert mount_points.value == [b'/Volumes/STICK\0']
        del slots

    asyncio.run(run())


def test_actions(fake_diskutil: None, monkeypatch: pytest.MonkeyPatch) -> None:
    ran = []

    async def run_diskutil(*args: str) -> str:
        await asyncio.sleep(0)
        ran.append(args)
        if args[0] == 'eject' and args[1] == 'disk0':
            raise bus.BusError('org.freedesktop.UDisks2.Error.Failed', 'refused')
        return ''
    monkeypatch.setattr(u, 'run_diskutil', run_diskutil)

    async def run() -> None:
        client, server = bus.Bus.new_pair()
        slots = u.export(server.add_object)
        objects, = await client.call_method_async(None, u.PREFIX, 'org.freedesktop.DBus.ObjectManager',
                                                  'GetManagedObjects')

        path = u.block_path('disk4s1')
        mount_point, = await client.call_method_async(None, path, 'org.freedesktop.UDisks2.Filesystem',
                                                      'Mount', 'a{sv}', {})
        assert mount_point == '/Volumes/STICK'
        await client.call_method_async(None, path, 'org.freedesktop.UDisks2.Filesystem', 'Unmount', 'a{sv}', {})

        # only external disks can be ejected
        drives = {objects[p]['org.freedesktop.UDisks2.Drive']['SortKey'].value: p
                  for p in objects if '/drives/' in p}
        assert objects[drives['disk4']]['org.freedesktop.UDisks2.Drive']['CanPowerOff'].value
        await client.call_method_async(None, drives['disk4'], 'org.freedesktop.UDisks2.Drive', 'PowerOff',
                                       'a{sv}', {})
        with pytest.raises(bus.BusError, match='NotSupported'):
            await client.call_method_async(None, drives['disk0'], 'org.freedesktop.UDisks2.Drive', 'PowerOff',
                                           'a{sv}', {})

        assert ran == [('mount', '/dev/disk4s1'), ('unmount', '/dev/disk4s1'), ('eject', 'disk4')]
        del slots

    asyncio.run(run())
