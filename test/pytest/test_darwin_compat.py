#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

import grp
import os
import pwd
import subprocess
import tempfile
from pathlib import Path

import pytest

from cockpit import darwin_compat


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # a PATH without getent, and our own tempdir for the shim
    monkeypatch.setenv('PATH', '/bin:/usr/bin')
    monkeypatch.setattr(darwin_compat, 'find_on_path', lambda name, path: None)
    monkeypatch.setattr(darwin_compat, 'system_path', lambda path: path)
    tmpdir = tmp_path / 'tmp'
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(tmpdir))
    return tmp_path


def path_entries() -> 'list[str]':
    return os.environ['PATH'].split(os.pathsep)


def test_gnubin_and_getent(env: Path) -> None:
    gnubin = env / 'gnubin'
    gnubin.mkdir()

    darwin_compat.setup_path([str(env / 'missing'), str(gnubin)])
    entries = path_entries()
    assert entries[0] == str(gnubin)
    assert entries[1] == str(env / 'tmp' / f'cockpit-compat-{os.getuid()}')
    assert entries[2:] == ['/bin', '/usr/bin']

    # doing it again changes nothing
    darwin_compat.setup_path([str(gnubin)])
    assert path_entries().count(str(gnubin)) == 1


def test_no_gnubin(env: Path) -> None:
    darwin_compat.setup_path([str(env / 'missing')])
    assert path_entries()[0].endswith(f'cockpit-compat-{os.getuid()}')


def getent(*args: str) -> 'subprocess.CompletedProcess[str]':
    return subprocess.run(['getent', *args], capture_output=True, text=True, check=False)


def test_getent(env: Path) -> None:
    darwin_compat.setup_path([])
    me = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(os.getgid())

    result = getent('passwd', me.pw_name)
    assert result.returncode == 0
    assert result.stdout.split(':')[:4] == [me.pw_name, me.pw_passwd, str(me.pw_uid), str(me.pw_gid)]

    result = getent('passwd', str(os.getuid()))
    assert result.stdout.startswith(f'{me.pw_name}:')

    result = getent('group', group.gr_name, 'no-such-group-for-sure')
    assert result.returncode == 2
    assert result.stdout.startswith(f'{group.gr_name}:')

    result = getent('passwd')
    names = [line.split(':')[0] for line in result.stdout.splitlines()]
    assert me.pw_name in names
    assert len(names) == len(set(names))

    assert getent().returncode != 0


def test_foreign_dir_is_not_used(env: Path) -> None:
    directory = env / 'tmp' / f'cockpit-compat-{os.getuid()}'
    directory.mkdir(mode=0o777)
    directory.chmod(0o777)  # not affected by umask

    darwin_compat.setup_path([])
    assert path_entries() == ['/bin', '/usr/bin']


@pytest.mark.skipif(not os.path.exists('/usr/libexec/path_helper'), reason='macOS only')
def test_system_path() -> None:
    # like a login shell: /etc/paths first, and what we had is kept
    path = darwin_compat.system_path('/nonexistent/bin')
    entries = path.split(os.pathsep)
    with open('/etc/paths') as file:
        assert entries[:2] == file.read().split()[:2]
    assert '/nonexistent/bin' in entries


def test_system_path_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError
    monkeypatch.setattr(darwin_compat.subprocess, 'run', fail)
    assert darwin_compat.system_path('/a:/b') == '/a:/b'
