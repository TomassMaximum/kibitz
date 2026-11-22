#!/usr/bin/env python3
"""Start and manage local desktop capture runs."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid

from capture_core.manifest import MANIFEST, read_manifest, update_manifest, write_manifest


SCRIPT = Path(__file__).resolve()
EVENTS = 'events.jsonl'
LEASE = '.recording.lock'
STOP = '.stop'
TERMINAL = {'stopped', 'failed'}


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def run_directory(home, run_id):
    if not re.fullmatch('[a-f0-9]{32}', run_id):
        raise ValueError('Invalid capture run ID')
    directory = home / 'runs' / run_id
    if directory.is_symlink():
        raise ValueError('Capture run directory must not be a symbolic link')
    return directory


@contextmanager
def inactive_lease(directory):
    with (directory / LEASE).open('r+b') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def describe(directory, active):
    manifest = read_manifest(directory)
    if active and (directory / STOP).exists() and manifest['status'] not in TERMINAL:
        manifest['status'] = 'stopping'
    elif not active and manifest['status'] not in TERMINAL:
        manifest.update(status='failed', error='Capture worker exited before finalizing the run')
    return dict(manifest, active=active, directory=str(directory),
                manifest=str(directory / MANIFEST), events=str(directory / EVENTS))


def status(directory):
    with inactive_lease(directory) as inactive:
        return describe(directory, not inactive)


def start(home, args):
    directory = run_directory(home, uuid.uuid4().hex)
    directory.mkdir(mode=0o700, parents=True)
    config = dict(screen=args.screen, microphone=args.microphone, system_audio=args.system_audio,
                  display=args.display, screen_interval=args.screen_interval,
                  audio_language=args.audio_language, audio_app=args.audio_app, helper_home=str(home))
    with (directory / LEASE).open('x+b') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        write_manifest(directory, dict(schema=1, run_id=directory.name, created_at=stamp(),
                                       status='starting', config=config))
        argv = [sys.executable, str(SCRIPT), '--home', str(home), '_record', directory.name,
                str(lease.fileno())]
        try:
            with (directory / 'worker.log').open('x', encoding='utf-8') as log:
                child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                         pass_fds=(lease.fileno(),), start_new_session=True)
        except OSError as error:
            update_manifest(directory, status='failed', error=str(error), finished_at=stamp())
            return describe(directory, active=False)

    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if child.poll() is not None:
                return status(directory)
            result = status(directory)
            if result.get('worker_started_at') or not result['active']:
                return result
            time.sleep(0.05)
        raise RuntimeError('Capture worker startup timed out for run ' + directory.name)
    except (KeyboardInterrupt, RuntimeError):
        (directory / STOP).touch(mode=0o600)
        raise


def stop(directory):
    with inactive_lease(directory) as inactive:
        result = describe(directory, not inactive)
        if inactive:
            return result
        (directory / STOP).touch(mode=0o600)

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        result = status(directory)
        if not result['active']:
            return result
        time.sleep(0.05)
    raise RuntimeError('Stop requested; capture is still finalizing. Check status for run ' + directory.name)


def delete(directory):
    try:
        with inactive_lease(directory) as inactive:
            if not inactive:
                raise RuntimeError('Stop the capture before deleting run ' + directory.name)
            read_manifest(directory)
            shutil.rmtree(directory)
    except FileNotFoundError:
        if directory.exists():
            raise
        return dict(run_id=directory.name, deleted=False, already_deleted=True)
    return dict(run_id=directory.name, deleted=True)


def record_worker(directory, lease_fd):
    with os.fdopen(lease_fd, 'r+b'):
        if not os.path.samestat(os.fstat(lease_fd), (directory / LEASE).stat()):
            raise ValueError('Invalid capture worker lease')
        fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stopping = threading.Event()
        finished = threading.Event()
        stop_file = directory / STOP
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())

        def watch_stop():
            while not finished.wait(0.05):
                if stop_file.exists():
                    stopping.set()
                    return

        config = read_manifest(directory)['config']
        watcher = threading.Thread(target=watch_stop, daemon=True)
        watcher.start()
        try:
            update_manifest(directory, worker_started_at=stamp())
            if stop_file.exists():
                stopping.set()
            from capture_runtime import record
            record(directory, config, stopping)
        except Exception as error:
            traceback.print_exc()
            update_manifest(directory, status='failed', error=str(error), finished_at=stamp())
            return 1
        finally:
            finished.set()
            watcher.join()

        update_manifest(directory, status='stopped', finished_at=stamp())
    return 0


def positive_interval(value):
    interval = float(value)
    if not math.isfinite(interval) or interval <= 0:
        raise argparse.ArgumentTypeError('capture interval must be positive and finite')
    return interval


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path('~/.capture'),
                        help='Capture data directory (default: ~/.capture)')
    commands = parser.add_subparsers(dest='command', required=True, metavar='{start,status,stop,delete}')
    capture = commands.add_parser('start', help='Start a new capture run')
    capture.add_argument('--screen', action='store_true')
    capture.add_argument('--microphone', action='store_true')
    capture.add_argument('--system-audio', action='store_true')
    capture.add_argument('--screen-interval', type=positive_interval, default=5,
                         help='Maximum idle screenshot interval in seconds (default: 5)')
    capture.add_argument('--display', type=int, default=1)
    capture.add_argument('--audio-language', default='zh_CN')
    capture.add_argument('--audio-app', action='append', default=[], metavar='BUNDLE_ID',
                         help='Limit system audio to this application (repeatable)')
    for command, help_text in [('status', 'Show the state of a run'),
                               ('stop', 'Stop a run and wait for its files to finish'),
                               ('delete', 'Delete a finished run')]:
        commands.add_parser(command, help=help_text).add_argument('run_id')
    worker = commands.add_parser('_record')
    worker.add_argument('run_id')
    worker.add_argument('lease_fd', type=int)

    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    try:
        if args.command == 'start':
            if not (args.screen or args.microphone or args.system_audio):
                capture.error('select at least one of --screen, --microphone, --system-audio')
            if args.display < 1:
                capture.error('--display must be at least 1')
            if args.audio_app and not args.system_audio:
                capture.error('--audio-app requires --system-audio')
            result = start(home, args)
        else:
            directory = run_directory(home, args.run_id)
            if args.command == '_record':
                return record_worker(directory, args.lease_fd)
            operation = {'status': status, 'stop': stop, 'delete': delete}[args.command]
            result = operation(directory)
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    print(json.dumps(result, ensure_ascii=False))
    return int(args.command in ('start', 'stop') and result.get('status') == 'failed')


if __name__ == '__main__':
    sys.exit(main())
