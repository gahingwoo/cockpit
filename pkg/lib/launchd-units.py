# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: LGPL-2.1-or-later

# The launchd jobs of the system or of the user, as JSON, for systemd1.js.
# A job comes from its plist; `launchctl list` says whether it runs, and
# `launchctl print-disabled` whether it is disabled.  Only reads.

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
        }
        job['failed'] = has_failed(job)

print(json.dumps({'domain': domain, 'jobs': list(jobs.values())}))
