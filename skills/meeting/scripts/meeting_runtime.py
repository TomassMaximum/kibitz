"""Capture, summarize and finalize a meeting without blocking the recorder."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time

from capture_core.manifest import update_manifest, write_manifest
from capture_runtime import record
from meeting_model import MeetingModel
from meeting_store import load_context, publish, read_json, write_json

INTERVAL = 5


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class Timeline:
    def __init__(self, directory):
        self.directory = directory
        self.offset = 0
        self.evidence = {}
        self.coverage_gaps = []

    def read(self):
        path = self.directory / 'events.jsonl'
        if not path.exists():
            return
        with path.open('rb') as stream:
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b'\n'):
                    break
                event = json.loads(line)
                self.offset += len(line)
                item = self.convert(event)
                if item:
                    self.evidence[item['id']] = item

    def convert(self, event):
        ident, at, data = event['seq'], event['time'], event['data']
        if event['event'] == 'frame':
            path = (self.directory / data['artifact']).resolve()
            if path.is_relative_to(self.directory) and path.is_file():
                return dict(id=ident, at=data['captured_at'], image=str(path))
        if event['event'] == 'audio':
            payload = data['payload']
            if payload.get('event') == 'segment' and payload.get('final'):
                return dict(id=ident, at=payload['start_at'], end_at=payload['end_at'],
                            source=data['source'], text=payload['text'])
            if payload.get('event') in ('gap', 'error', 'recording_error'):
                self.coverage_gaps.append(at)
        if (event['event'] == 'capture_error'
                or event['event'] == 'runtime' and data.get('event') == 'monitoring_paused'):
            self.coverage_gaps.append(at)
        return None


def blocks(events, max_images=4, max_chars=12_000):
    batch = []
    images = length = 0
    for event in events:
        size = len(event.get('text', ''))
        image = int('image' in event)
        if batch and (images + image > max_images or length + size > max_chars):
            yield batch
            batch, images, length = [], 0, 0
        batch.append(event)
        images += image
        length += size
    if batch:
        yield batch


def final_parts(entries):
    """Keep every transcript and select distinct screenshots around its evidence."""
    spoken = [event for event in entries if 'text' in event]
    if not spoken:
        distinct = {event['image']: event for event in entries}
        yield from blocks(sorted(distinct.values(), key=lambda event: event['at']))
        return
    frames = [event for event in entries if 'image' in event]
    parts = list(blocks(spoken))
    position = 0
    for index, part in enumerate(parts):
        following = parts[index + 1][0]['at'] if index + 1 < len(parts) else None
        images = {}
        while position < len(frames) and (following is None or frames[position]['at'] < following):
            frame = frames[position]
            images[frame['image']] = frame
            position += 1
        ordered = sorted(images.values(), key=lambda event: event['at'])
        if len(ordered) > 4:
            ordered = [ordered[index * (len(ordered) - 1) // 3] for index in range(4)]
        yield sorted(part + ordered, key=lambda event: (event['at'], event['id']))


def finalize(model, context, timeline, previous):
    entries = sorted(timeline.evidence.values(), key=lambda event: (event['at'], event['id']))
    if not entries:
        return dict(summary='此会议没有可用于整理的采集内容。', items=[])
    parts = list(final_parts(entries))
    if len(parts) == 1:
        allowed = {event['id']: event for event in parts[0]}
        for note in previous:
            for item in note['items']:
                allowed.update({key: timeline.evidence[key] for key in item['evidence']})
        return model.ask('final', context, parts[0], allowed, previous)
    extracts = []
    for part in parts:
        evidence = {event['id']: event for event in part}
        result = model.ask('extract', context[:2], part, evidence)
        extracts.append(dict(start=part[0]['at'], end=part[-1]['at'], **result))
    while len(extracts) > 8:
        reduced = []
        for index in range(0, len(extracts), 8):
            group = extracts[index:index + 8]
            result = model.ask('final', context[:2], group, timeline.evidence)
            reduced.append(dict(start=group[0]['start'], end=group[-1]['end'], **result))
        extracts = reduced
    return model.ask('final', context, extracts, timeline.evidence, previous)


class Meeting:
    def __init__(self, directory, state, model_factory=MeetingModel, recorder=record):
        self.directory = directory
        self.state = state
        self.capture = directory / 'capture'
        self.context = directory / 'context.json'
        self.timeline = Timeline(self.capture)
        self.model_factory = model_factory
        self.recorder = recorder
        self.capture_stop = threading.Event()
        self.live_stop = threading.Event()
        self.capture_error = None
        self.active_capture = None
        self.logged = []
        self.previous = None

    def save(self, **changes):
        self.state.update(changes)
        write_json(self.directory / 'manifest.json', self.state)

    def stopping(self):
        return (self.directory / 'stop').exists()

    def record(self):
        try:
            self.recorder(self.capture, self.state['capture'], self.capture_stop)
            update_manifest(self.capture, status='stopped', finished_at=stamp())
        except Exception as error:
            self.capture_error = str(error)
            update_manifest(self.capture, status='failed', error=self.capture_error, finished_at=stamp())

    def capture_state(self):
        return read_json(self.capture / 'manifest.json')

    def context_snapshot(self):
        if self.context.exists():
            return read_json(self.context)
        context = load_context(Path(self.state['brain']), self.state['project'], self.state['references'])
        write_json(self.context, context)
        self.save(context_sources=[item['path'] for item in context])
        return context

    def live(self, context):
        self.capture.mkdir(mode=0o700)
        write_manifest(self.capture, dict(run_id='capture', status='starting'))
        self.active_capture = threading.Thread(target=self.record, name='meeting-capture')
        self.active_capture.start()
        model = self.model_factory(self.state, self.live_stop)
        cursor = 0
        pending = None
        due = time.monotonic() + INTERVAL
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    while not self.stopping() and self.active_capture.is_alive():
                        clock = time.monotonic()
                        capture = self.capture_state()
                        phase = dict(recording='recording', paused='paused').get(capture['status'], 'starting')
                        if self.state['status'] != phase or self.state.get('pause_reasons') != capture.get('pause_reasons'):
                            self.save(status=phase, pause_reasons=capture.get('pause_reasons'))
                        if pending and pending[0].done():
                            future, batch = pending
                            pending = None
                            try:
                                result = future.result()
                            except (RuntimeError, ValueError, OSError) as error:
                                self.save(live_error=str(error))
                                model.close()
                                model = self.model_factory(self.state, self.live_stop)
                            else:
                                cursor = batch[-1]['id']
                                self.append_result(result, batch)
                        if clock >= due:
                            due = clock + INTERVAL
                            if not pending and phase == 'recording':
                                self.timeline.read()
                                events = (event for ident, event in self.timeline.evidence.items() if ident > cursor)
                                batch = next(blocks(events), None)
                                if batch:
                                    evidence = {event['id']: event for event in batch}
                                    future = pool.submit(model.ask, 'live', context, batch, evidence, self.previous)
                                    pending = future, batch
                        self.capture_stop.wait(0.1)
                finally:
                    self.capture_stop.set()
                    self.live_stop.set()
                    self.save(status='stopping')
        finally:
            self.capture_stop.set()
            self.live_stop.set()
            self.active_capture.join()
            model.close()

    def append_result(self, result, batch):
        self.previous = dict(summary=result['summary'], items=(self.logged + result['items'])[-12:])
        self.logged.extend(result['items'])
        ending = max(event.get('end_at', event['at']) for event in batch)
        items = [dict(entry, at=min(self.timeline.evidence[key]['at'] for key in entry['evidence']))
                 for entry in result['items']]
        item = dict(summary=result['summary'], items=items, through=ending)
        with (self.directory / 'summaries.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(item, ensure_ascii=False) + '\n')
        summaries = self.state.get('summaries', [])
        self.save(live_error=None, through=max(ending, self.state.get('through', ending)),
                  summaries=(summaries + [item])[-25:])

    def run(self, retry=False):
        try:
            context = self.context_snapshot()
            if not retry and not self.stopping():
                self.live(context)
            if not self.capture.exists():
                self.save(status='stopped')
                return
            self.timeline.read()
            capture = self.capture_state()
            if capture['status'] == 'failed' and (
                not self.timeline.evidence or not (retry or self.stopping())
            ):
                raise RuntimeError(capture.get('error') or '采集异常，可检查采集记录后重试整理')
            incomplete = capture['status'] != 'stopped' or self.timeline.coverage_gaps
            coverage = '部分采集缺失，请核对会议原始记录' if incomplete else '采集已完成'
            self.save(status='archiving', coverage=coverage)
            minutes_path = self.directory / 'minutes.json'
            if minutes_path.exists():
                minutes = read_json(minutes_path)
            else:
                model = self.model_factory(self.state, threading.Event())
                try:
                    history = self.directory / 'summaries.jsonl'
                    previous = []
                    if history.exists():
                        with history.open('rb') as handle:
                            previous = [json.loads(line) for line in handle if line.endswith(b'\n')]
                    previous = [note for note in previous if note['items']][-12:]
                    minutes = finalize(model, context, self.timeline, previous)
                finally:
                    model.close()
                write_json(minutes_path, minutes)
            destination = publish(Path(self.state['brain']), self.state, minutes, self.timeline.evidence)
            self.save(status='archived', archive=destination, error=None)
        except Exception as error:
            self.save(status='failed', error=str(error))
            raise
