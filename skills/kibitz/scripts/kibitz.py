#!/usr/bin/env python3
"""macOS companion: screen + system/microphone speech -> OpenClaw -> notification and voice."""
import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from zoneinfo import ZoneInfo
CAPTURE_SCRIPTS = Path(__file__).resolve().parents[2] / 'capture' / 'scripts'
if not (CAPTURE_SCRIPTS / 'capture_core').is_dir():
    raise SystemExit('Install the capture skill beside kibitz in the same skills directory.')
sys.path.insert(0, str(CAPTURE_SCRIPTS))

from capture_core.adaptive import attention as validate_attention
from capture_core.archive import CaptureArchive
from capture_core.audio_bridge import AudioBridge, prepare_helper
from capture_core.inputs import check_screen_frame, screen_capture_command
from agent_backend import (command as agent_command, parameters as agent_parameters,
                           parse_envelope as parse_agent_envelope, session_key)
from gateway_transport import GatewayTransport
from companion_runtime import CompanionRuntime
from run_log import RunLog, rebuild as rebuild_report, feedback as record_feedback
from activity_notebook import Notebook

SCRIPT = Path(__file__).resolve()
PROMPT = SCRIPT.parent.parent / 'references' / 'companion.md'
SESSION_PROMPT = SCRIPT.parent.parent / 'references' / 'session.md'
DEFAULT_CONTEXT = SCRIPT.parent.parent / 'references' / 'context.md'
NOTEBOOK_PROMPT = SCRIPT.parent.parent / 'references' / 'notebook.md'
DEFAULT_MODEL = 'deepseek/deepseek-v4-flash'
DEFAULT_WORKSPACE = Path('~/.openclaw/workspace').expanduser()
DEFAULT_VOICE = 'Tingting'
MAX_ACTIVITY_NOTES = 8000


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='milliseconds')


def write_json(path, value):
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.chmod(0o600)
    temp.replace(path)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


@contextmanager
def control(home):
    with (home / 'control.lock').open('a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def running(home):
    with (home / 'run.lock').open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            try:
                return json.loads(handle.read())
            except json.JSONDecodeError:
                return {'starting': True}
        return None


def parse_json(text):
    text = text.strip()
    if text.startswith('```'):
        lines = text.splitlines()
        text = '\n'.join(lines[1:-1]).strip() if lines[-1] == '```' else text
    result = json.loads(text)
    if not isinstance(result, dict):
        raise ValueError('Expected a JSON object')
    return result


def parse_reply(text):
    reply = parse_json(text)
    # Silent turns are expressed as an empty comment; models sometimes drop the key
    # entirely, so treat a missing/None comment as an empty string.
    if reply.get('comment') is None:
        reply['comment'] = ''
    if not isinstance(reply.get('summary'), str) or not isinstance(reply.get('comment'), str):
        raise ValueError('Model must return string summary and comment')
    if type(reply.get('screen_changed')) is not bool:
        raise ValueError('Model must return boolean screen_changed')
    if reply.get('interest') not in ('low', 'normal', 'high'):
        raise ValueError('Model interest must be low, normal or high')
    if 'notebook_update' not in reply:
        if not isinstance(reply.get('activity_notes'), str):
            raise ValueError('Model must return notebook_update or legacy string activity_notes')
        if len(reply['activity_notes']) > MAX_ACTIVITY_NOTES:
            raise ValueError('Activity notes exceed 8000 characters; model must consolidate them')
    result = {'summary': reply['summary'][:1000], 'comment': reply['comment'].strip()[:160],
            'activity_notes': reply.get('activity_notes', ''),
            'screen_changed': reply['screen_changed'], 'interest': reply['interest']}
    if 'attention' in reply:
        result['attention'] = validate_attention(reply['attention'])
    for field in ('frame_observations', 'decision', 'notebook_update', 'dialogue'):
        if field in reply:
            result[field] = reply[field]
    return result


def validate_observations(reply, frames):
    observations = reply.get('frame_observations')
    if not isinstance(observations, list) or len(observations) != len(frames):
        raise ValueError('Model must report one observation for each supplied frame')
    expected = {item['frame_id'] for item in frames}
    actual = []
    for item in observations:
        if not isinstance(item, dict) or item.get('status') not in ('read', 'unavailable'):
            raise ValueError('Frame observation must declare read/unavailable status')
        actual.append(item.get('frame_id'))
        for field in ('observed', 'visible_text', 'uncertainties'):
            if not isinstance(item.get(field), str):
                raise ValueError('Frame observation must include observed/visible_text/uncertainties strings')
    if len(set(actual)) != len(actual) or set(actual) != expected:
        raise ValueError('Model frame identifiers do not match supplied frames')
    decision = reply.get('decision')
    if not isinstance(decision, dict) or decision.get('action') not in ('comment', 'silent', 'research', 'ask'):
        raise ValueError('Model must return a brief decision summary')
    if not isinstance(decision.get('basis'), str) or not isinstance(decision.get('evidence'), list):
        raise ValueError('Decision must include basis and evidence identifiers')
    if not all(isinstance(item, str) for item in decision['evidence']):
        raise ValueError('Decision evidence identifiers must be strings')


class SpeechPacer:
    """One credit/minute, at most two saved; only high-interest events can burst."""
    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.started = self.updated = self.clock()
        self.credits = 2.0
        self.emitted = deque()

    def snapshot(self):
        current = self.clock()
        self.credits = min(2.0, self.credits + max(0, current - self.updated) / 60)
        self.updated = current
        while self.emitted and current - self.emitted[0] >= 300:
            self.emitted.popleft()
        return dict(target_per_minute=1, available_credits=round(self.credits, 3),
                    comments_last_60s=sum(current - stamp < 60 for stamp in self.emitted),
                    seconds_since_last_comment=(round(current - self.emitted[-1], 1)
                                                if self.emitted else None),
                    max_saved_credits=2)

    def suppression(self, interest):
        stats = self.snapshot()
        if self.credits < 1:
            return 'speech_budget'
        if interest != 'high' and stats['seconds_since_last_comment'] is not None:
            if self.clock() - self.emitted[-1] < 60:
                return 'ordinary_spacing'
        return None

    def record(self):
        self.snapshot()
        self.credits -= 1
        self.emitted.append(self.clock())


def notification_command(text):
    return ['/usr/bin/osascript', '-e', 'on run argv', '-e',
            'display notification (item 1 of argv) with title (item 2 of argv)',
            '-e', 'end run', text, 'Kibitz · 小爪']


def speech_command(text, voice=DEFAULT_VOICE):
    return ['/usr/bin/say', '-v', voice, '--', text]


def present_comment(text, runner, *, no_speech=False, voice=DEFAULT_VOICE):
    """Deliver the same comment to notification and local speech, without a queue."""
    result = dict(notification_error=None, speech_error=None)
    channels = [('notification_error', notification_command(text), 10)]
    if not no_speech:
        channels.append(('speech_error', speech_command(text, voice), 30))
    for field, argv, timeout in channels:
        try:
            runner(argv, timeout=timeout)
        except InterruptedError:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            result[field] = str(error)
    return result


class Worker:
    def __init__(self, args, home):
        self.args, self.home = args, home
        self.stopping = threading.Event()
        self.interruption = self.stopping
        self.runtime = None
        self.event_lock = threading.RLock()
        self.child = None
        self.history = deque(maxlen=12)
        self.pacer = SpeechPacer()
        self.frames = deque()
        self.active_request = None
        self.gateway = None
        self.transport = getattr(args, 'agent_transport', 'sdk')
        self.audio = None
        self.microphone = None
        self.log = None
        self.turn_id = None
        self.observation = {}
        self.observation_frames = []
        self.notebook = None
        self.legacy_activity_notes = ''
        self.reply_listen_until = 0
        self.question_to_deliver = None
        self.question_registered = False
        self.presentation_status = None
        self.state = dict(running=True, monitoring=False, pid=os.getpid(), started_at=now(),
                          model=args.model, interval=args.interval, display=args.display,
                          frames=args.frames, timeout=args.timeout, no_notify=args.no_notify,
                          no_speech=args.no_speech, voice=args.voice,
                          speech_enabled=not (args.no_notify or args.no_speech),
                          backend='openclaw-agent', agent=args.agent,
                          agent_transport=self.transport,
                          session_key=session_key(args.agent, args.session_key),
                          workspace=str(args.workspace),
                          cycles=0, comments=0, failures=0, summary='', activity_notes='',
                          last_comment='',
                          last_error=None, notification_error=None, speech_error=None)
        self.state['system_audio'] = dict(enabled=not getattr(args, 'no_system_audio', False),
                                         status='disabled' if getattr(args, 'no_system_audio', False) else 'pending', microphone=False)
        self.state['microphone'] = dict(enabled=not getattr(args, 'no_microphone', False),
                                       status='disabled' if getattr(args, 'no_microphone', False) else 'pending', source='microphone')

    timestamp = staticmethod(now)

    def enable_notebook(self):
        self.notebook = Notebook(self.home, self.state['session_key'])
        previous = read_json(self.home/'state.json')
        if previous.get('session_key') == self.state['session_key'] and not self.notebook.data['threads']:
            self.legacy_activity_notes = previous.get('activity_notes', '')
        self.update_notebook_status()

    def update_notebook_status(self):
        self.state.update(notebook_path=str(self.notebook.path),
                          notebook_revision=self.notebook.data['revision'],
                          activity_threads=len(self.notebook.data['threads']),
                          pending_questions=[q['id'] for q in self.notebook.pending()])

    def register_spoken_question(self):
        if not self.question_to_deliver or not self.notebook:
            return
        if not self.question_registered:
            self.question_registered = self.notebook.asked(self.question_to_deliver, now())
            self.update_notebook_status()
            if self.log:
                self.log.emit('dialogue', dict(event='question_submitted', question=self.question_to_deliver,
                              notebook_revision=self.notebook.data['revision']), self.turn_id)
        self.reply_listen_until = time.monotonic()+60
        if self.runtime:
            self.runtime.adaptive.boost('microphone', 90, 60)

    def log_frame(self, path, captured_at):
        return self.log.frame(path, captured_at) if self.log else None

    def terminate_child(self, graceful=False):
        if self.child and self.child.poll() is None:
            try:
                os.killpg(self.child.pid, signal.SIGTERM if graceful else signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stop(self, *_):
        self.stopping.set()
        try:
            write_json(self.home / 'intent.json', dict(enabled=False, updated_at=now()))
        except OSError:
            pass
        self.terminate_child(graceful=True)
        if self.runtime:
            self.runtime.cancel_inputs()
        else:
            if self.audio:
                self.audio.cancel()
            if self.microphone:
                self.microphone.cancel()

    def abort_agent(self, request_id):
        if self.gateway and not self.gateway.dispatched:
            self.state['abort_request_submitted'] = False
            return
        if self.gateway and self.gateway.abort(request_id):
            self.state['abort_request_submitted'] = True
            return
        argv = [self.args.openclaw, 'gateway', 'call', 'chat.abort', '--json',
                '--timeout', '3000', '--params', json.dumps(dict(
                    sessionKey=self.state['session_key'],
                    **({'runId': request_id} if self.transport == 'sdk' else {})))]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            self.state['abort_request_submitted'] = result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            self.state['abort_request_submitted'] = False

    def close_transport(self):
        if self.gateway:
            self.gateway.close()
            self.gateway = None

    def agent_turn(self, message):
        if self.runtime and not self.runtime.allowed():
            raise InterruptedError('System paused')
        started = time.monotonic()
        request_id = str(uuid.uuid4())
        policy = SESSION_PROMPT.read_text() + '\n\n' + PROMPT.read_text() + '\n\n' + NOTEBOOK_PROMPT.read_text()
        params = agent_parameters(self.args, policy + '\n\n' + message, policy)
        self.turn_id = request_id
        if self.log:
            if self.log.error:
                raise RuntimeError(self.log.error)
            self.log.request(request_id, params, self.observation, self.observation_frames)
        message_file = self.home / ('request-' + request_id + '.md')
        self.active_request = request_id
        self.state['active_agent_request'] = request_id
        self.save()
        try:
            if self.transport == 'sdk':
                if self.gateway is None:
                    self.gateway = GatewayTransport(self.args.openclaw, self.interruption)
                data, timing = self.gateway.request(params, request_id)
            else:
                message_file.write_text(params['message'])
                message_file.chmod(0o600)
                request_started = time.monotonic()
                output = self.command(agent_command(self.args, params, message_file),
                                      timeout=self.args.timeout + 10)
                data = parse_json(output)
                timing = dict(transport='cli', transport_startup_ms=None,
                              request_ms=round((time.monotonic() - request_started) * 1000))
        except BaseException:
            self.abort_agent(request_id)
            self.close_transport()
            raise
        finally:
            self.active_request = None
            self.state['active_agent_request'] = None
            message_file.unlink(missing_ok=True)
            self.save()
        if self.log:
            self.log.response(request_id, data)
        text, diagnostics = parse_agent_envelope(data, self.state['session_key'],
                                                 self.args.workspace)
        gateway_ms = data['result'].get('meta', {}).get('durationMs')
        timing.update(gateway_duration_ms=gateway_ms,
                      total_ms=round((time.monotonic() - started) * 1000))
        # Residual includes transport/dispatch/response handling, not just socket time.
        timing['outside_gateway_ms'] = (timing['request_ms'] - gateway_ms
            if isinstance(gateway_ms, (int, float)) else None)
        diagnostics['timing'] = timing
        self.state['agent_timing'] = timing
        reply = parse_reply(text)
        previous = read_json(self.home / 'session.json')
        diagnostics['session_changed'] = bool(previous.get('session_key') == diagnostics['session_key']
                                             and previous.get('session_id') != diagnostics['session_id'])
        self.state['agent_session'] = diagnostics
        self.state['usage'] = diagnostics.get('usage')
        write_json(self.home / 'session.json', diagnostics)
        return reply

    def pending_notes(self):
        inbox = self.home / 'inbox'
        return [(path, read_json(path)) for path in sorted(inbox.glob('*.json'))[:10]]

    def acknowledge_notes(self, notes):
        for path, _ in notes:
            path.unlink(missing_ok=True)
        self.state['last_notes_processed'] = [note['id'] for _, note in notes]

    def command(self, argv, timeout=60):
        if self.interruption.is_set():
            raise InterruptedError('Companion stopped')
        self.child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, start_new_session=True)
        if self.interruption.is_set():
            self.terminate_child()
        try:
            stdout, stderr = self.child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.terminate_child(graceful=True)
            try:
                self.child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                self.terminate_child()
                self.child.communicate()
            raise RuntimeError('Command timed out: ' + Path(argv[0]).name) from None
        finally:
            child, self.child = self.child, None
        if self.interruption.is_set():
            raise InterruptedError('Companion stopped')
        if child.returncode:
            # Provider stderr can contain auth details. Keep it out of logs/status.
            raise RuntimeError(f'{Path(argv[0]).name} exited with code {child.returncode}; '
                               'check its permissions/model configuration')
        return stdout

    def save(self):
        if self.runtime:
            self.state.update(self.runtime.snapshot())
        if self.audio:
            self.state['system_audio'] = dict(self.audio.snapshot(), enabled=True)
        if self.microphone:
            self.state['microphone'] = dict(self.microphone.snapshot(), enabled=True)
        self.state['updated_at'] = now()
        write_json(self.home / 'state.json', self.state)

    def event(self, event):
        with self.event_lock:
            self._event(event)

    def _event(self, event):
        if self.log:
            self.log.emit('runtime', event, self.turn_id)
        log = self.home / 'events.jsonl'
        if log.exists() and log.stat().st_size > 1_000_000:
            log.replace(self.home / 'events.previous.jsonl')
        with log.open('a') as handle:
            handle.write(json.dumps(dict(time=now(), **event), ensure_ascii=False) + '\n')

    def notify(self, text):
        self.presentation_status = dict(notification_submitted=False, speech_completed=False)
        def runner(argv, timeout):
            channel = 'speech' if argv[0] == '/usr/bin/say' else 'notification'
            if self.log:
                self.log.emit('presentation', dict(channel=channel, phase='started', text=text), self.turn_id)
            try:
                result = deliver(argv, timeout)
                self.presentation_status['speech_completed' if channel=='speech' else 'notification_submitted'] = True
                self.register_spoken_question()
                return result
            except BaseException as error:
                if self.log:
                    self.log.emit('presentation', dict(channel=channel, phase='failed', error=type(error).__name__), self.turn_id)
                raise
            finally:
                if self.log:
                    self.log.emit('presentation', dict(channel=channel, phase='finished'), self.turn_id)
        def deliver(argv, timeout):
            if (self.audio or self.microphone) and argv[0] == '/usr/bin/say':
                # Synthesize without playback; play inside the excluded capture process.
                with tempfile.TemporaryDirectory(prefix='speech-', dir=self.home) as folder:
                    path = Path(folder) / 'comment.aiff'
                    self.command(argv[:1] + ['-o', str(path)] + argv[1:], timeout=timeout)
                    if self.microphone:
                        self.microphone.set_suppressed(True)
                    try:
                        (self.audio or self.microphone).play(path, self.interruption, timeout=timeout)
                    finally:
                        if self.microphone:
                            self.stopping.wait(0.35)  # Let acoustic playback tails decay.
                            if not self.stopping.is_set() and not self.microphone.closing:
                                self.microphone.set_suppressed(False)
                return ''
            return self.command(argv, timeout=timeout)
        self.state.update(present_comment(text, runner,
                                          no_speech=self.args.no_speech, voice=self.args.voice))

    def cycle(self, folder):
        self.turn_id = None
        try:
            return self._logged_cycle(folder)
        except BaseException as error:
            if self.log:
                self.log.emit('turn_error', dict(error=str(error), error_type=type(error).__name__,
                              interrupted=isinstance(error, InterruptedError)), self.turn_id)
            raise

    def _logged_cycle(self, folder):
        if not self.runtime:
            return self._cycle(folder)
        selected, sequence = self.runtime.sampler.acquire()
        try:
            return self._cycle(folder, selected, sequence)
        finally:
            self.runtime.sampler.release(selected)

    def _cycle(self, folder, selected=None, sequence=None):
        started = time.monotonic()
        self.question_registered = False
        expired = []
        resumed = bool(self.runtime and self.runtime.resume_silent)
        if selected is not None:
            if not selected or not self.runtime.allowed():
                raise InterruptedError('No current unlocked frame')
            expired = [str(p) for p, _ in self.frames if p not in {p for p, _ in selected}]
            self.frames = deque(selected)
            captured_at = selected[-1][1]
            capture_ms = self.runtime.sampler.last_ms
        else:
            image = folder / (uuid.uuid4().hex + '.jpg')
            self.command(screen_capture_command(self.args.display, image), timeout=10)
            check_screen_frame(image)
            captured_at = now()
            self.log_frame(image, captured_at)
            self.frames.append((image, captured_at))
            while len(self.frames) > self.args.frames:
                path, _ = self.frames.popleft()
                path.unlink(missing_ok=True)
                expired.append(str(path))
            capture_ms = round((time.monotonic() - started) * 1000)
        context_file = self.home / 'context.md'
        context = context_file.read_text() if context_file.exists() else DEFAULT_CONTEXT.read_text()
        notes = self.pending_notes()
        if self.runtime:
            audio_context = self.runtime.audio_view('system_audio')
            microphone_context = self.runtime.audio_view('microphone')
        else:
            disabled = dict(status=dict(enabled=False, status='disabled'), segments=[], gaps=[])
            audio_context = self.audio.pending() if self.audio else disabled
            microphone_context = self.microphone.pending() if self.microphone else disabled
        frame_records = [self.log.frame(path, stamp) for path, stamp in self.frames] if self.log else []
        self.observation_frames = frame_records
        message = ('Kibitz 内部观察事件。当前时间：' + now()
                   + '\n本轮回复只输出一个 JSON 对象，必须包含全部九个字段：summary、notebook_update（base_revision及局部changes，无进展changes=[]）、'
                     'screen_changed（布尔）、interest（low/normal/high）、comment（字符串，'
                     '无话可说填空字符串）、attention（screen、system_audio、microphone 三个0—100数值）、'
                     'frame_observations（逐张截图识别结果）、decision（简短决策摘要，不是内部思考）、'
                     'dialogue（ask为提问候选或null、answers为本轮口头回答关联）；不加 Markdown 或其他文字。\n')
        observation = {
            'startup_required': self.state['cycles'] == 0,
            'startup_only': False,
            'session_context': context[:12000],
            'user_notes': [note for _, note in notes],
            'previous_summary': self.state['summary'],
            'previous_activity_notes': self.state['activity_notes'],
            'last_observed_at': self.state.get('last_observed_at'),
            'system_audio': audio_context,
            'microphone': microphone_context,
            'recent_comments': list(self.history),
            'speaking_pace': self.pacer.snapshot(),
            'images_oldest_to_newest': [{'path': str(path), 'captured_at': stamp,
                                       'frame_id': frame_records[index]['frame_id'] if frame_records else 'F'+str(index+1)}
                                       for index, (path, stamp) in enumerate(self.frames)],
            'expired_image_paths': expired,
            'sampling': self.runtime.snapshot() if self.runtime else None,
            'resumed_after_pause': resumed,
        }
        if self.notebook:
            observation.pop('previous_activity_notes')
            observation['activity_notebook'] = self.notebook.snapshot()
            observation['legacy_activity_notes'] = self.legacy_activity_notes
            observation['conversation'] = dict(pending_questions=self.notebook.pending(),
                listening_for_reply=time.monotonic()<self.reply_listen_until,
                voice_reply_enabled=not self.args.no_microphone,
                note='口头回答来自麦克风转写；匹配待回答问题后更新对应线索，不必额外确认。')
        self.observation = observation
        message += json.dumps(observation, ensure_ascii=False)
        model_started = time.monotonic()
        if self.runtime:
            self.runtime.turn_started = model_started
        reply = self.agent_turn(message)
        if self.log:
            if self.log.error:
                raise RuntimeError(self.log.error)
            validate_observations(reply, frame_records)
        notebook_before = self.notebook.data['revision'] if self.notebook else None
        candidate = None
        ask = None
        if self.notebook:
            candidate = self.notebook.prepare(reply.get('notebook_update'), reply.get('dialogue'), observation)
            ask = reply['dialogue']['ask']
            if ask and reply['comment'] != ask['text']:
                raise ValueError('Question text must exactly match the notified/spoken comment')
        elif not reply['activity_notes'].strip():
            raise ValueError('Observation must return nonempty activity notes')
        if self.runtime:
            if not self.runtime.allowed():
                raise InterruptedError('Observation interrupted by system pause')
            if reply.get('attention') is None:
                raise ValueError('Adaptive observation must return three attention scores')
        if self.notebook:
            self.notebook.commit(candidate)
            self.update_notebook_status()
            if self.notebook.data['threads']:
                self.legacy_activity_notes = ''
        if self.runtime:
            consumed = [name for name, data in [('system_audio', audio_context),
                        ('microphone', microphone_context)] if data['segments']]
            self.runtime.after_reply(reply, sequence, consumed)
            self.runtime.acknowledge_audio('system_audio', audio_context)
            self.runtime.acknowledge_audio('microphone', microphone_context)
        else:
            if self.audio:
                self.audio.acknowledge(audio_context)
            if self.microphone:
                self.microphone.acknowledge(microphone_context)
        self.acknowledge_notes(notes)
        model_ms = round((time.monotonic() - model_started) * 1000)
        self.state.update(summary=reply['summary'], activity_notes=reply['activity_notes'] if not self.notebook else '',
                          last_observed_at=captured_at,
                          last_error=None, failures=0)
        comment = reply['comment']
        # Exact delivery duplicate guard; semantic decision remains with the model.
        duplicate = bool(comment and self.history and comment == self.history[-1]['text']
                         and self.history[-1].get('delivery') != 'failed')
        suppression = None
        if comment:
            if self.state['cycles'] == 0 or resumed:
                suppression = 'first_observation'
            elif ask and self.notebook.question_suppression(ask):
                suppression = self.notebook.question_suppression(ask)
            elif not ask and not reply['screen_changed'] and not audio_context['segments'] and not microphone_context['segments']:
                suppression = 'unchanged_screen'
            elif reply['interest'] == 'low' and not ask:
                suppression = 'low_interest'
            elif duplicate:
                suppression = 'duplicate'
            else:
                suppression = self.pacer.suppression(reply['interest'])
        if comment and suppression is None:
            self.pacer.record()
            history_entry = {'time': now(), 'text': comment}
            self.history.append(history_entry)
            self.state['last_comment'] = comment
            self.question_to_deliver = ask
            self.question_registered = False
            self.presentation_status = None
            try:
                if not self.args.no_notify:
                    self.notify(comment)
            finally:
                self.question_to_deliver = None
                history_entry['delivery'] = ('muted' if self.args.no_notify else
                    'submitted' if self.presentation_status and any(self.presentation_status.values()) else
                    'failed' if self.presentation_status is not None else 'attempted')
            self.state['comments'] += 1
        self.state['cycles'] += 1
        self.state['speaking_pace'] = self.pacer.snapshot()
        self.state['last_suppression'] = suppression
        elapsed_ms = round((time.monotonic() - started) * 1000)
        self.state.update(capture_ms=capture_ms, model_ms=model_ms, total_ms=elapsed_ms)
        if self.log:
            notebook_change = None
            if self.notebook:
                artifact = self.log.notebook_snapshot(self.notebook.snapshot())
                notebook_change = dict(base_revision=notebook_before, revision=self.notebook.data['revision'],
                    changes=reply['notebook_update']['changes'], answers=reply['dialogue']['answers'],
                    question_registered=self.question_registered if ask else False, artifact=artifact)
            self.log.emit('turn_result', dict(reply=reply, execution=dict(
                suppression=suppression, selected=bool(comment and suppression is None),
                notification_requested=bool(comment and suppression is None and not self.args.no_notify),
                speech_requested=bool(comment and suppression is None and not (self.args.no_notify or self.args.no_speech)),
                presentation_status=self.presentation_status if comment and suppression is None else None,
                notification_error=self.state['notification_error'], speech_error=self.state['speech_error'],
                speaking_pace=self.state['speaking_pace']), notebook=notebook_change, diagnostics=dict(
                usage=self.state.get('usage'), agent_timing=self.state.get('agent_timing'),
                attention=reply.get('attention'), sampling=self.runtime.snapshot() if self.runtime else None)), self.turn_id)
        self.event({'event': 'observation', 'comment': comment, 'duplicate': duplicate,
                    'summary': reply['summary'], 'activity_notes': reply['activity_notes'],
                    'audio_segment_ids': [segment['id'] for segment in audio_context['segments']],
                    'audio_gaps': audio_context['gaps'],
                    'microphone_segment_ids': [segment['id'] for segment in microphone_context['segments']],
                    'microphone_gaps': microphone_context['gaps'],
                    'screen_changed': reply['screen_changed'], 'interest': reply['interest'],
                    'agent_session_id': self.state['agent_session']['session_id'],
                    'usage': self.state.get('usage'),
                    'agent_timing': self.state.get('agent_timing'),
                    'attention': reply.get('attention'),
                    'sampling': self.runtime.snapshot() if self.runtime else None,
                    'suppression': suppression, 'speaking_pace': self.state['speaking_pace'],
                    'capture_ms': capture_ms, 'model_ms': model_ms, 'total_ms': elapsed_ms,
                    'notification_error': self.state['notification_error'],
                    'speech_error': self.state['speech_error'],
                    'speech_enabled': self.state['speech_enabled']})
        self.save()
        return dict(reply, comment=comment if suppression is None else '',
                    suppression=suppression)

    def run(self, once=False, initialize=False):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        with (self.home / 'run.lock').open('a+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Companion is already running') from None
            lock.seek(0)
            lock.truncate()
            lock.write(json.dumps({'pid': os.getpid(), 'started_at': self.state['started_at']}))
            lock.flush()
            self.enable_notebook()
            self.log = RunLog(self.home, dict(model=self.args.model, session_key=self.state['session_key'],
                workspace=str(self.args.workspace), fixed_frequency=getattr(self.args, 'fixed_frequency', False),
                interval=self.args.interval, display=self.args.display,
                system_audio=not self.args.no_system_audio, microphone=not self.args.no_microphone,
                archive_audio=not getattr(self.args, 'no_audio_archive', False)),
                max_bytes=int(getattr(self.args, 'log_max_gib', 20)*1024**3),
                retention_days=getattr(self.args, 'log_retention_days', 7), captures=not initialize)
            self.state.update(run_id=self.log.path.name, run_directory=str(self.log.path),
                              report_markdown=str(self.log.path/'report.md'), report_html=str(self.log.path/'report.html'))
            if not once and not initialize:
                write_json(self.home / 'intent.json', dict(enabled=True, updated_at=now()))
            self.save()
            frame_root = self.args.workspace / 'state' / 'kibitz'
            frame_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix='frames-', dir=frame_root) as folder:
                capture = None
                try:
                    if not initialize:
                        capture = CaptureArchive(self.log.path/'capture')
                        self.state['capture_directory'] = str(self.log.path/'capture')
                        self.save()
                    self.runtime = CompanionRuntime(self, Path(folder), archive=capture)
                    self.interruption = self.runtime.interrupt
                    self.runtime.start(capture=not initialize)
                    if initialize:
                        if not self.runtime.resume():
                            raise RuntimeError('Initialization paused by system state')
                        self.state['system_audio']['status'] = 'not_started'
                        self.state['microphone']['status'] = 'not_started'
                        notes = self.pending_notes()
                        reply = self.agent_turn(json.dumps({
                            'event': 'Kibitz 内部启动事件，不是真人消息', 'current_time': now(),
                            'startup_required': True, 'startup_only': True,
                            'user_notes': [note for _, note in notes],
                            'activity_notebook': self.notebook.snapshot(),
                            'conversation': dict(pending_questions=self.notebook.pending()),
                        }, ensure_ascii=False))
                        candidate = self.notebook.prepare(reply.get('notebook_update'), reply.get('dialogue'), {})
                        self.notebook.commit(candidate)
                        self.update_notebook_status()
                        self.acknowledge_notes(notes)
                        self.state['summary'] = reply['summary']
                        self.state['activity_notes'] = ''
                        self.save()
                        print(json.dumps(self.state['agent_session'], ensure_ascii=False))
                        return
                    while not self.stopping.is_set():
                        if self.log.error or capture.error:
                            raise RuntimeError(self.log.error or capture.error)
                        try:
                            self.runtime.recover_watcher()
                            self.runtime.health()
                            if self.runtime.pause.is_set():
                                self.runtime.close_inputs()
                                self.close_transport()
                                if not self.runtime.resume():
                                    self.runtime.save_if_due()
                                    if once:
                                        raise RuntimeError('Monitoring paused by system state')
                                    self.stopping.wait(0.2)
                                    continue
                            self.runtime.ensure_inputs()
                            self.runtime.audio_controls()
                            if self.runtime.ready():
                                reply = self.cycle(Path(folder))
                                if once:
                                    print(json.dumps(reply, ensure_ascii=False))
                                    return
                            self.runtime.save_if_due()
                            self.stopping.wait(0.1)
                        except InterruptedError:
                            if self.stopping.is_set():
                                break
                            self.runtime.close_inputs()
                            self.close_transport()
                        except Exception as error:
                            self.state['failures'] += 1
                            self.state['last_error'] = str(error)
                            self.event({'event': 'error', 'message': str(error)})
                            self.save()
                            if once or self.state['failures'] >= 3:
                                raise
                            self.stopping.wait(1)
                except BaseException as error:
                    if not self.stopping.is_set():
                        self.state['last_error'] = str(error)
                    raise
                finally:
                    self.terminate_child()
                    try:
                        if self.runtime:
                            self.runtime.close()
                    finally:
                        try:
                            if capture:
                                capture.close()
                                if capture.error:
                                    self.log.fail(capture.error)
                        finally:
                            self.close_transport()
                            self.log.close(self.state.get('last_error'))
                            for name in ('system_audio', 'microphone'):
                                if self.state[name]['status'] not in ('disabled', 'not_started', 'stopped'):
                                    self.state[name]['status'] = 'error' if self.state['last_error'] else 'stopped'
                            self.state.update(running=False, monitoring=False, stopped_at=now())
                            self.save()


def status(home):
    state = read_json(home / 'state.json')
    state['running'] = running(home) is not None
    state['monitoring'] = bool(state['running'] and state.get('monitoring', False))
    state['user_enabled'] = read_json(home / 'intent.json').get('enabled', False)
    state['pending_notes'] = len(list((home / 'inbox').glob('*.json')))
    return state


def start(args, home):
    with control(home):
        owner = running(home)
        if owner:
            return dict(status(home), already_running=True)
        write_json(home / 'intent.json', dict(enabled=True, updated_at=now()))
        argv = [sys.executable, str(SCRIPT), '--home', str(home), 'run',
                '--interval', str(args.interval), '--frames', str(args.frames),
                '--display', str(args.display), '--model', args.model,
                '--openclaw', args.openclaw, '--timeout', str(args.timeout),
                '--agent-transport', getattr(args, 'agent_transport', 'sdk'),
                '--agent', args.agent, '--session-key', args.session_key,
                '--workspace', str(args.workspace), '--voice', args.voice,
                '--audio-language', args.audio_language]
        if getattr(args, 'fixed_frequency', False):
            argv.append('--fixed-frequency')
        if getattr(args, 'no_audio_archive', False):
            argv.append('--no-audio-archive')
        argv.extend(['--log-max-gib', str(getattr(args, 'log_max_gib', 20)),
                     '--log-retention-days', str(getattr(args, 'log_retention_days', 7))])
        if args.no_system_audio:
            argv.append('--no-system-audio')
        if args.no_microphone:
            argv.append('--no-microphone')
        for app in args.audio_app:
            argv.extend(['--audio-app', app])
        if args.no_notify:
            argv.append('--no-notify')
        if args.no_speech:
            argv.append('--no-speech')
        # OpenClaw owns persistent conversation history; local observation state resets.
        log = home / 'worker.log'
        if log.exists():
            log.replace(home / 'worker.previous.log')
        with log.open('w') as handle:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                      stderr=handle, start_new_session=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError('Companion could not start; inspect ' + str(log))
            owner = running(home)
            if owner and owner.get('pid') == child.pid:
                state = read_json(home / 'state.json')
                if state.get('pid') == child.pid:
                    return dict(state, ready=True, note='Started; first observation is pending')
            time.sleep(0.05)
        # Do not leave a failed handshake running in the background.
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        raise RuntimeError('Companion start handshake timed out')


def stop(home):
    with control(home):
        write_json(home / 'intent.json', dict(enabled=False, updated_at=now()))
        owner = running(home)
        if not owner:
            return dict(status(home), already_stopped=True)
        pid = owner.get('pid')
        if not isinstance(pid, int) or pid <= 1:
            raise RuntimeError('Worker is starting; retry stop shortly')
        command = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'command='],
                                 capture_output=True, text=True, check=True).stdout
        if str(SCRIPT) not in command or ' run ' not in command:
            raise RuntimeError('PID identity mismatch; no process was signalled')
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return dict(status(home), already_stopped=True)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if not running(home):
                return status(home)
            time.sleep(0.05)
        raise RuntimeError('Stop requested but worker has not exited; check status')


def main():
    os.umask(0o077)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path,
                        default=Path(os.environ.get('KIBITZ_HOME', '~/.kibitz')).expanduser())
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('start', 'run', 'once', 'init'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--interval', type=float, default=5, help='Interval for --fixed-frequency')
        cmd.add_argument('--fixed-frequency', action='store_true', help='Fix screen/visual review intervals; audio batching/replies and system safety remain independent')
        cmd.add_argument('--frames', type=int, choices=range(1, 5), default=2)
        cmd.add_argument('--display', type=int, default=1)
        cmd.add_argument('--model', default=DEFAULT_MODEL)
        cmd.add_argument('--agent', default='main')
        cmd.add_argument('--session-key', default='kibitz')
        cmd.add_argument('--workspace', type=Path, default=DEFAULT_WORKSPACE)
        cmd.add_argument('--openclaw', default=shutil.which('openclaw') or 'openclaw')
        cmd.add_argument('--agent-transport', choices=('sdk', 'cli'), default='sdk',
                         help='Resident public SDK process (default) or per-turn CLI')
        cmd.add_argument('--timeout', type=int, default=120)
        cmd.add_argument('--no-notify', action='store_true')
        cmd.add_argument('--no-speech', action='store_true', help='Show notifications without reading them aloud')
        cmd.add_argument('--voice', default=DEFAULT_VOICE, help='macOS say voice (default: Tingting)')
        cmd.add_argument('--no-system-audio', action='store_true', help='Disable system audio input')
        cmd.add_argument('--no-microphone', action='store_true', help='Disable microphone input')
        cmd.add_argument('--no-audio-archive', action='store_true', help='Keep transcripts but do not save raw audio locally')
        cmd.add_argument('--log-max-gib', type=float, default=20, help='Maximum local run archive size in GiB')
        cmd.add_argument('--log-retention-days', type=int, default=7, help='Retain unpinned inactive runs for this many days')
        cmd.add_argument('--audio-language', default='zh_CN', help='Local ASR language (default: zh_CN)')
        cmd.add_argument('--audio-app', action='append', default=[], help='Only capture this app bundle id; repeatable')
    for name in ('audio-setup', 'audio-test'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--audio-language', default='zh_CN')
        if name == 'audio-setup':
            cmd.add_argument('--download-assets', action='store_true')
        else:
            cmd.add_argument('--seconds', type=float, default=15)
            cmd.add_argument('--display', type=int, default=1)
            cmd.add_argument('--audio-app', action='append', default=[])
            cmd.add_argument('--microphone', action='store_true', help='Test microphone instead of system audio')
    commands.add_parser('status')
    commands.add_parser('stop')
    report = commands.add_parser('report', help='Locate or rebuild a readable run report')
    report.add_argument('--run', help='Run identifier; defaults to latest run')
    report.add_argument('--rebuild', action='store_true')
    review = commands.add_parser('feedback', help='Attach explicit feedback to a run or observation')
    review.add_argument('--run')
    review.add_argument('--turn')
    review.add_argument('--text', required=True)
    ctx = commands.add_parser('context')
    ctx.add_argument('--file', required=True, help='UTF-8 context file, or - for stdin')
    note = commands.add_parser('note', help='Queue an explicit user message for the companion session')
    source = note.add_mutually_exclusive_group(required=True)
    source.add_argument('--text')
    source.add_argument('--file', help='UTF-8 file, or - for stdin')
    notify = commands.add_parser('notify-test')
    notify.add_argument('--text', default='Kibitz 通知与语音测试：小爪来插一句。')
    notify.add_argument('--no-speech', action='store_true')
    notify.add_argument('--voice', default=DEFAULT_VOICE)
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.command in ('start', 'run', 'once', 'init'):
        args.workspace = args.workspace.expanduser().resolve()
        if not (args.workspace / 'AGENTS.md').is_file():
            parser.error('workspace must be the existing OpenClaw workspace with AGENTS.md')
        try:
            session_key(args.agent, args.session_key)
        except ValueError as error:
            parser.error(str(error))
        if not math.isfinite(args.interval) or args.interval < 0.2:
            parser.error('interval must be finite and at least 0.2 seconds')
        if not math.isfinite(args.log_max_gib) or args.log_max_gib <= 0 or args.log_retention_days < 0:
            parser.error('log-max-gib must be finite and positive; log-retention-days must be nonnegative')
        if not math.isfinite(args.timeout) or args.timeout <= 0 or args.display < 1:
            parser.error('timeout must be positive and display must be at least 1')
        if sys.platform != 'darwin':
            parser.error('Screen capture and notifications require macOS')
    if args.command == 'audio-setup':
        executable = prepare_helper(home)
        argv = [str(executable), '--check', '--language', args.audio_language]
        if args.download_assets:
            argv.append('--download-assets')
        subprocess.run(argv, check=True)
        return
    elif args.command == 'audio-test':
        if not math.isfinite(args.seconds) or not 0 < args.seconds <= 300:
            parser.error('audio-test seconds must be between 0 and 300')
        bridge = AudioBridge(prepare_helper(home), language=args.audio_language,
                             display=args.display, apps=args.audio_app,
                             source='microphone' if args.microphone else 'system_audio')
        try:
            bridge.start()
            print(json.dumps(bridge.snapshot(), ensure_ascii=False), flush=True)
            time.sleep(args.seconds)
        finally:
            bridge.close()
        print(json.dumps(bridge.pending(), ensure_ascii=False))
        return
    elif args.command == 'note':
        text = args.text if args.text is not None else (sys.stdin.read() if args.file == '-' else Path(args.file).read_text())
        if not text.strip() or len(text) > 12000:
            parser.error('Note must contain 1 to 12000 characters')
        inbox = home / 'inbox'
        inbox.mkdir(exist_ok=True, mode=0o700)
        note_id = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d%H%M%S%f') + '-' + uuid.uuid4().hex
        write_json(inbox / (note_id + '.json'), dict(id=note_id, created_at=now(), text=text))
        result = dict(queued=True, note_id=note_id, running=running(home) is not None)
    elif args.command == 'context':
        text = sys.stdin.read() if args.file == '-' else Path(args.file).read_text()
        if len(text) > 12000:
            parser.error('Context must be at most 12000 characters; pass a concise handoff')
        target = home / 'context.md'
        temp = target.with_name('context.' + uuid.uuid4().hex + '.tmp')
        temp.write_text(text)
        temp.chmod(0o600)
        temp.replace(target)
        result = {'context_updated': True, 'characters': len(text)}
    elif args.command == 'start':
        result = start(args, home)
    elif args.command == 'stop':
        result = stop(home)
    elif args.command == 'status':
        result = status(home)
    elif args.command in ('report', 'feedback'):
        root = home / 'runs'
        if args.run:
            if Path(args.run).name != args.run or args.run in ('.', '..'):
                parser.error('Invalid run identifier')
            folder = root / args.run
        else:
            candidates = sorted(p for p in root.glob('*') if (p/'manifest.json').exists())
            if not candidates:
                parser.error('No recorded runs yet')
            folder = candidates[-1]
        if args.command == 'feedback':
            if not args.text.strip() or len(args.text) > 12000:
                parser.error('Feedback must contain 1 to 12000 characters')
            result = record_feedback(folder, args.text, args.turn)
        elif args.rebuild:
            manifest = read_json(folder/'manifest.json')
            if manifest.get('status') == 'running' and running(home):
                parser.error('Live report is already updating; rebuild after stopping')
            result = rebuild_report(folder)
        else:
            result = dict(run_id=folder.name, markdown=str(folder/'report.md'), html=str(folder/'report.html'))
    elif args.command == 'notify-test':
        def run_channel(argv, timeout):
            subprocess.run(argv, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout)
        errors = present_comment(args.text, run_channel, no_speech=args.no_speech, voice=args.voice)
        result = dict(errors, notification_submitted=errors['notification_error'] is None,
                      speech_completed=not args.no_speech and errors['speech_error'] is None,
                      voice=args.voice)
    else:
        Worker(args, home).run(once=args.command == 'once', initialize=args.command == 'init')
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
