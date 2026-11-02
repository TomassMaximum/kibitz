"""Safety gate, independent bounded frame sampler, and continuous scheduling."""
from collections import deque
from datetime import datetime
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import uuid

from adaptive import Adaptive
from audio_bridge import AudioBridge, prepare_helper
from system_bridge import SystemBridge, prepare_observer


class Interrupt:
    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event.is_set() for event in self.events)

    def wait(self, timeout):
        until = time.monotonic() + timeout
        while not self.is_set() and time.monotonic() < until:
            self.events[0].wait(min(0.05, max(0, until-time.monotonic())))
        return self.is_set()


class Sampler:
    def __init__(self, runtime, folder):
        self.runtime, self.folder = runtime, folder
        self.condition = threading.Condition(threading.RLock())
        self.frames = deque()
        self.leases = set()
        self.child = None
        self.force = True
        self.closing = False
        self.sequence = 0
        self.last_pixels = None
        self.last_changed = 0
        self.last_capture = 0
        self.last_started = 0
        self.last_ms = 0
        self.error = None
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def request(self):
        with self.condition:
            self.force = True
            self.condition.notify_all()

    def pause(self):
        with self.condition:
            if self.child and self.child.poll() is None:
                try:
                    os.killpg(self.child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self._prune(clear=True)
            self.last_pixels = None
            self.force = True
            self.condition.notify_all()

    def _prune(self, clear=False):
        while self.frames and (clear or len(self.frames) > self.runtime.worker.args.frames):
            frame = self.frames.popleft()
            if frame[0] not in self.leases:
                frame[0].unlink(missing_ok=True)

    def acquire(self):
        with self.condition:
            if self.error:
                raise RuntimeError(self.error)
            selected = list(self.frames)
            self.leases.update(path for path, _ in selected)
            return selected, self.sequence

    def release(self, selected):
        with self.condition:
            current = {p for p, _ in self.frames}
            for path, _ in selected:
                self.leases.discard(path)
                if path not in current:
                    path.unlink(missing_ok=True)

    def loop(self):
        while not self.closing and not self.runtime.worker.stopping.is_set():
            try:
                self.runtime.health()
                interval = self.runtime.schedule()['screen_interval_s']
                with self.condition:
                    due = self.force or time.monotonic()-self.last_started >= interval
                    if not self.runtime.allowed() or not due:
                        self.condition.wait(0.1)
                        continue
                    self.force = False
                    image = self.folder / (uuid.uuid4().hex + '.jpg')
                    begin = time.monotonic()
                    self.last_started = begin
                    self.child = subprocess.Popen(['/usr/sbin/screencapture', '-x', '-D',
                        str(self.runtime.worker.args.display), '-t', 'jpg', str(image)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    child = self.child
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait()
                    raise RuntimeError('Screen capture timed out') from None
                finally:
                    with self.condition:
                        self.child = None
                if not self.runtime.allowed():
                    image.unlink(missing_ok=True)
                    continue
                if child.returncode or not image.exists() or not image.stat().st_size:
                    raise RuntimeError('Screen capture failed; check screen recording permission')
                captured_at = self.runtime.worker.timestamp()
                pixels = self.runtime.system.fingerprint(image)
                with self.condition:
                    if not self.runtime.allowed():
                        image.unlink(missing_ok=True)
                        continue
                    if len(pixels) != 576:
                        raise RuntimeError('Screen change detector unavailable')
                    difference = (sum(abs(a-b) for a, b in zip(pixels, self.last_pixels))/576/255
                                  if self.last_pixels is not None else 1)
                    self.sequence += 1
                    if self.last_pixels is None or any(a//8 != b//8 for a, b in zip(pixels, self.last_pixels)):
                        self.last_changed = self.sequence
                    self.last_pixels = pixels
                    if difference >= 0.015 and self.runtime.adaptive.snapshot()['scores']['screen'] < 35:
                        self.runtime.adaptive.boost('screen', 65, 5)
                    self.runtime.worker.log_frame(image, captured_at)
                    self.frames.append((image, captured_at))
                    self._prune()
                    self.last_capture = time.monotonic()
                    self.last_ms = round((self.last_capture-begin)*1000)
                    self.condition.notify_all()
            except Exception as error:
                if self.runtime.allowed():
                    self.error = str(error)
                self.runtime.worker.stopping.wait(0.1)

    def close(self):
        self.closing = True
        self.pause()
        if self.thread.ident is not None:
            self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError('Frame sampler did not stop')


class CompanionRuntime:
    def __init__(self, worker, folder):
        self.worker = worker
        self.pause = threading.Event()
        self.pause.set()  # Fail closed until the first native snapshot is known.
        self.interrupt = Interrupt(worker.stopping, self.pause)
        self.adaptive = Adaptive()
        for name, flag in [('system_audio', 'no_system_audio'), ('microphone', 'no_microphone')]:
            if getattr(worker.args, flag, False):
                self.adaptive.disable(name)
        self.system = None
        self.sampler = Sampler(self, folder)
        self.gaps = deque(maxlen=32)
        self.open_gap = None
        self.suspended_at = 0
        self.resume_silent = False
        self.generation = 0
        self.last_frame = 0
        self.last_model = 0
        self.turn_started = 0
        self.last_audio_control = 0
        self.last_idle = None
        self.last_audio_seq = dict(system_audio=0, microphone=0)
        self.last_voice_seen = dict(system_audio=0, microphone=0)
        self.audio_before_pause = []
        self.resource_lock = threading.RLock()
        self.last_watcher_restart = 0
        self.audio_executable = None
        self.last_saved = 0
        self.saved_pause = None

    def start(self, capture=True):
        self.system = SystemBridge(prepare_observer(self.worker.home), self.on_system)
        self.system.start(timeout=10)
        if capture:
            self.sampler.thread.start()

    def on_system(self, state):
        if not state.get('known') or state.get('pause_reasons'):
            self.suspend(state.get('pause_reasons') or ['system_state_unknown'])
        elif state.get('idle_seconds', 100) < 0.75:
            self.adaptive.boost('screen', 75)

    def suspend(self, reasons):
        new_gap = self.open_gap is None
        if self.open_gap is None:
            self.generation += 1
            self.suspended_at = time.monotonic()
            self.open_gap = dict(start_at=self.worker.timestamp(), reasons=list(reasons))
        self.pause.set()
        self.worker.terminate_child(graceful=True)
        self.sampler.pause()
        for bridge in (self.worker.audio, self.worker.microphone):
            if bridge:
                bridge.cancel(flush=False)
        if new_gap and self.worker.log:
            self.worker.log.emit('runtime', dict(event='monitoring_paused', **self.open_gap))

    def allowed(self):
        if self.interrupt.is_set() or not self.system:
            return False
        state = self.system.snapshot()
        return state.get('known') is True and not state.get('pause_reasons')

    def health(self):
        if self.system:
            state = self.system.snapshot()
            if not state.get('known') or state.get('pause_reasons'):
                self.suspend(state.get('pause_reasons') or ['system_state_unknown'])
        if self.allowed():
            for name, bridge in [('system_audio', self.worker.audio), ('microphone', self.worker.microphone)]:
                if bridge and bridge.snapshot().get('speech_detected'):
                    now = time.monotonic()
                    if now-self.last_voice_seen[name] > 2:
                        self.adaptive.boost(name, 85)
                    self.last_voice_seen[name] = now

    def recover_watcher(self):
        if not self.system or self.worker.stopping.is_set():
            return
        failed = self.system.info.get('status') == 'error' or time.monotonic()-self.system.last_update > 3
        if not failed or time.monotonic()-self.last_watcher_restart < 5:
            return
        self.last_watcher_restart = time.monotonic()
        self.suspend(['system_state_unknown'])
        self.system.close()
        self.system = SystemBridge(prepare_observer(self.worker.home), self.on_system)
        self.system.start(timeout=10)

    def schedule(self):
        result = self.adaptive.snapshot()
        if getattr(self.worker.args, 'fixed_frequency', False):
            result.update(screen_interval_s=self.worker.args.interval, model_interval_s=self.worker.args.interval)
        return result

    def snapshot(self):
        system = self.system.snapshot() if self.system else dict(known=False, pause_reasons=['starting'])
        reasons = system.get('pause_reasons') or ([] if not self.pause.is_set() else
            (self.open_gap['reasons'] if self.open_gap else ['resuming']))
        return dict(user_enabled=not self.worker.stopping.is_set(), monitoring=self.allowed(),
            pause_reasons=reasons, system_state=system, adaptive=self.schedule(),
            monitoring_gaps=list(self.gaps)+([dict(self.open_gap)] if self.open_gap else []),
            audio_before_pause=list(self.audio_before_pause),
            frames_captured=self.sampler.sequence)

    def save_if_due(self):
        paused = not self.allowed()
        if paused != self.saved_pause or time.monotonic()-self.last_saved >= 1:
            self.worker.save()
            self.last_saved = time.monotonic()
            self.saved_pause = paused

    def close_inputs(self):
        # Only the main worker creates/destroys bridges. The watcher only cancels.
        for attribute in ('audio', 'microphone'):
            bridge = getattr(self.worker, attribute)
            if bridge:
                try:
                    bridge.close()
                    self.worker.state['system_audio' if attribute == 'audio' else 'microphone'] = dict(
                        bridge.snapshot(), enabled=True)
                    self.audio_before_pause.extend(bridge.export_pending())
                    dropped = 0
                    characters = sum(len(s['text']) for s in self.audio_before_pause)
                    while len(self.audio_before_pause) > 200 or characters > 16000:
                        characters -= len(self.audio_before_pause.pop(0)['text'])
                        dropped += 1
                    if dropped:
                        self.gaps.append(dict(reason='pause_transcript_overflow', dropped_segments=dropped))
                finally:
                    setattr(self.worker, attribute, None)

    def resume(self):
        state = self.system.snapshot()
        if not state.get('known') or state.get('pause_reasons') or self.worker.stopping.is_set():
            return False
        if self.open_gap and getattr(self.system, 'last_update', float('inf')) <= self.suspended_at:
            return False
        self.close_inputs()
        self.worker.frames.clear()
        self.pause.clear()
        if self.open_gap:
            self.open_gap['end_at'] = self.worker.timestamp()
            if self.worker.log:
                self.worker.log.emit('runtime', dict(event='monitoring_resumed', gap=self.open_gap))
            self.gaps.append(self.open_gap)
            self.open_gap = None
            self.resume_silent = True
        for channel in ('screen', 'system_audio', 'microphone'):
            self.adaptive.boost(channel, 75)
        self.sampler.error = None
        self.sampler.request()
        return True

    def ensure_inputs(self):
        enabled = [('system_audio', 'audio', not self.worker.args.no_system_audio),
                   ('microphone', 'microphone', not self.worker.args.no_microphone)]
        if not any(on for _, _, on in enabled):
            return
        if all(not on or getattr(self.worker, attribute) for _, attribute, on in enabled):
            return
        if self.audio_executable is None:
            self.audio_executable = prepare_helper(self.worker.home)
        executable = self.audio_executable
        for name, attribute, on in enabled:
            if not on or getattr(self.worker, attribute):
                continue
            if not self.allowed():
                raise InterruptedError('System paused')
            bridge = AudioBridge(executable, language=self.worker.args.audio_language,
                source=name, display=self.worker.args.display,
                apps=self.worker.args.audio_app if name == 'system_audio' else [],
                on_safety_pause=self.suspend)
            setattr(self.worker, attribute, bridge)
            if self.worker.log:
                log = self.worker.log
                bridge.on_event = lambda event, source=name, epoch=bridge.capture_epoch: log.audio_event(source, epoch, event)
                if not getattr(self.worker.args, 'no_audio_archive', False):
                    bridge.argv.extend(['--record-dir', str(log.audio_directory(name, bridge.capture_epoch))])
            bridge.start()
            if not self.allowed():
                raise InterruptedError('System paused')

    def ready(self):
        if not self.allowed():
            return False
        if self.sampler.error:
            raise RuntimeError(self.sampler.error)
        if not self.sampler.frames:
            return False
        note = bool(self.worker.pending_notes())
        microphone = bool(self.worker.microphone and self.worker.microphone.pending()['segments'])
        audio = microphone or bool(self.worker.audio and self.worker.audio.pending()['segments'])
        elapsed = time.monotonic()-self.last_model
        pending_reply = bool(microphone and self.worker.notebook and self.worker.notebook.pending())
        # Audio-only triggers batch ordinary speech; a pending spoken answer takes priority.
        audio_interval = 1 if pending_reply else min(10, max(5, self.schedule()['model_interval_s']))
        if note or (audio and elapsed >= audio_interval):
            if time.monotonic()-self.sampler.last_capture > 1:
                self.sampler.request()
                return False
            return True
        due = elapsed >= self.schedule()['model_interval_s'] and (
            self.last_model == 0 or self.sampler.last_changed > self.last_frame or elapsed >= 300
            or getattr(self.worker.args, 'fixed_frequency', False))
        if due and self.last_model and self.sampler.sequence <= self.last_frame:
            self.sampler.request()
            return False
        return due

    def after_reply(self, reply, sequence, consumed=()):
        if reply.get('attention') is None:
            raise ValueError('Adaptive observation must return three attention scores')
        self.adaptive.recommend(reply['attention'], self.turn_started or None, consumed)
        self.last_frame = sequence
        self.last_model = self.turn_started or time.monotonic()
        self.resume_silent = False
        self.audio_before_pause.clear()

    def audio_controls(self):
        if time.monotonic()-self.last_audio_control < 1:
            return
        self.last_audio_control = time.monotonic()
        scores = self.schedule()['scores']
        for name, bridge in [('system_audio', self.worker.audio), ('microphone', self.worker.microphone)]:
            if bridge:
                bridge.set_attention(scores[name])

    def close(self):
        self.pause.set()
        try:
            self.sampler.close()
        finally:
            try:
                self.close_inputs()
            finally:
                if self.system:
                    self.system.close()
