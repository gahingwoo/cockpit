#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

"""journalctl(1) on top of the macOS unified log

The Logs page and others run journalctl with the options that
pkg/lib/journal.js builds.  macOS has no journal, but log(1) can show and
stream the unified log as JSON.  This translates between the two, and
prints entries in journalctl's JSON (or verbose, or cat) format, with the
journal fields that Cockpit uses.

The unified log is much busier than a journal: hundreds of thousands of
errors per hour are common, and log(1) takes about as long to read an
hour as it takes to tail a large journal.  So entries are read backwards
in growing windows of time, newest first, and printed as they are found;
the reader stops us when it has enough.

darwin_compat installs this module's source as `journalctl` on macOS.  It
must not import anything from cockpit.
"""

import argparse
import collections
import datetime
import json
import os
import plistlib
import re
import signal
import socket
import subprocess
import sys
import time

LOG = os.environ.get('COCKPIT_JOURNALCTL_LOG', '/usr/bin/log')  # changed by tests

PRIORITIES = {'emerg': 0, 'alert': 1, 'crit': 2, 'err': 3, 'warning': 4, 'notice': 5, 'info': 6, 'debug': 7}

# macOS message types and the journal priority we give them
MESSAGE_TYPES = (('fault', 2), ('error', 3), ('default', 5), ('info', 6), ('debug', 7))

# fields that name the program or unit
PROCESS_FIELDS = {
    'SYSLOG_IDENTIFIER', '_COMM', '_SYSTEMD_UNIT', 'UNIT', 'COREDUMP_UNIT', 'USER_UNIT', '_SYSTEMD_USER_UNIT',
}
UNIT_FIELDS = {'_SYSTEMD_UNIT', 'UNIT', 'COREDUMP_UNIT', 'USER_UNIT', '_SYSTEMD_USER_UNIT'}

# where launchd jobs come from: Cockpit shows a job as the unit <label>.service
LAUNCHD_DIRS = ('~/Library/LaunchAgents', '/Library/LaunchAgents', '/Library/LaunchDaemons',
                '/System/Library/LaunchAgents', '/System/Library/LaunchDaemons')

# Reading the unified log is expensive for the whole system: log(1) works
# hard, and so does anything that inspects the files it opens, like
# antivirus software.  So keep each read small and the total bounded, even
# when a filter matches little and the reader never stops us.
FIRST_WINDOW = 60  # seconds
MAX_WINDOW = 300  # seconds
LONGEST_LOOKBACK = 6 * 3600  # how far back to go at most
MAX_WINDOW_ENTRIES = 20000  # what we keep from one window

# log(1) processes that we started, so that we can stop them when we stop
children = set()


# journalctl and log(1) both take and show local time
def local(seconds):
    return datetime.datetime.fromtimestamp(seconds).astimezone()


TIME_UNITS = {
    's': 1, 'sec': 1, 'second': 1, 'seconds': 1,
    'm': 60, 'min': 60, 'minute': 60, 'minutes': 60,
    'h': 3600, 'hour': 3600, 'hours': 3600,
    'd': 86400, 'day': 86400, 'days': 86400,
    'w': 604800, 'week': 604800, 'weeks': 604800,
}


class Usage(Exception):
    pass


def parse_priority(value):
    """--priority: a single level means 0..level, or a range a..b"""
    def level(text):
        text = text.strip().lower()
        if text in PRIORITIES:
            return PRIORITIES[text]
        if text.isdigit() and 0 <= int(text) <= 7:
            return int(text)
        raise Usage(f'invalid priority: {value}')

    if '..' in value:
        low, high = value.split('..', 1)
        return (level(low) if low else 0, level(high) if high else 7)
    return (0, level(value))


def parse_time(value, now):
    """--since and --until: the formats Cockpit uses, and then some.
    Returns seconds since the epoch."""
    value = value.strip()
    if value == 'now':
        return now
    if value in ('today', 'yesterday', 'tomorrow'):
        midnight = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
        days = {'today': 0, 'yesterday': -1, 'tomorrow': 1}[value]
        return (midnight + datetime.timedelta(days=days)).timestamp()
    if value.startswith('@'):
        return float(value[1:])
    match = re.fullmatch(r'([+-])\s*(\d+)\s*([a-z]+)', value)
    if match and match.group(3) in TIME_UNITS:
        seconds = int(match.group(2)) * TIME_UNITS[match.group(3)]
        return now - seconds if match.group(1) == '-' else now + seconds
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(value, fmt).astimezone().timestamp()
        except ValueError:
            pass
    raise Usage(f'invalid time: {value}')


# Entries are identified by boot and mach time: the wall clock time that log(1)
# shows for an entry can differ between two queries by tens of milliseconds.
# The wall clock time in the cursor is only used to find the entry.
def make_cursor(entry):
    return (f"macos;b={entry['_BOOT_ID']};m={entry['__MONOTONIC_TIMESTAMP']}"
            f";t={entry['__REALTIME_TIMESTAMP']}")


def parse_cursor(cursor):
    """Returns ((boot, mach time), wall clock time in microseconds)"""
    match = re.fullmatch(r'macos;b=([0-9a-f]*);m=(\d+);t=(\d+)', cursor)
    if not match:
        raise Usage(f'invalid cursor: {cursor}')
    return (match.group(1), int(match.group(2))), int(match.group(3))


def key(entry):
    return (entry['_BOOT_ID'], int(entry['__MONOTONIC_TIMESTAMP']))


def before(a, b):
    """Whether key A is strictly older than key B; None for other boots"""
    return a[1] < b[1] if a[0] == b[0] else None


def quote(text):
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


def launchd_terms(label):
    """What a launchd job's messages are logged as: the name of its program,
    and often its label as the subsystem"""
    if '.' not in label:
        return set()
    terms = {f'subsystem == {quote(label)}'}
    for directory in LAUNCHD_DIRS:
        try:
            with open(os.path.join(os.path.expanduser(directory), label + '.plist'), 'rb') as file:
                plist = plistlib.load(file)
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        program = plist.get('Program') or (plist.get('ProgramArguments') or [''])[0]
        if isinstance(program, str) and program:
            terms.add(f'process == {quote(os.path.basename(program))}')
        break
    return terms


def build_predicate(levels, matches, grep):
    """An NSPredicate for log(1) from the priority range, journal matches
    (FIELD=VALUE, with + between alternatives) and --grep"""
    low, high = levels
    types = [name for name, prio in MESSAGE_TYPES if low <= prio <= high]
    if not types:
        return 'FALSEPREDICATE'
    clauses = ['(' + ' OR '.join(f'messageType == {name}' for name in types) + ')']

    groups = []
    for group in ' '.join(matches).split(' + ') if matches else []:
        by_field = {}
        for match in group.split():
            field, _, value = match.partition('=')
            by_field.setdefault(field, []).append(value)
        terms = []
        for field, values in by_field.items():
            if field in PROCESS_FIELDS:
                names = {re.sub(r'\.(service|scope|socket|timer)$', '', v) for v in values}
                alternatives = {f'process == {quote(n)}' for n in names}
                if field in UNIT_FIELDS:
                    alternatives.update(*(launchd_terms(n) for n in names))
                terms.append('(' + ' OR '.join(sorted(alternatives)) + ')')
            elif field == '_PID':
                terms.append('(' + ' OR '.join(f'processID == {int(v)}' for v in values) + ')')
            elif field in ('_BOOT_ID', 'PRIORITY'):
                continue  # boots are handled by time, priorities by message type
            else:
                terms.append('FALSEPREDICATE')  # no such thing on macOS
        groups.append(' AND '.join(terms) if terms else 'TRUEPREDICATE')
    if groups:
        clauses.append('(' + ' OR '.join(f'({g})' for g in groups) + ')')

    if grep:
        clauses.append(f'eventMessage CONTAINS[c] {quote(grep)}')

    return ' AND '.join(clauses)


def level_options(levels):
    high = levels[1]
    return (['--info'] if high >= 6 else []) + (['--debug'] if high >= 7 else [])


def parse_timestamp(text):
    # "2026-11-28 23:32:37.811806+1300"
    return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S.%f%z').timestamp()


def convert(event, hostname):
    """A log(1) JSON event as journal fields, or None for other events"""
    if event.get('eventType') != 'logEvent':
        return None
    usec = round(parse_timestamp(event['timestamp']) * 1000000)
    path = event.get('processImagePath') or ''
    ident = os.path.basename(path) or 'kernel'
    prio = dict(MESSAGE_TYPES).get((event.get('messageType') or 'default').lower(), 5)
    entry = {
        '__REALTIME_TIMESTAMP': str(usec),
        '__MONOTONIC_TIMESTAMP': str(event.get('machTimestamp', 0)),
        # `log stream` doesn't say, but streamed events are from this boot
        '_BOOT_ID': (event.get('bootUUID') or '').replace('-', '').lower() or boot_id(),
        'PRIORITY': str(prio),
        'MESSAGE': event.get('eventMessage', ''),
        'SYSLOG_IDENTIFIER': ident,
        '_COMM': ident,
        '_PID': str(event.get('processID', '')),
        '_UID': str(event.get('userID', '')),
        '_EXE': path,
        '_HOSTNAME': hostname,
    }
    if event.get('subsystem'):
        entry['MACOS_SUBSYSTEM'] = event['subsystem']
    if event.get('category'):
        entry['MACOS_CATEGORY'] = event['category']
    entry['__CURSOR'] = make_cursor(entry)
    return entry


def log_time(seconds):
    return local(seconds).strftime('%Y-%m-%d %H:%M:%S')


def read_window(start, end, predicate, levels, hostname):
    """Entries in the whole seconds from START to END (both inclusive), oldest first"""
    first = int(start)
    last = int(end) + 1  # log(1) excludes the --end second itself
    argv = [LOG, 'show', '--style', 'ndjson', '--predicate', predicate,
            '--start', log_time(first), '--end', log_time(last), *level_options(levels)]
    # keep the newest entries of a busy window: we read backwards, mostly
    entries = collections.deque(maxlen=MAX_WINDOW_ENTRIES)
    for line in run_log(argv):
        try:
            entry = convert(json.loads(line), hostname)
        except (ValueError, KeyError):
            continue
        if entry is not None and first * 1000000 <= int(entry['__REALTIME_TIMESTAMP']) < last * 1000000:
            entries.append(entry)
    return list(entries)


def run_log(argv):
    """The lines that log(1) prints, read as they come"""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
    children.add(proc)
    try:
        assert proc.stdout is not None
        yield from proc.stdout
    finally:
        children.discard(proc)
        if proc.poll() is None:
            proc.kill()
        proc.wait()


class Printer:
    def __init__(self, output, fields, lines):
        self.output = output
        self.fields = set(fields) if fields else None
        self.remaining = lines  # None: no limit
        # the cursors that the caller gave us, by key: they must be printed
        # unchanged, as callers compare them to find the same entry again
        self.cursors = {}

    def keep_cursor(self, cursor):
        k, _ = parse_cursor(cursor)
        self.cursors[k] = cursor

    def done(self):
        return self.remaining is not None and self.remaining <= 0

    def print(self, entry):
        if self.done():
            return
        if key(entry) in self.cursors:
            entry = dict(entry, __CURSOR=self.cursors[key(entry)])
        if self.output == 'cat':
            text = entry['MESSAGE'] + '\n'
        elif self.output == 'verbose':
            usec = int(entry['__REALTIME_TIMESTAMP'])
            stamp = local(usec / 1000000).strftime('%a %Y-%m-%d %H:%M:%S.%f %Z')
            text = f"{stamp} [{entry['__CURSOR']}]\n" + ''.join(
                f'    {k}={v}\n' for k, v in entry.items()
                if not k.startswith('__') and (self.fields is None or k in self.fields))
        else:
            if self.fields is not None:
                entry = {k: v for k, v in entry.items() if k.startswith('__') or k in self.fields}
            text = json.dumps(entry) + '\n'
        sys.stdout.write(text)
        sys.stdout.flush()
        if self.remaining is not None:
            self.remaining -= 1


def sort_window(entries):
    """Order by mach time within each boot, and boots by when they appear"""
    first_seen = {}
    for entry in entries:
        first_seen.setdefault(entry['_BOOT_ID'], len(first_seen))
    return sorted(entries, key=lambda e: (first_seen[e['_BOOT_ID']], int(e['__MONOTONIC_TIMESTAMP'])))


def backwards(lower, upper, predicate, levels, hostname, printer, bound=None):
    """Print entries from UPPER down to LOWER (seconds; LOWER can be None),
    newest first.  BOUND is the key of the newest entry to print, if any."""
    floor = max(lower if lower is not None else 0, upper - LONGEST_LOOKBACK)
    window = FIRST_WINDOW
    end = upper
    last = bound  # the key of the last entry printed; newer ones are skipped
    inclusive = True  # the bound itself is printed
    while end > floor and not printer.done():
        start = max(floor, end - window)
        for entry in reversed(sort_window(read_window(start, end, predicate, levels, hostname))):
            k = key(entry)
            if last is not None and (before(k, last) is False and (k != last or not inclusive)):
                continue  # newer than the last one, or seen in the previous window
            printer.print(entry)
            last = k
            inclusive = False
            if printer.done():
                return
        end = start
        window = min(window * 2, MAX_WINDOW)


def forwards(start, upper, predicate, levels, hostname, printer, after=None, *, inclusive=False):
    """Print entries from START to UPPER (seconds), oldest first, in windows
    that start small, so that a single entry is found quickly.  Entries up
    to the key AFTER are skipped (or before it, if INCLUSIVE)."""
    window = 1
    start = int(start)
    last = after
    while start <= upper and not printer.done():
        end = min(upper, start + window - 1)
        for entry in sort_window(read_window(start, end, predicate, levels, hostname)):
            k = key(entry)
            if last is not None and before(last, k) is False and (k != last or not inclusive):
                continue
            printer.print(entry)
            last = k
            inclusive = False
            if printer.done():
                return
        start = int(end) + 1
        window = min(window * 4, MAX_WINDOW)


def collect_backwards(lower, upper, predicate, levels, hostname, count):
    entries = []

    class Collector(Printer):
        def print(self, entry):
            entries.append(entry)
            self.remaining -= 1

    backwards(lower, upper, predicate, levels, hostname, Collector('json', None, count))
    return list(reversed(entries))


def stream(after, predicate, levels, hostname, printer):
    """Follow new entries, newer than the key AFTER (if given)"""
    argv = [LOG, 'stream', '--style', 'ndjson', '--predicate', predicate]
    high = levels[1]
    if high >= 7:
        argv += ['--level', 'debug']
    elif high >= 6:
        argv += ['--level', 'info']
    for line in run_log(argv):
        try:
            entry = convert(json.loads(line), hostname)
        except (ValueError, KeyError):
            continue  # including the "Filtering the log data..." banner
        if entry is None or (after is not None and before(after, key(entry)) is False):
            continue
        printer.print(entry)


def boot_time():
    out = subprocess.run(['sysctl', '-n', 'kern.boottime'], stdout=subprocess.PIPE,
                         universal_newlines=True, check=False).stdout
    match = re.search(r'sec = (\d+)', out)
    return float(match.group(1)) if match else None


_boot_id = None


def boot_id():
    global _boot_id
    if _boot_id is None:
        out = subprocess.run(['sysctl', '-n', 'kern.bootsessionuuid'], stdout=subprocess.PIPE,
                             universal_newlines=True, check=False).stdout
        _boot_id = out.strip().replace('-', '').lower()
    return _boot_id


def parse_args(argv):
    parser = argparse.ArgumentParser(prog='journalctl', add_help=False)
    parser.add_argument('-q', '--quiet', action='store_true')
    parser.add_argument('-n', '--lines', default=None)
    parser.add_argument('--no-tail', action='store_true')
    parser.add_argument('-o', '--output', default='short')
    parser.add_argument('--output-fields', default=None)
    parser.add_argument('-b', '--boot', nargs='?', const='0', default=None)
    parser.add_argument('-S', '--since', default=None)
    parser.add_argument('-U', '--until', default=None)
    parser.add_argument('-c', '--cursor', default=None)
    parser.add_argument('--after-cursor', '--after', dest='after', default=None)
    parser.add_argument('-p', '--priority', default=None)
    parser.add_argument('-g', '--grep', default=None)
    parser.add_argument('-r', '--reverse', action='store_true')
    parser.add_argument('-f', '--follow', action='store_true')
    parser.add_argument('-D', '--directory', default=None)
    parser.add_argument('matches', nargs='*')
    args = parser.parse_args(argv)
    if args.directory:
        raise Usage('--directory is not supported on macOS')
    return args


def run(argv, now=None):
    args = parse_args(argv)
    now = time.time() if now is None else now
    hostname = socket.gethostname().split('.')[0]

    levels = parse_priority(args.priority) if args.priority else (0, 7)
    predicate = build_predicate(levels, args.matches, args.grep)
    lines = None if args.no_tail or args.lines in (None, 'all') else int(args.lines)

    lower = parse_time(args.since, now) if args.since else None
    upper = parse_time(args.until, now) if args.until else now
    if args.boot is not None:
        boot = args.boot.strip()
        current = boot_time()
        if boot in ('0', '-0', boot_id()) and current is not None:
            lower = max(lower or current, current)
        elif boot == '-1' and current is not None:
            upper = min(upper, current)  # only the last boot is known
        else:
            return 0  # no such boot

    fields = args.output_fields.split(',') if args.output_fields else None
    output = args.output if args.output in ('json', 'verbose', 'cat') else 'json'
    printer = Printer(output, fields, lines)

    cursor = cursor_usec = after = None
    if args.cursor:
        cursor, cursor_usec = parse_cursor(args.cursor)
        printer.keep_cursor(args.cursor)
    if args.after:
        after, _ = parse_cursor(args.after)
        printer.keep_cursor(args.after)

    if args.reverse:
        if cursor_usec is not None:
            upper = min(upper, cursor_usec / 1000000 + 2)
        backwards(lower, upper, predicate, levels, hostname, printer, cursor)
        return 0

    if args.follow:
        start = after or cursor
        if lines:
            for entry in collect_backwards(lower, now, predicate, levels, hostname, lines):
                if start is None or before(start, key(entry)) is not False:
                    printer.print(entry)
        printer.remaining = None
        stream(start, predicate, levels, hostname, printer)
        return 0

    if cursor is not None or args.after:
        # forwards from a cursor: the entry itself (for --cursor), then newer ones
        if cursor is not None:
            forwards(cursor_usec / 1000000 - 2, upper, predicate, levels, hostname, printer, cursor, inclusive=True)
        else:
            _, after_usec = parse_cursor(args.after)
            forwards(after_usec / 1000000 - 2, upper, predicate, levels, hostname, printer, after)
        return 0

    if lines is not None:
        # the last LINES entries, oldest first
        for entry in collect_backwards(lower, upper, predicate, levels, hostname, lines):
            printer.print(entry)
        return 0

    # everything between --since and --until, oldest first
    forwards(max(lower if lower is not None else 0, upper - LONGEST_LOOKBACK), upper, predicate, levels, hostname,
             printer)
    return 0


def stop(signum, frame):
    raise SystemExit(0)


def main():
    # we're a background reader: don't compete with what the user is doing
    os.nice(10)
    # Cockpit stops us with SIGTERM (or closes the pipe): stop log(1) too
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, stop)
    try:
        sys.exit(run(sys.argv[1:]))
    except Usage as exc:
        sys.exit(f'journalctl: {exc}')
    except (BrokenPipeError, KeyboardInterrupt):
        sys.exit(0)
    finally:
        for proc in list(children):
            proc.kill()


if __name__ == '__main__':
    main()
