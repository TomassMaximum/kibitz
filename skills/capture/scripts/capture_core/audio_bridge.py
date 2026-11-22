"""Native system/microphone sidecars and loss-aware text delivery."""
from collections import deque
import fcntl
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import threading
import time
import uuid

SOURCE = Path(__file__).with_name('system_audio.swift')


def prepare_helper(home):
    """Build a stable app identity locally; binaries and model assets are not shipped."""
    swift = shutil.which('swiftc')
    if not swift:
        raise RuntimeError('System audio needs Xcode Command Line Tools with the macOS 26 SDK')
    root = home / 'bin'
    root.mkdir(exist_ok=True, mode=0o700)
    app = root / 'KibitzAudio.app'
    contents = app / 'Contents'
    executable = contents / 'MacOS' / 'KibitzAudio'
    stamp = root / 'audio-build.sha256'
    guard = SOURCE.with_name('system_guard.swift')
    digest = hashlib.sha256(SOURCE.read_bytes()+guard.read_bytes()).hexdigest()
    with (root / 'audio-build.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if executable.exists() and stamp.exists() and stamp.read_text() == digest:
            return executable
        executable.parent.mkdir(parents=True, exist_ok=True)
        info = dict(CFBundleIdentifier='com.kibitz.audio', CFBundleExecutable='KibitzAudio',
                    CFBundleName='Kibitz Audio', CFBundlePackageType='APPL',
                    CFBundleVersion='1', LSUIElement=True, LSMinimumSystemVersion='26.0',
                    NSScreenCaptureUsageDescription='Captures computer audio when a recording is started.',
                    NSMicrophoneUsageDescription='Captures microphone audio when enabled for a recording.',
                    NSSpeechRecognitionUsageDescription='Transcribes captured audio on this Mac.')
        (contents / 'Info.plist').write_bytes(plistlib.dumps(info))
        result = subprocess.run([swift, '-parse-as-library', '-swift-version', '5', '-O',
                                 str(SOURCE), str(guard), '-o', str(executable)],
                                capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise RuntimeError('Native audio build failed; macOS 26 SDK required: ' + result.stderr[-3000:])
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--identifier',
                        'com.kibitz.audio', str(app)], check=True, capture_output=True, timeout=15)
        stamp.write_text(digest)
    return executable


class AudioBridge:
    def __init__(self, executable, language='zh_CN', display=1, apps=(), capacity=1000,
                 source='system_audio', on_safety_pause=None):
        if source not in ('system_audio', 'microphone'):
            raise ValueError('Unknown audio source')
        self.argv = [str(executable), '--language', language, '--display', str(display), '--source', source]
        for app in apps:
            self.argv.extend(['--app', app])
        self.language = language
        self.capacity = capacity
        self.condition = threading.Condition()
        self.write_lock = threading.Lock()
        self.process = None
        self.reader = None
        self.closing = False
        self.flush_on_stop = True
        self.interruption = None
        self.segments = deque()
        self.gaps = deque(maxlen=32)
        self.gap_count = 0
        self.last_id = 0
        self.playbacks = {}
        self.controls = {}
        self.source = source
        self.capture_epoch = uuid.uuid4().hex
        self.on_safety_pause = on_safety_pause
        self.on_event = None
        self.info = dict(status='starting', source=source, language=language,
                         microphone=source == 'microphone', segments_received=0)

    def start(self, timeout=45):
        if self.closing or (self.interruption and self.interruption.is_set()):
            raise InterruptedError('Capture interrupted')
        self.process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True)
        self.info['helper_pid'] = self.process.pid
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        deadline = time.monotonic() + timeout
        with self.condition:
            while self.info['status'] not in ('ready', 'error'):
                if self.closing or (self.interruption and self.interruption.is_set()):
                    raise InterruptedError('Capture interrupted')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError('System audio startup timed out; check screen/system audio permission')
                self.condition.wait(min(remaining, 0.25))
            if self.closing or (self.interruption and self.interruption.is_set()):
                raise InterruptedError('Capture interrupted')
            if self.info['status'] == 'error':
                raise RuntimeError(self.info['error'])

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    self.accept(json.loads(line))
                except (ValueError, TypeError, KeyError):
                    with self.condition:
                        self.info.update(status='error', error='Invalid native audio event')
                        self.condition.notify_all()
        finally:
            with self.condition:
                if not self.closing and self.info['status'] != 'error':
                    self.info.update(status='error', error='Native audio process exited unexpectedly')
                self.condition.notify_all()

    def _gap(self, reason, **fields):
        self.gap_count += 1
        self.gaps.append(dict(id=self.gap_count, reason=reason, **fields))

    def accept(self, event):
        """Accept only finalized speech. Arrival time never replaces capture time."""
        if self.on_event:
            self.on_event(event)
        previous_gap = self.gap_count
        pause_reasons = None
        with self.condition:
            kind = event.get('event')
            if kind == 'ready':
                self.info.update(event, status='ready')
                self.info.pop('event', None)
            elif kind == 'error':
                self.info.update(status='error', error=event['message'])
            elif kind == 'permission_required':
                self.info.update(status='permission_required', permission=event.get('permission'))
            elif kind == 'preparing':
                self.info.update(status='preparing', language=event['language'])
            elif kind == 'level':
                self.info.update(last_audio_at=event['captured_at'], peak=event['peak'],
                                 buffers=event['buffers'])
            elif kind == 'speech':
                self.info.update(speech_detected=event['detected'], last_speech_event_at=event['captured_at'])
            elif kind == 'transcription':
                self.info.update(transcription_mode=event['mode'], asr_starts=event['asr_starts'])
                if 'pcm_coverage' in event:
                    self.info['pcm_coverage'] = event['pcm_coverage']
            elif kind == 'attention_done':
                self.info.update(attention_score=event['score'], silence_hold_s=event['silence_hold_s'],
                                 finalize_interval_s=event['finalize_interval_s'])
            elif kind == 'safety_pause':
                self.info.update(status='error', error='Audio paused by system state')
                pause_reasons = event.get('reasons') or ['system_state_unknown']
            elif kind == 'gap':
                self._gap(event['reason'], **{key: event[key] for key in
                    ('at', 'start_at', 'end_at', 'source') if key in event})
            elif kind == 'segment' and event.get('final') is True:
                ident = event['id']
                if not isinstance(ident, int) or ident <= self.last_id:
                    return
                if not isinstance(event.get('text'), str) or not event['text'].strip():
                    return
                if event.get('source') != self.source:
                    raise ValueError('Native audio source mismatch')
                self.last_id = ident
                if len(self.segments) >= self.capacity:
                    dropped = self.segments.popleft()
                    self._gap('transcript_buffer_overflow', start_at=dropped['start_at'],
                              end_at=dropped['end_at'])
                self.segments.append({key: event[key] for key in
                    ('id', 'source', 'start_at', 'end_at', 'text', 'language', 'final')})
                self.info['segments_received'] += 1
            elif kind == 'playback_done':
                self.playbacks[event['id']] = event
            elif kind == 'suppression_done':
                self.controls[event['id']] = event['suppressed']
                self.info['input_suppressed'] = event['suppressed']
            elif kind == 'stopped':
                if not self.closing and self.info['status'] != 'error':
                    self.info.update(status='error', error='Native audio capture stopped')
                elif self.info['status'] != 'error':
                    self.info['status'] = 'stopped'
            self.condition.notify_all()
            generated_gaps = [dict(gap) for gap in self.gaps if gap['id'] > previous_gap]
        if self.on_event:
            for gap in generated_gaps:
                self.on_event(dict(event='bridge_gap', **gap))
        if pause_reasons is not None and self.on_safety_pause:
            self.on_safety_pause(pause_reasons)

    def snapshot(self):
        with self.condition:
            return dict(self.info, pending_segments=len(self.segments), gap_count=self.gap_count)

    def pending(self, max_segments=40):
        with self.condition:
            if self.info['status'] == 'error':
                raise RuntimeError(self.info['error'])
            selected, characters = [], 0
            for segment in self.segments:
                if len(selected) >= max_segments or (selected and characters + len(segment['text']) > 16000):
                    break
                selected.append(dict(segment))
                characters += len(segment['text'])
            return dict(capture_epoch=self.capture_epoch,
                        status=dict(self.info, pending_segments=len(self.segments), gap_count=self.gap_count),
                        segments=selected, gaps=list(self.gaps))

    def acknowledge(self, payload):
        """Only acknowledge the snapshot the model actually processed successfully."""
        ids = {segment['id'] for segment in payload['segments']}
        gap_ids = {gap['id'] for gap in payload['gaps']}
        with self.condition:
            self.segments = deque(segment for segment in self.segments if segment['id'] not in ids)
            self.gaps = deque((gap for gap in self.gaps if gap['id'] not in gap_ids), maxlen=32)

    def export_pending(self):
        with self.condition:
            return [dict(segment, capture_epoch=self.capture_epoch) for segment in self.segments]

    def send(self, value):
        if not self.process or self.process.poll() is not None:
            raise RuntimeError('Native audio process is unavailable')
        with self.write_lock:
            self.process.stdin.write(json.dumps(value, ensure_ascii=False) + '\n')
            self.process.stdin.flush()

    def set_attention(self, score):
        if abs(score-getattr(self, '_attention_score', -100)) < 1:
            return
        self.send(dict(command='attention', score=score))
        self._attention_score = score

    def play(self, path, stop_event, timeout=30):
        ident = uuid.uuid4().hex
        self.send(dict(command='play', id=ident, path=str(path)))
        deadline = time.monotonic() + timeout
        with self.condition:
            while ident not in self.playbacks:
                if stop_event.is_set() or self.closing:
                    raise InterruptedError('Companion stopped')
                if self.info['status'] == 'error':
                    raise RuntimeError(self.info['error'])
                if time.monotonic() >= deadline:
                    self.send(dict(command='stop_playback'))
                    raise RuntimeError('Local speech playback timed out')
                self.condition.wait(0.1)
            result = self.playbacks.pop(ident)
        if result.get('error') or not result.get('success'):
            raise RuntimeError(result.get('error') or 'Local speech playback failed')

    def set_suppressed(self, value, timeout=3):
        ident = uuid.uuid4().hex
        self.send(dict(command='suppress_input', id=ident, suppressed=value))
        deadline = time.monotonic() + timeout
        with self.condition:
            while ident not in self.controls:
                if self.closing:
                    raise InterruptedError('Companion stopped')
                if self.info['status'] == 'error':
                    raise RuntimeError(self.info['error'])
                if time.monotonic() >= deadline:
                    raise RuntimeError('Microphone suppression handshake timed out')
                self.condition.wait(0.1)
            if self.controls.pop(ident) != value:
                raise RuntimeError('Microphone suppression state mismatch')

    def cancel(self, flush=True):
        with self.condition:
            if not self.closing:
                self.flush_on_stop = flush
                self.closing = True
        if self.process and self.process.poll() is None:
            try:
                self.send(dict(command='stop', flush=self.flush_on_stop))
            except (OSError, RuntimeError):
                pass
        with self.condition:
            self.condition.notify_all()

    def close(self):
        self.cancel()
        error = None
        if self.process:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                error = 'Native capture did not finish within the shutdown deadline'
                self.process.kill()
                self.process.wait(timeout=3)
            try:
                self.process.stdin.close()
            except (OSError, ValueError):
                pass
            if self.reader:
                self.reader.join(timeout=2)
                if self.reader.is_alive():
                    error = error or 'Native capture output did not drain before shutdown'
            self.process.stdout.close()
            if self.process.returncode and self.flush_on_stop:
                error = error or f'Native capture exited with status {self.process.returncode}'
        with self.condition:
            if error:
                self.info.update(status='error', error=error)
            elif self.info['status'] != 'error':
                self.info['status'] = 'stopped'
        if error and self.on_event:
            self.on_event(dict(event='recording_error', message=error))
