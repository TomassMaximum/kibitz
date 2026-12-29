"""macOS lock/lid/session watcher. No contents of input events are collected."""
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
import uuid
from .audio_bridge import AudioBridge

ROOT = Path(__file__).parent


def prepare_observer(home):
    files = [ROOT / name for name in ('system_guard.swift', 'system_observer.swift')]
    digest = hashlib.sha256(b''.join(p.read_bytes() for p in files)).hexdigest()
    root = home / 'bin'
    root.mkdir(exist_ok=True, mode=0o700)
    target, stamp = root / 'KibitzSystem', root / 'system-build.sha256'
    with (root / 'system-build.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists() and stamp.exists() and stamp.read_text() == digest:
            return target
        swift = shutil.which('swiftc')
        if not swift:
            raise RuntimeError('System state watcher needs Xcode Command Line Tools')
        result = subprocess.run([swift, '-parse-as-library', '-swift-version', '5', '-O',
            *map(str, files), '-o', str(target)], capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise RuntimeError('System state watcher build failed: ' + result.stderr[-2500:])
        stamp.write_text(digest)
    return target


class SystemBridge(AudioBridge):
    def __init__(self, executable, changed):
        super().__init__(executable)
        self.argv = [str(executable)]
        self.changed = changed
        self.last_update = 0
        self.info = dict(status='starting', known=False, pause_reasons=['system_state_unknown'])
        self.fingerprints = {}
        self.screens = {}

    def accept(self, event):
        callback = None
        with self.condition:
            if event.get('event') == 'system_state':
                if not isinstance(event.get('pause_reasons'), list) or type(event.get('known')) is not bool:
                    raise ValueError('Invalid system state')
                self.last_update = time.monotonic()
                self.info.update(event, status='ready')
                callback = dict(self.info)
            elif event.get('event') == 'fingerprint':
                self.fingerprints[event['id']] = event['pixels']
            elif event.get('event') == 'screen':
                self.screens[event['id']] = event
            self.condition.notify_all()
        if callback is not None:
            self.changed(callback)

    def _read(self):
        try:
            super()._read()
        finally:
            if not self.closing:
                self.changed(self.snapshot())

    def snapshot(self):
        with self.condition:
            data = dict(self.info)
            if time.monotonic() - self.last_update > 3 or data.get('status') != 'ready':
                data.update(known=False, pause_reasons=['system_state_unknown'])
            return data

    def fingerprint(self, path):
        return self.request('fingerprint', self.fingerprints, 3, path=str(path))

    def capture_screen(self, path, display, excluding):
        result = self.request('capture_screen', self.screens, 8, path=str(path), display=display, excluding=excluding)
        if result.get('error'):
            raise RuntimeError('Filtered screen capture failed: ' + result['error'])
        return not result.get('skipped')

    def request(self, command, responses, timeout, **arguments):
        ident = uuid.uuid4().hex
        self.send(dict(command=command, id=ident, **arguments))
        deadline = time.monotonic() + timeout
        with self.condition:
            while ident not in responses:
                if self.closing or self.info.get('status') == 'error':
                    raise InterruptedError('System watcher unavailable')
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'Screen watcher request timed out: {command}')
                self.condition.wait(0.1)
            return responses.pop(ident)
