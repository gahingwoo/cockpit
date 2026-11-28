# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: LGPL-2.1-or-later

# The accounts and groups of macOS, for the Accounts page.  /etc/passwd and
# /etc/group there only have a few system accounts; the rest are in
# Directory Services, which pwd and grp read.  Prints JSON with the accounts
# and groups in the format of /etc/passwd and /etc/group, and what the page
# learns from logind, passwd and lastlog on Linux.  Only reads.

import datetime
import grp
import json
import pwd
import re
import subprocess


def run(*argv):
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={'LC_ALL': 'C'},
                          universal_newlines=True, check=False).stdout


accounts = {}
for p in pwd.getpwall():
    accounts.setdefault(p.pw_name, ':'.join(str(f) for f in (p.pw_name, 'x', p.pw_uid, p.pw_gid, p.pw_gecos,
                                                              p.pw_dir, p.pw_shell)))

groups = {}
for g in grp.getgrall():
    groups.setdefault(g.gr_name, ':'.join((g.gr_name, 'x', str(g.gr_gid), ','.join(g.gr_mem))))

details = {}

for line in run('dscl', '.', '-list', '/Users', 'AuthenticationAuthority').splitlines():
    name, _, authority = line.partition(' ')
    if name in accounts:
        details.setdefault(name, {})['isLocked'] = ';DisabledUser;' in authority

for line in run('who').splitlines():
    if line.split():
        details.setdefault(line.split()[0], {})['loggedIn'] = True

# `last` shows the newest logins first, without the year:
#   woo        console                         Sun Nov 29 08:21   still logged in
now = datetime.datetime.now()
for line in run('last').splitlines():
    match = re.match(r'(\S+)\s+\S+\s+(?:\S+\s+)??\w{3} (\w{3} +\d+ \d\d:\d\d)', line)
    if not match or match.group(1) not in accounts or 'lastLogin' in details.get(match.group(1), {}):
        continue
    when = datetime.datetime.strptime(f'{now.year} {match.group(2)}', '%Y %b %d %H:%M')
    if when > now:
        when = when.replace(year=now.year - 1)
    details.setdefault(match.group(1), {})['lastLogin'] = int(when.timestamp() * 1000)

print(json.dumps({
    'passwd': '\n'.join(accounts.values()) + '\n',
    'group': '\n'.join(groups.values()) + '\n',
    'details': details,
}))
