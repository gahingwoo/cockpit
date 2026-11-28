#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Make the commands that Cockpit pages spawn behave as they do on Linux

Pages like cockpit-files run GNU coreutils with long options (`cp --archive`,
`chown --no-dereference`, `stat --format`, `mv --no-target-directory`, ...)
which the BSD tools on macOS don't understand.  We require GNU coreutils
from Homebrew or MacPorts and put its unprefixed commands ("gnubin") first in
the PATH that our spawned processes inherit.

`getent` isn't part of coreutils and doesn't exist on macOS, so if there is
none we provide a small one for the `passwd` and `group` databases, based on
the Python pwd and grp modules (which go through Open Directory).
"""

import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
from typing import Optional, Sequence

logger = logging.getLogger(__name__)

GNUBIN_DIRS = (
    '/opt/homebrew/opt/coreutils/libexec/gnubin',  # Homebrew, Apple silicon
    '/usr/local/opt/coreutils/libexec/gnubin',     # Homebrew, Intel
    '/opt/local/libexec/gnubin',                   # MacPorts
)

GETENT = '''\
import grp, pwd, sys

def passwd(e):
    return ':'.join(map(str, (e.pw_name, e.pw_passwd, e.pw_uid, e.pw_gid, e.pw_gecos, e.pw_dir, e.pw_shell)))

def group(e):
    return ':'.join(map(str, (e.gr_name, e.gr_passwd, e.gr_gid, ','.join(e.gr_mem))))

def lookup(by_name, by_id, key):
    try:
        return by_id(int(key)) if key.isdigit() else by_name(key)
    except KeyError:
        return None

DATABASES = {
    'passwd': (passwd, pwd.getpwall, pwd.getpwnam, pwd.getpwuid),
    'group': (group, grp.getgrall, grp.getgrnam, grp.getgrgid),
}

if len(sys.argv) < 2 or sys.argv[1] not in DATABASES:
    sys.exit(f'Usage: getent {{{",".join(DATABASES)}}} [key...]')

fmt, getall, by_name, by_id = DATABASES[sys.argv[1]]
if len(sys.argv) == 2:
    entries = {}
    for e in getall():
        entries.setdefault(fmt(e).split(':')[0], fmt(e))  # Open Directory has duplicates
    print('\\n'.join(entries.values()))
else:
    status = 0
    for key in sys.argv[2:]:
        e = lookup(by_name, by_id, key)
        if e is None:
            status = 2  # like glibc: one or more keys not found
        else:
            print(fmt(e))
    sys.exit(status)
'''


def find_on_path(name: str, path: str) -> Optional[str]:
    for directory in path.split(os.pathsep):
        candidate = os.path.join(directory, name)
        if directory and os.access(candidate, os.X_OK) and not os.path.isdir(candidate):
            return candidate
    return None


def private_dir() -> Optional[str]:
    """A directory only we can write to: tempdir is per-user on macOS, but
    under sudo it is /tmp, where somebody else could have been first."""
    path = os.path.join(tempfile.gettempdir(), f'cockpit-compat-{os.getuid()}')
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        logger.debug('Cannot create %s: %s', path, exc)
        return None

    buf = os.lstat(path)
    if not stat.S_ISDIR(buf.st_mode) or buf.st_uid != os.getuid() or stat.S_IMODE(buf.st_mode) & 0o022:
        logger.warning('Not using %s: not a private directory', path)
        return None
    return path


def install_getent(directory: str) -> None:
    script = f'#!{sys.executable}\n{GETENT}'
    target = os.path.join(directory, 'getent')
    try:
        with open(target) as file:
            if file.read() == script:
                return
    except OSError:
        pass

    tmp = f'{target}.{os.getpid()}'
    with open(tmp, 'w') as file:
        file.write(script)
    os.chmod(tmp, 0o755)
    os.rename(tmp, target)


def system_path(path: str) -> str:
    """The PATH of a login shell: path_helper(8) adds /etc/paths and
    /etc/paths.d (where Homebrew, MacPorts and others register) to PATH.

    sshd only gives us /usr/bin:/bin:/usr/sbin:/sbin, and only login shells
    run path_helper (from /etc/zprofile), so without this the terminal and
    the commands that pages spawn can't find anything installed there."""
    try:
        result = subprocess.run(['/usr/libexec/path_helper', '-s'], env={'PATH': path},
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                universal_newlines=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug('path_helper failed: %s', exc)
        return path
    match = re.search(r'^PATH="([^"]*)"', result.stdout, re.MULTILINE)
    return match.group(1) if match and match.group(1) else path


def setup_path(gnubin_dirs: Sequence[str] = GNUBIN_DIRS) -> None:
    path = system_path(os.environ.get('PATH', os.defpath))
    os.environ['PATH'] = path
    entries = path.split(os.pathsep)
    prepend = []

    gnubin = next((d for d in gnubin_dirs if os.path.isdir(d)), None)
    if gnubin is None:
        logger.warning('GNU coreutils not found (brew install coreutils): some pages will not work')
    elif gnubin not in entries:
        prepend.append(gnubin)

    if find_on_path('getent', path) is None:
        directory = private_dir()
        if directory is not None:
            try:
                install_getent(directory)
                prepend.append(directory)
            except OSError as exc:
                logger.warning('Cannot provide getent: %s', exc)

    if prepend:
        os.environ['PATH'] = os.pathsep.join(prepend + entries)
        logger.debug('PATH is now %s', os.environ['PATH'])
