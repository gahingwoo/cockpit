# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: LGPL-2.1-or-later

# The launchd jobs of the system or of the user, as JSON, for systemd1.js.
# A job comes from its plist; `launchctl list` says whether it runs, and
# `launchctl print-disabled` whether it is disabled.  Only reads.

import datetime
import json
import os
import plistlib
import re
import subprocess
import sys
import time

owner = sys.argv[1]
if owner == 'system':
    domain = 'system'
    dirs = ['/Library/LaunchDaemons', '/System/Library/LaunchDaemons']
else:
    domain = f'gui/{os.getuid()}'
    dirs = [os.path.expanduser('~/Library/LaunchAgents'), '/Library/LaunchAgents', '/System/Library/LaunchAgents']


def run(*argv):
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, 'LC_ALL': 'C'},
                          universal_newlines=True, check=False).stdout


# when each process started, in seconds since the epoch
started = {}
for line in run('ps', '-A', '-o', 'pid=,lstart=').splitlines():
    pid, _, lstart = line.strip().partition(' ')
    try:
        started[int(pid)] = int(time.mktime(time.strptime(lstart.strip(), '%a %b %d %H:%M:%S %Y')))
    except ValueError:
        continue


# the jobs that launchd has loaded in the domain: PID (0 if not running), last
# exit status (- if none) and label.  This doesn't need root.
running = {}
services = re.search(r'^\tservices = \{\n(.*?)^\t\}', run('launchctl', 'print', domain), re.M | re.S)
for line in (services.group(1) if services else '').splitlines():
    match = re.fullmatch(r'\s*(\d+)\s+(-|-?\d+)\s+(\S+)\s*', line)
    if match:
        pid, status, label = match.groups()
        running[label] = {'pid': int(pid) or None, 'status': 0 if status == '-' else int(status)}

# System Integrity Protection: even root can't change the jobs from /System
sip = 'enabled' in run('csrutil', 'status')

# signals that mean that a program crashed, rather than that it was stopped
CRASH_SIGNALS = {4, 5, 6, 7, 8, 10, 11, 12}  # ILL TRAP ABRT EMT FPE BUS SEGV SYS


def has_failed(job):
    """launchd has no failed state.  Many jobs run once, or on demand, and
    exit with a non-zero status as part of normal operation, or because they
    have nothing to do on this hardware.  So a job only failed if it crashed,
    or if launchd should keep it running and it isn't."""
    if job['pid'] or not job['loaded']:
        return False
    status = job['status']
    return -status in CRASH_SIGNALS or (job['keep_alive'] is True and status != 0)


WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']


def calendar_entries(value):
    """StartCalendarInterval is a dict, or a list of them; missing keys match anything"""
    entries = value if isinstance(value, list) else [value]
    return [{k: v for k, v in e.items() if k in ('Month', 'Day', 'Weekday', 'Hour', 'Minute') and isinstance(v, int)}
            for e in entries if isinstance(e, dict)]


def on_calendar(entry):
    """An entry in the syntax of systemd's OnCalendar="""
    def field(key, width=2):
        return str(entry[key]).zfill(width) if key in entry else '*'
    weekday = WEEKDAYS[entry['Weekday']] + ' ' if 0 <= entry.get('Weekday', -1) <= 7 else ''
    return f'{weekday}*-{field("Month")}-{field("Day")} {field("Hour")}:{field("Minute")}:00'


def next_elapse(entries, now):
    """When launchd starts the job next, in seconds since the epoch.  Like
    cron, if both Day and Weekday are given, either one matches."""
    start = now.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    best = None
    for entry in entries:
        for days in range(400):
            day = (start + datetime.timedelta(days=days)).date()
            if 'Month' in entry and day.month != entry['Month']:
                continue
            day_ok = 'Day' in entry and day.day == entry['Day']
            weekday_ok = 'Weekday' in entry and (day.isoweekday() % 7) == entry['Weekday'] % 7
            if ('Day' in entry or 'Weekday' in entry) and not (day_ok or weekday_ok):
                continue
            hours = [entry['Hour']] if 'Hour' in entry else range(24)
            minutes = [entry['Minute']] if 'Minute' in entry else range(60)
            found = next((when for h in hours for m in minutes
                          if (when := datetime.datetime.combine(day, datetime.time(h % 24, m % 60))) >= start), None)
            if found:
                best = min(best or found, found)
                break
    return int(best.timestamp()) if best else 0


PATH_KEYS = (('WatchPaths', 'PathChanged'), ('QueueDirectories', 'DirectoryNotEmpty'))
SOCK_TYPES = {'stream': 'Stream', 'dgram': 'Datagram', 'seqpacket': 'SequentialPacket'}


def listen(sockets):
    """The Sockets of a job as systemd's Listen: (type, address)"""
    result = []
    for value in sockets.values() if isinstance(sockets, dict) else []:
        for sock in value if isinstance(value, list) else [value]:
            if not isinstance(sock, dict):
                continue
            kind = SOCK_TYPES.get(str(sock.get('SockType', 'stream')).lower(), 'Stream')
            if 'SockPathName' in sock:
                result.append((kind, str(sock['SockPathName'])))
            elif 'SockServiceName' in sock:
                result.append((kind, f"{sock.get('SockNodeName', '*')}:{sock['SockServiceName']}"))
    return result


# launchd's calendar is in local time
now = datetime.datetime.now(datetime.timezone.utc).astimezone().replace(tzinfo=None)
disabled = {}
for match in re.finditer(r'"([^"]+)" => (enabled|disabled|true|false)', run('launchctl', 'print-disabled', domain)):
    disabled[match.group(1)] = match.group(2) in ('disabled', 'true')

jobs = {}
for directory in dirs:
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        continue
    for name in names:
        if not name.endswith('.plist'):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, 'rb') as file:
                plist = plistlib.load(file)
        except Exception:  # unreadable or invalid
            continue
        label = plist.get('Label')
        if not isinstance(label, str) or label in jobs:
            continue
        arguments = plist.get('ProgramArguments') or []
        program = plist.get('Program') or (arguments[0] if arguments else '')
        keep_alive = plist.get('KeepAlive')
        job = jobs[label] = {
            'label': label,
            'path': path,
            'program': program,
            'arguments': [str(a) for a in arguments],
            'run_at_load': bool(plist.get('RunAtLoad')),
            # True: always; 'conditional': depending on conditions
            'keep_alive': bool(keep_alive) if not isinstance(keep_alive, dict) else 'conditional',
            'disabled': disabled.get(label, bool(plist.get('Disabled', False))),
            'loaded': label in running,
            'pid': running.get(label, {}).get('pid'),
            'started': started.get(running.get(label, {}).get('pid') or 0, 0),
            'status': running.get(label, {}).get('status', 0),
            'protected': sip and path.startswith('/System/'),
            # what makes launchd start the job, like systemd's timer, socket and path units
            'start_interval': plist.get('StartInterval') if isinstance(plist.get('StartInterval'), int) else 0,
            'calendar': [],
            'next_elapse': 0,
            'listen': listen(plist.get('Sockets')),
            'paths': [(kind, p) for key, kind in PATH_KEYS for p in plist.get(key) or [] if isinstance(p, str)],
        }
        if 'StartCalendarInterval' in plist:
            entries = calendar_entries(plist['StartCalendarInterval'])
            job['calendar'] = [on_calendar(e) for e in entries]
            job['next_elapse'] = next_elapse(entries, now)
        job['failed'] = has_failed(job)

print(json.dumps({'domain': domain, 'jobs': list(jobs.values())}))
