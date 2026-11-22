"""Companion turn scheduling over the shared desktop recorder."""
import time

from capture_core.inputs import CaptureRuntime


class CompanionRuntime(CaptureRuntime):
    def __init__(self, worker, folder, archive=None):
        args = worker.args
        super().__init__(folder, worker.stopping, worker.home,
            display=args.display, frames=args.frames,
            system_audio=not getattr(args, 'no_system_audio', False),
            microphone=not getattr(args, 'no_microphone', False),
            audio_language=getattr(args, 'audio_language', 'zh_CN'),
            audio_apps=getattr(args, 'audio_app', ()),
            archive=archive, archive_audio=not getattr(args, 'no_audio_archive', False),
            timestamp=worker.timestamp, inputs=worker,
            on_pause=lambda: worker.terminate_child(graceful=True))
        self.worker = worker
        self.resume_silent = False
        self.last_frame = 0
        self.last_model = 0
        self.turn_started = 0
        self.audio_before_pause = []
        self.last_saved = 0
        self.saved_pause = None

    def schedule(self):
        result = super().schedule()
        if getattr(self.worker.args, 'fixed_frequency', False):
            result.update(screen_interval_s=self.worker.args.interval, model_interval_s=self.worker.args.interval)
        return result

    def snapshot(self):
        return dict(super().snapshot(), audio_before_pause=list(self.audio_before_pause))

    def save_if_due(self):
        paused = not self.allowed()
        if paused != self.saved_pause or time.monotonic()-self.last_saved >= 1:
            self.worker.save()
            self.last_saved = time.monotonic()
            self.saved_pause = paused

    def close_inputs(self):
        for source, state, pending in super().close_inputs():
            self.worker.state[source] = dict(state, enabled=True)
            self.audio_before_pause.extend(pending)
        dropped = 0
        characters = sum(len(segment['text']) for segment in self.audio_before_pause)
        while len(self.audio_before_pause) > 200 or characters > 16000:
            characters -= len(self.audio_before_pause.pop(0)['text'])
            dropped += 1
        if dropped:
            gap = dict(reason='pause_transcript_overflow', dropped_segments=dropped)
            with self.state_lock:
                self.gaps.append(gap)
            self.record_runtime(dict(event='pause_transcript_overflow', **gap))

    def resume(self):
        if not super().resume():
            return False
        self.worker.frames.clear()
        return True

    def record_runtime(self, event):
        super().record_runtime(event)
        if event['event'] == 'monitoring_resumed':
            self.resume_silent = True
        if self.worker.log:
            self.worker.log.emit('runtime', event)

    def record_frame(self, path, captured_at):
        captured = super().record_frame(path, captured_at)
        if self.worker.log:
            self.worker.log.frame(path, captured_at, capture_record=captured)
        return captured

    def record_audio(self, source, epoch, event):
        super().record_audio(source, epoch, event)
        if self.worker.log:
            self.worker.log.audio_event(source, epoch, event)

    def ready(self):
        if not self.allowed():
            return False
        if self.sampler.error:
            raise RuntimeError(self.sampler.error)
        if not self.sampler.frames:
            return False
        note = bool(self.worker.pending_notes())
        microphone = bool(self.audio_view('microphone')['segments'])
        audio = microphone or bool(self.audio_view('system_audio')['segments'])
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
