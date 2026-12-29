"""Shared macOS capture lifecycle, local attention, and live input views."""
from collections import deque
from datetime import datetime, timezone
import os
import signal
import subprocess
import threading
import time
import uuid

from .adaptive import Adaptive
from .audio_bridge import AudioBridge, prepare_helper
from .system_bridge import SystemBridge, prepare_observer


AUDIO_SOURCES = {'system_audio': 'audio', 'microphone': 'microphone'}

def screen_capture_command(display, path):
    return ['/usr/sbin/screencapture', '-x', '-D', str(display), '-t', 'jpg', str(path)]


def check_screen_frame(path):
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError('No screenshot; check macOS Screen Recording permission')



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
        while self.frames and (clear or len(self.frames) > self.runtime.frames):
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
        while not self.closing and not self.runtime.stopping.is_set():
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
                    if not self.runtime.exclude_screen_bundle:
                        self.child = subprocess.Popen(screen_capture_command(self.runtime.display, image),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    child = self.child
                try:
                    if child:
                        child.wait(timeout=10)
                    elif not self.runtime.system.capture_screen(image, self.runtime.display,
                                                                self.runtime.exclude_screen_bundle):
                        continue
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait()
                    raise RuntimeError('Screen capture timed out') from None
                finally:
                    with self.condition:
                        self.child = None
                if not self.runtime.allowed():
                    image.unlink(missing_ok=True)
                    continue
                if child and child.returncode:
                    raise RuntimeError('Screen capture failed; check screen recording permission')
                check_screen_frame(image)
                captured_at = self.runtime.timestamp()
                if not self.runtime.exclude_screen_bundle:
                    self.runtime.record_frame(image, captured_at)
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
                    changed = self.last_pixels is None or any(a//8 != b//8 for a, b in zip(pixels, self.last_pixels))
                    if self.runtime.exclude_screen_bundle:
                        self.runtime.record_frame(image, captured_at, changed)
                    if changed:
                        self.last_changed = self.sequence
                    self.last_pixels = pixels
                    if difference >= 0.015 and self.runtime.adaptive.snapshot()['scores']['screen'] < 35:
                        self.runtime.adaptive.boost('screen', 65, 5)
                    self.frames.append((image, captured_at))
                    self._prune()
                    self.last_capture = time.monotonic()
                    self.last_ms = round((self.last_capture-begin)*1000)
                    self.condition.notify_all()
            except Exception as error:
                if self.runtime.allowed():
                    self.error = str(error)
                self.runtime.stopping.wait(0.1)

    def close(self):
        self.closing = True
        self.pause()
        if self.thread.ident is not None:
            self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError('Frame sampler did not stop')


class CaptureRuntime:
    def __init__(self, folder, stopping, helper_home, *, display=1, screen=True,
                 system_audio=False, microphone=False, frames=2, audio_language='zh_CN',
                 audio_apps=(), archive=None, archive_audio=True, max_screen_interval=None,
                 timestamp=None, inputs=None, on_pause=None, fixed_screen_interval=None, exclude_screen_bundle=None):
        self.stopping = stopping
        self.helper_home = helper_home
        self.display = display
        self.screen = screen
        self.frames = frames
        self.audio_language = audio_language
        self.audio_apps = audio_apps
        self.archive = archive
        self.archive_audio = archive_audio
        self.max_screen_interval = max_screen_interval
        self.fixed_screen_interval = fixed_screen_interval
        self.exclude_screen_bundle = exclude_screen_bundle
        self.timestamp = timestamp or (lambda: datetime.now(timezone.utc).isoformat(timespec='milliseconds'))
        self.inputs = inputs if inputs is not None else self
        if inputs is None:
            self.audio = None
            self.microphone = None
        self.on_pause = on_pause
        self.enabled = dict(screen=screen, system_audio=system_audio, microphone=microphone)
        self.pause = threading.Event()
        self.pause.set()
        self.interrupt = Interrupt(stopping, self.pause)
        self.adaptive = Adaptive()
        for channel, enabled in self.enabled.items():
            if not enabled:
                self.adaptive.disable(channel)
        self.system = None
        self.sampler = Sampler(self, folder)
        self.gaps = deque(maxlen=32)
        self.open_gap = None
        self.suspended_at = 0
        self.generation = 0
        self.state_lock = threading.RLock()
        self.last_voice_seen = dict(system_audio=0, microphone=0)
        self.last_watcher_restart = 0
        self.last_audio_control = 0
        self.audio_executable = None

    def start(self, capture=True):
        self.system = SystemBridge(prepare_observer(self.helper_home), self.on_system)
        self.system.interruption = self.stopping
        self.system.start(timeout=10)
        if capture and self.screen:
            self.sampler.thread.start()

    def on_system(self, state):
        if not state.get('known') or state.get('pause_reasons'):
            self.suspend(state.get('pause_reasons') or ['system_state_unknown'])
        elif state.get('idle_seconds', 100) < 0.75:
            self.adaptive.boost('screen', 75)

    def suspend(self, reasons):
        with self.state_lock:
            new_gap = self.open_gap is None
            if new_gap:
                self.generation += 1
                self.suspended_at = time.monotonic()
                self.open_gap = dict(start_at=self.timestamp(), reasons=list(reasons))
            gap = dict(self.open_gap)
            self.pause.set()
            if self.on_pause:
                self.on_pause()
            self.cancel_inputs(flush=False)
            if new_gap:
                self.record_runtime(dict(event='monitoring_paused', **gap))

    def cancel_inputs(self, flush=True):
        self.sampler.pause()
        for attribute in AUDIO_SOURCES.values():
            bridge = getattr(self.inputs, attribute)
            if bridge:
                bridge.cancel(flush=flush)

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
        if not self.allowed():
            return
        captured = time.monotonic()
        for source, attribute in AUDIO_SOURCES.items():
            bridge = getattr(self.inputs, attribute)
            if not bridge:
                continue
            state = bridge.snapshot()
            if state.get('status') == 'error' and self.allowed():
                raise RuntimeError(state.get('error') or source+' capture failed')
            if state.get('speech_detected'):
                if captured-self.last_voice_seen[source] > 2:
                    self.adaptive.boost(source, 85)
                self.last_voice_seen[source] = captured

    def recover_watcher(self):
        if not self.system or self.stopping.is_set():
            return
        failed = self.system.info.get('status') == 'error' or time.monotonic()-self.system.last_update > 3
        if not failed or time.monotonic()-self.last_watcher_restart < 5:
            return
        self.last_watcher_restart = time.monotonic()
        self.suspend(['system_state_unknown'])
        self.system.close()
        self.system = SystemBridge(prepare_observer(self.helper_home), self.on_system)
        self.system.interruption = self.stopping
        self.system.start(timeout=10)

    def schedule(self):
        result = self.adaptive.snapshot()
        if self.fixed_screen_interval is not None:
            result['screen_interval_s'] = self.fixed_screen_interval
        elif self.max_screen_interval is not None:
            result['screen_interval_s'] = min(result['screen_interval_s'], self.max_screen_interval)
        return result

    def snapshot(self):
        system = self.system.snapshot() if self.system else dict(known=False, pause_reasons=['starting'])
        with self.state_lock:
            open_gap = dict(self.open_gap) if self.open_gap else None
            gaps = list(self.gaps)
        reasons = system.get('pause_reasons') or ([] if not self.pause.is_set() else
            (open_gap['reasons'] if open_gap else ['resuming']))
        if open_gap:
            gaps.append(open_gap)
        return dict(user_enabled=not self.stopping.is_set(), monitoring=self.allowed(),
            pause_reasons=reasons, system_state=system, adaptive=self.schedule(),
            monitoring_gaps=gaps, frames_captured=self.sampler.sequence)

    def close_inputs(self):
        results, errors = [], []
        for source, attribute in AUDIO_SOURCES.items():
            bridge = getattr(self.inputs, attribute)
            if not bridge:
                continue
            try:
                bridge.close()
                results.append((source, bridge.snapshot(), bridge.export_pending()))
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                errors.append(error)
            finally:
                setattr(self.inputs, attribute, None)
        if errors:
            raise errors[0]
        return results

    def resume(self):
        if not self.system:
            return False
        with self.state_lock:
            if not self._may_resume():
                return False
        self.close_inputs()
        with self.state_lock:
            if not self._may_resume():
                return False
            self.pause.clear()
            gap = self.open_gap
            if gap:
                gap['end_at'] = self.timestamp()
                self.gaps.append(gap)
                self.open_gap = None
                self.record_runtime(dict(event='monitoring_resumed', gap=gap))
            for channel in self.enabled:
                self.adaptive.boost(channel, 75)
            self.sampler.error = None
            self.sampler.request()
            return True

    def _may_resume(self):
        state = self.system.snapshot()
        return (state.get('known') and not state.get('pause_reasons') and not self.stopping.is_set()
            and (not self.open_gap or getattr(self.system, 'last_update', float('inf')) > self.suspended_at))

    def ensure_inputs(self):
        missing = [(source, attribute) for source, attribute in AUDIO_SOURCES.items()
                   if self.enabled[source] and not getattr(self.inputs, attribute)]
        if not missing:
            return
        if self.audio_executable is None:
            self.audio_executable = prepare_helper(self.helper_home)
        for source, attribute in missing:
            if not self.allowed():
                raise InterruptedError('System paused')
            bridge = AudioBridge(self.audio_executable, language=self.audio_language,
                source=source, display=self.display, apps=self.audio_apps if source == 'system_audio' else (),
                on_safety_pause=self.suspend)
            bridge.interruption = self.interrupt
            setattr(self.inputs, attribute, bridge)
            if self.archive:
                bridge.on_event = lambda event, source=source, epoch=bridge.capture_epoch: self.record_audio(source, epoch, event)
                if self.archive_audio:
                    bridge.argv.extend(['--record-dir', str(self.archive.audio_directory(source, bridge.capture_epoch))])
            bridge.start()
            if not self.allowed():
                raise InterruptedError('System paused')

    def audio_controls(self):
        if time.monotonic()-self.last_audio_control < 1:
            return
        self.last_audio_control = time.monotonic()
        scores = self.schedule()['scores']
        for source, attribute in AUDIO_SOURCES.items():
            bridge = getattr(self.inputs, attribute)
            if bridge:
                bridge.set_attention(scores[source])

    def record_runtime(self, event):
        if self.archive:
            self.archive.emit('runtime', event)

    def record_frame(self, path, captured_at, changed=None):
        if self.archive:
            if changed is None:
                return self.archive.frame(path, captured_at)
            return self.archive.frame(path, captured_at, changed=changed)

    def record_audio(self, source, epoch, event):
        if self.archive:
            self.archive.audio_event(source, epoch, event)

    def audio_view(self, source, max_segments=200):
        """The bounded real-time view of the same events written to the archive."""
        attribute = AUDIO_SOURCES[source]
        bridge = getattr(self.inputs, attribute)
        if bridge:
            return bridge.pending(max_segments=max_segments)
        return dict(status=dict(enabled=False, status='disabled'), segments=[], gaps=[])

    def acknowledge_audio(self, source, view):
        attribute = AUDIO_SOURCES[source]
        bridge = getattr(self.inputs, attribute)
        if bridge and view.get('capture_epoch') == bridge.capture_epoch:
            bridge.acknowledge(view)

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
