#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import plistlib
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cockpit import darwin_compat
from cockpit import journalctl_macos as jm

EVENT = {
    "eventType": "logEvent",
    "messageType": "Error",
    "timestamp": "2026-11-28 23:32:37.811806+1300",
    "machTimestamp": 10729258285490,
    "bootUUID": "51BD776B-DEC6-4498-9DF4-9DB6E7C3E2DF",
    "processImagePath": "/usr/libexec/sshd-session",
    "processID": 4242,
    "userID": 0,
    "subsystem": "com.openssh.sshd",
    "category": "",
    "eventMessage": "Connection closed",
}


def test_priority() -> None:
    assert jm.parse_priority('err') == (0, 3)
    assert jm.parse_priority('6') == (0, 6)
    assert jm.parse_priority('warning..info') == (4, 6)
    with pytest.raises(jm.Usage):
        jm.parse_priority('loud')


def test_time() -> None:
    now = 1_800_000_000.0
    assert jm.parse_time('now', now) == now
    assert jm.parse_time('-24hours', now) == now - 86400
    assert jm.parse_time('-7days', now) == now - 7 * 86400
    assert jm.parse_time('@1700000000', now) == 1700000000
    assert jm.parse_time('2026-01-02 03:04:05', now) == jm.parse_time('2026-01-02 03:04:05', 0)
    assert jm.parse_time('yesterday', now) < jm.parse_time('today', now) <= now
    with pytest.raises(jm.Usage):
        jm.parse_time('sometime', now)


def test_predicate() -> None:
    # "Error and above": faults and errors
    assert jm.build_predicate((0, 3), [], None) == '(messageType == fault OR messageType == error)'
    assert jm.build_predicate((0, 1), [], None) == 'FALSEPREDICATE'

    # same field: OR; + between groups: OR; units become process names
    predicate = jm.build_predicate((0, 7), ['SYSLOG_IDENTIFIER=sshd', 'SYSLOG_IDENTIFIER=kernel', '+',
                                            '_SYSTEMD_UNIT=cron.service', '_PID=1'], 'fail "now"')
    assert '(process == "kernel" OR process == "sshd")' in predicate
    assert '((process == "cron") AND (processID == 1))' in predicate
    assert predicate.endswith('eventMessage CONTAINS[c] "fail \\"now\\""')

    # boots are handled by time; fields that macOS doesn't have match nothing
    assert 'FALSEPREDICATE' not in jm.build_predicate((0, 7), ['_BOOT_ID=abc'], None)
    assert 'FALSEPREDICATE' in jm.build_predicate((0, 7), ['_TRANSPORT=audit'], None)


def test_predicate_launchd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Cockpit shows launchd jobs as <label>.service; their messages come from
    # the job's program, and often have the label as their subsystem
    with open(tmp_path / 'org.example.thingd.plist', 'wb') as file:
        plistlib.dump({'Label': 'org.example.thingd', 'ProgramArguments': ['/usr/libexec/thingd', '-x']}, file)
    monkeypatch.setattr(jm, 'LAUNCHD_DIRS', (str(tmp_path),))

    predicate = jm.build_predicate((0, 7), ['_SYSTEMD_UNIT=org.example.thingd.service'], None)
    assert ('(process == "org.example.thingd" OR process == "thingd" OR subsystem == "org.example.thingd")'
            in predicate)
    # only units are launchd jobs
    assert 'subsystem' not in jm.build_predicate((0, 7), ['SYSLOG_IDENTIFIER=org.example.thingd'], None)


def test_convert() -> None:
    entry = jm.convert(EVENT, 'mac')
    assert entry is not None
    assert entry['PRIORITY'] == '3'
    assert entry['SYSLOG_IDENTIFIER'] == entry['_COMM'] == 'sshd-session'
    assert entry['_BOOT_ID'] == '51bd776bdec644989df49db6e7c3e2df'
    assert entry['MESSAGE'] == 'Connection closed'
    assert entry['MACOS_SUBSYSTEM'] == 'com.openssh.sshd'
    assert 'MACOS_CATEGORY' not in entry
    # 23:32:37.811806 at +13:00
    assert entry['__REALTIME_TIMESTAMP'] == str(1795861957811806)
    assert jm.parse_cursor(entry['__CURSOR']) == (('51bd776bdec644989df49db6e7c3e2df', 10729258285490),
                                                  1795861957811806)

    assert jm.convert({**EVENT, 'eventType': 'activityCreateEvent'}, 'mac') is None


def test_convert_streamed(monkeypatch: pytest.MonkeyPatch) -> None:
    # `log stream` doesn't include the boot
    monkeypatch.setattr(jm, '_boot_id', '0123abcd')
    event = {k: v for k, v in EVENT.items() if k != 'bootUUID'}
    entry = jm.convert(event, 'mac')
    assert entry is not None
    assert entry['_BOOT_ID'] == '0123abcd'
    assert jm.parse_cursor(entry['__CURSOR'])[0] == ('0123abcd', 10729258285490)


def test_printer(capsys: pytest.CaptureFixture[str]) -> None:
    entry = jm.convert(EVENT, 'mac')
    assert entry is not None

    printer = jm.Printer('verbose', ['SYSLOG_IDENTIFIER'], 1)
    printer.print(entry)
    printer.print(entry)  # over the limit
    out = capsys.readouterr().out.splitlines()
    assert out[1:] == ['    SYSLOG_IDENTIFIER=sshd-session']

    jm.Printer('json', None, None).print(entry)
    assert json.loads(capsys.readouterr().out) == entry

    # a cursor that the caller gave is printed as it was given, even if
    # log(1) shows the entry with a slightly different time now
    printer = jm.Printer('json', None, None)
    given = entry['__CURSOR'].replace(entry['__REALTIME_TIMESTAMP'], '1795861957800000')
    printer.keep_cursor(given)
    printer.print(entry)
    assert json.loads(capsys.readouterr().out)['__CURSOR'] == given


def test_installed(tmp_path: os.PathLike[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('PATH', '/bin:/usr/bin')
    monkeypatch.setattr(darwin_compat, 'find_on_path', lambda name, path: None)
    monkeypatch.setattr(darwin_compat, 'system_path', lambda path: path)
    monkeypatch.setattr(darwin_compat.tempfile, 'tempdir', str(tmp_path))
    darwin_compat.setup_path([])

    journalctl = os.path.join(str(tmp_path), f'cockpit-compat-{os.getuid()}', 'journalctl')
    with open(journalctl) as file:
        assert file.readline() == f'#!{sys.executable}\n'
    result = subprocess.run([journalctl, '--directory=/var/log/journal'], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert 'not supported' in result.stderr


@pytest.mark.skipif(not os.path.exists(jm.LOG), reason='macOS only')
def test_newest_first() -> None:
    result = subprocess.run([sys.executable, '-m', 'cockpit.journalctl_macos', '-q', '--lines=5', '--output=json',
                             '--reverse', '--since=-1hour', '--'],
                            capture_output=True, text=True, check=True, timeout=120,
                            env={**os.environ, 'PYTHONPATH': os.path.dirname(os.path.dirname(jm.__file__))})
    entries = [json.loads(line) for line in result.stdout.splitlines()]
    assert 0 < len(entries) <= 5
    stamps = [int(e['__REALTIME_TIMESTAMP']) for e in entries]
    assert stamps == sorted(stamps, reverse=True)


def test_stops_log(tmp_path: Path) -> None:
    """When Cockpit stops us, log(1) has to stop too: left behind, it keeps
    reading the unified log, which is expensive for the whole system"""
    pidfile = tmp_path / 'pid'
    fake_log = tmp_path / 'log'
    fake_log.write_text(f'#!/bin/sh\necho $$ > {pidfile}\nexec sleep 60\n')
    fake_log.chmod(0o755)

    env = {**os.environ, 'COCKPIT_JOURNALCTL_LOG': str(fake_log),
           'PYTHONPATH': os.path.dirname(os.path.dirname(jm.__file__))}
    shim = subprocess.Popen([sys.executable, '-m', 'cockpit.journalctl_macos', '-q', '--follow', '--lines=0', '--'],
                            env=env, stdout=subprocess.DEVNULL)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    log_pid = int(pidfile.read_text())

    shim.terminate()
    assert shim.wait(timeout=10) == 0
    for _ in range(100):
        try:
            os.kill(log_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(log_pid, signal.SIGKILL)
        pytest.fail('log(1) was left running')


def test_bounded() -> None:
    # however far back the caller asks for, and however large a window gets
    assert jm.LONGEST_LOOKBACK <= 6 * 3600
    assert jm.MAX_WINDOW <= 300
