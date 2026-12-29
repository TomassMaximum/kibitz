"""Append-only capture events and the original media they reference."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class CaptureArchive:
    def __init__(self, directory):
        self.path = Path(directory).resolve()
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ('frames', 'audio'):
            (self.path / name).mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(self.path / 'events.jsonl', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.events = os.fdopen(descriptor, 'w', encoding='utf-8', buffering=1)
        self.lock = threading.RLock()
        self.sequence = 0
        self.frame_count = 0
        self.error = None
        self.write_failed = False

    def emit(self, kind, data):
        """Publish a complete JSONL row for live readers."""
        with self.lock:
            if self.write_failed or self.events.closed:
                return None
            event = dict(seq=self.sequence + 1, event=kind, time=timestamp(), data=data)
            try:
                self.events.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n')
            except (OSError, ValueError) as error:
                self.error = self.error or f'Capture event could not be written: {error}'
                self.write_failed = True
                return None
            self.sequence += 1
            return event

    def frame(self, path, captured_at, changed=None):
        path = Path(path)
        with self.lock:
            if self.error or self.events.closed:
                raise RuntimeError(self.error or 'Capture archive is closed')
            ident = f'F{self.frame_count + 1:06d}'
            try:
                content = path.read_bytes()
                artifact = f'frames/{hashlib.sha256(content).hexdigest()}.jpg'
                destination = self.path / artifact
                if not destination.exists():
                    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
                        temporary = Path(output.name)
                        try:
                            output.write(content)
                            output.flush()
                            temporary.replace(destination)
                        finally:
                            temporary.unlink(missing_ok=True)
            except OSError as error:
                self.error = f'Capture frame could not be written: {error}'
                raise RuntimeError(self.error) from error
            item = dict(frame_id=ident, captured_at=captured_at, artifact=artifact)
            if changed is not None:
                item['changed'] = changed
            if self.emit('frame', item) is None:
                raise RuntimeError(self.error or 'Capture archive is closed')
            self.frame_count += 1
            return dict(item, original_path=str(path))

    def audio_directory(self, source, epoch):
        directory = self.path / 'audio' / f'{source}-{epoch}'
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory

    def audio_event(self, source, epoch, payload):
        payload = dict(payload)
        with self.lock:
            if payload.get('path'):
                try:
                    payload['artifact'] = Path(payload.pop('path')).relative_to(self.path).as_posix()
                except ValueError:
                    self.error = self.error or 'Audio artifact is outside the capture directory'
                    return
            self.emit('audio', dict(source=source, capture_epoch=epoch, payload=payload))
            if payload.get('event') == 'recording_error' and not self.error:
                self.error = payload.get('message') or 'Raw audio recording failed'

    def close(self):
        with self.lock:
            if self.events.closed:
                return
            try:
                self.events.flush()
                os.fsync(self.events.fileno())
            except OSError as error:
                if not self.error:
                    self.error = f'Capture archive could not be flushed: {error}'
            finally:
                self.events.close()
