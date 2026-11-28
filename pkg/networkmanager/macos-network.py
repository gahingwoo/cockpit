# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: LGPL-2.1-or-later

# The network interfaces of macOS and their configuration, as JSON, for
# nm-macos.js.  Interfaces come from ifconfig(8); their configuration from
# the network services of networksetup(8), which is what System Settings
# shows.  Only reads.

import ipaddress
import json
import os
import re
import subprocess


def run(*argv):
    try:
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**os.environ, 'LC_ALL': 'C'}, universal_newlines=True, check=False,
                              timeout=10).stdout
    except subprocess.TimeoutExpired:
        return ''


def parse_ifconfig(text):
    interfaces = {}
    iface = None
    for line in text.splitlines():
        match = re.match(r'^(\S+): flags=\w+<([^>]*)> mtu (\d+)', line)
        if match:
            iface = interfaces[match[1]] = {
                'name': match[1], 'flags': match[2].split(',') if match[2] else [], 'mtu': int(match[3]),
                'mac': '', 'ipv4': [], 'ipv6': [], 'active': None, 'speed': 0, 'members': [],
            }
            continue
        if iface is None:
            continue
        line = line.strip()
        if match := re.match(r'ether (\S+)', line):
            iface['mac'] = match[1]
        elif match := re.match(r'inet (\S+) netmask 0x([0-9a-f]+)', line):
            iface['ipv4'].append({'address': match[1], 'prefix': bin(int(match[2], 16)).count('1')})
        elif match := re.match(r'inet6 ([^%\s]+)\S* prefixlen (\d+)', line):
            iface['ipv6'].append({'address': match[1], 'prefix': int(match[2])})
        elif match := re.match(r'status: (\w+)', line):
            iface['active'] = match[1] == 'active'
        elif match := re.match(r'media: .*?(\d+)[Bb]ase', line):
            iface['speed'] = int(match[1])
        elif match := re.match(r'member: (\S+)', line):
            iface['members'].append(match[1])
    return interfaces


def parse_ports(text):
    """Hardware Port: Wi-Fi / Device: en0"""
    return {device: port for port, device in re.findall(r'Hardware Port: (.+)\nDevice: (\S+)', text)}


def parse_services(text):
    """(1) Wi-Fi / (Hardware Port: Wi-Fi, Device: en0); (*) marks a disabled service"""
    services = []
    for number, name, port, device in re.findall(r'^\((\S+)\) (.+)\n\(Hardware Port: ([^,]*), Device: ([^)]*)\)',
                                                 text, re.M):
        services.append({'name': name, 'port': port, 'device': device, 'enabled': number != '*'})
    return services


def mask_to_prefix(mask):
    try:
        return ipaddress.IPv4Network(f'0.0.0.0/{mask}').prefixlen
    except ValueError:
        return 24


def parse_info(text):
    """networksetup -getinfo"""
    first = text.split('\n', 1)[0]
    method = ('auto' if first.startswith(('DHCP', 'BOOTP')) or 'with DHCP' in first
              else 'manual' if first.startswith('Manual')
              else 'disabled')
    fields = dict(re.findall(r'^([^:\n]+): ?(.*)$', text, re.M))

    def value(key):
        found = fields.get(key, '').strip()
        return '' if found in ('', 'none', '(null)') else found

    ipv4 = {
        'method': method, 'address': value('IP address'), 'mask': value('Subnet mask'), 'gateway': value('Router'),
    }
    ipv6_mode = value('IPv6').lower()
    ipv6 = {
        'method': {'automatic': 'auto', 'manual': 'manual', 'off': 'ignore', 'link-local only': 'link-local'}
        .get(ipv6_mode, 'auto'),
        'address': value('IPv6 IP address'),
        'prefix': int(value('IPv6 Prefix Length') or 64),
        'gateway': value('IPv6 Router'),
    }
    return ipv4, ipv6


def list_or_empty(text):
    """-getdnsservers and -getsearchdomains say "There aren't any ..." when there are none"""
    return [] if "There aren't any" in text else text.split()


def main():
    interfaces = parse_ifconfig(run('ifconfig', '-a'))
    ports = parse_ports(run('networksetup', '-listallhardwareports'))

    services = parse_services(run('networksetup', '-listnetworkserviceorder'))
    for order, service in enumerate(services):
        name = service['name']
        service['order'] = order
        service['ipv4'], service['ipv6'] = parse_info(run('networksetup', '-getinfo', name))
        service['dns'] = list_or_empty(run('networksetup', '-getdnsservers', name))
        service['search'] = list_or_empty(run('networksetup', '-getsearchdomains', name))
        service['ipv4']['prefix'] = mask_to_prefix(service['ipv4']['mask']) if service['ipv4']['mask'] else 24
        # only for interfaces that are there, like USB adapters that are plugged in
        mtu = (re.search(r'Current Setting: (\d+)', run('networksetup', '-getMTU', service['device']))
               if service['device'] in interfaces else None)
        service['mtu'] = int(mtu[1]) if mtu else 0

    for iface in interfaces.values():
        iface['port'] = ports.get(iface['name'], '')

    print(json.dumps({'interfaces': list(interfaces.values()), 'services': services}))


main()
