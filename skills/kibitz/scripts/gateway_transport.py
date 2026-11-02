"""Persistent SDK process. Full OpenClaw session semantics are checked separately."""
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time

SIDECAR = Path(__file__).with_name('gateway_sidecar.mjs')


def sdk_location(openclaw):
    binary = Path(shutil.which(str(openclaw)) or str(openclaw)).resolve()
    for root in list(binary.parents)[:4]:
        manifest = root / 'package.json'
        if not manifest.is_file():
            continue
        try:
            package = json.loads(manifest.read_text())
        except (ValueError, OSError):
            continue
        if package.get('name') != 'openclaw':
            continue
        entry = package.get('exports', {}).get('./plugin-sdk/gateway-runtime', {})
        relative = entry.get('default') if isinstance(entry, dict) else entry
        path = root / relative if relative else None
        if path and path.is_file():
            return path
    raise RuntimeError('OpenClaw public Gateway SDK unavailable; use --agent-transport cli')


class GatewayTransport:
    def __init__(self, openclaw, stop_event, *, argv=None):
        self.openclaw = openclaw
        self.stop_event = stop_event
        self.argv = argv
        self.process = None
        self.reader = None
        self.condition = threading.Condition()
        self.write_lock = threading.Lock()
        self.ready = None
        self.results = {}
        self.cancelled = {}
        self.error = None
        self.closing = False
        self.dispatched = False
        self.startup_ms = 0

    def start(self, timeout=25):
        begin = time.monotonic()
        if self.argv is None:
            node = shutil.which('node')
            if not node:
                raise RuntimeError('Gateway SDK transport needs Node.js; use --agent-transport cli')
            self.argv = [node, str(SIDECAR), str(sdk_location(self.openclaw))]
        self.process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        deadline = time.monotonic() + timeout
        with self.condition:
            while self.ready is None and not self.error:
                if self.closing or self.stop_event.is_set():
                    raise InterruptedError('Companion stopped')
                if time.monotonic() >= deadline:
                    raise RuntimeError('Gateway SDK process startup timed out')
                self.condition.wait(0.1)
            if self.error:
                raise RuntimeError(self.error)
        self.startup_ms = round((time.monotonic() - begin) * 1000)

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    event = dict(type='fatal')
                if not isinstance(event, dict):
                    event = dict(type='fatal')
                with self.condition:
                    kind = event.get('type')
                    if kind == 'ready' and event.get('protocol') == 1:
                        self.ready = event
                    elif kind in ('result', 'error'):
                        self.results[event.get('id')] = event
                        if kind == 'error' and 'abort_submitted' in event:
                            self.cancelled[event.get('id')] = event['abort_submitted'] is True
                    elif kind == 'cancelled':
                        self.cancelled[event.get('id')] = event.get('abort_submitted') is True
                    else:
                        self.error = 'Gateway SDK protocol unavailable; use --agent-transport cli'
                    self.condition.notify_all()
        finally:
            with self.condition:
                if not self.closing:
                    self.error = self.error or 'Gateway SDK process exited; restart companion or use cli transport'
                self.condition.notify_all()

    def send(self, value):
        if not self.process or self.process.poll() is not None:
            raise RuntimeError('Gateway SDK process is unavailable')
        with self.write_lock:
            self.process.stdin.write(json.dumps(value, ensure_ascii=False) + '\n')
            self.process.stdin.flush()

    def request(self, params, ident):
        if self.process is None:
            self.start()
        if self.stop_event.is_set() or self.closing:
            raise InterruptedError('Companion stopped')
        if self.error:
            raise RuntimeError(self.error)
        started = time.monotonic()
        self.dispatched = True  # A partial write is treated as ambiguous, never replayed.
        self.send(dict(type='agent', id=ident, params=params))
        deadline = started + params['timeout'] + 15
        with self.condition:
            while ident not in self.results:
                if self.stop_event.is_set() or self.closing:
                    self.cancel(ident)
                    raise InterruptedError('Companion stopped')
                if self.error:
                    raise RuntimeError(self.error)
                if time.monotonic() >= deadline:
                    self.cancel(ident)
                    raise RuntimeError('Gateway SDK agent request timed out')
                self.condition.wait(0.1)
            event = self.results.pop(ident)
        if event.get('type') != 'result':
            raise RuntimeError('Full Gateway agent request failed; inspect OpenClaw diagnostics')
        self.dispatched = False
        timing = dict(event.get('timing') or {}, transport='sdk',
                      transport_startup_ms=self.startup_ms,
                      sdk_load_ms=(self.ready or {}).get('sdk_load_ms'),
                      transport_pid=self.process.pid,
                      request_ms=round((time.monotonic() - started) * 1000))
        self.startup_ms = 0
        return event['response'], timing

    def cancel(self, ident):
        if self.process and self.process.poll() is None:
            try:
                self.send(dict(type='cancel', id=ident))
            except (RuntimeError, OSError):
                pass

    def abort(self, ident, timeout=4):
        if not self.process:  # Nothing was dispatched during failed startup.
            return True
        with self.condition:
            if ident in self.cancelled:
                return self.cancelled.pop(ident)
        self.cancel(ident)
        deadline = time.monotonic() + timeout
        with self.condition:
            while ident not in self.cancelled and not self.error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.condition.wait(remaining)
            return self.cancelled.pop(ident, False)

    def close(self):
        self.closing = True
        if self.process:
            if self.process.poll() is None:
                try:
                    self.send(dict(type='shutdown'))
                    self.process.wait(timeout=5)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    self.process.kill()
                    self.process.wait(timeout=3)
            try:
                self.process.stdin.close()
            except (OSError, ValueError):
                pass
            if self.reader:
                self.reader.join(timeout=2)
            self.process.stdout.close()
        with self.condition:
            self.condition.notify_all()
