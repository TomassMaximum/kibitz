"""Incremental analysis, questions and final minutes in one meeting thread."""
import json
from pathlib import Path
import re
import subprocess
import time

from meeting_codex import Codex
from meeting_runtime import Timeline
from meeting_store import NO_LIVE_EVIDENCE, read_json, validate, write_json


INTERVAL = 10
STRING = {'type': 'string'}
IDS = {'type': 'array', 'items': {'type': 'integer'}}


def shape(**properties):
    return dict(type='object', properties=properties, required=list(properties), additionalProperties=False)


def array(item):
    return dict(type='array', items=item)


ITEMS = array(shape(kind=dict(type='string', enum=['decision', 'action', 'proposal', 'open']),
                    text=STRING, evidence=IDS, owner=STRING, due=STRING))
LIVE = shape(translations=array(shape(text=STRING, evidence=IDS)), summary=STRING, items=ITEMS)
ANSWER = shape(answer=STRING)
MINUTES = shape(summary=STRING, items=ITEMS, background=array(STRING))


def terms(text):
    words = re.findall(r'[a-z][a-z0-9_-]+|[\u3400-\u9fff]+', text.lower())
    return {token for word in words for token in
            ([word[i:i+2] for i in range(len(word)-1)] if word[0] >= '\u3400' else [word])}


class Context:
    """Search project summaries and graph nodes in the selected local archive."""
    def __init__(self, root):
        self.passages = []
        for folder in ('topics', 'graph/nodes'):
            for path in sorted(root.glob(folder + '/*.md')):
                if path.name == 'INDEX.md' or not path.resolve().is_relative_to(root):
                    continue
                source = path.relative_to(root).as_posix()
                try:
                    with path.open(encoding='utf-8') as stream:
                        text = stream.read(24000)
                except (OSError, UnicodeError):
                    continue
                title = terms(path.stem)
                for paragraph in re.split(r'\n\s*\n', text):
                    paragraph = paragraph.strip()[:800]
                    if len(paragraph) >= 40:
                        self.passages.append((source, paragraph, title, terms(paragraph)))

    def find(self, text, sent):
        query = terms(text)
        scores = []
        for source, paragraph, title, words in self.passages:
            if (source, paragraph) in sent:
                continue
            common = query & words
            exact = query & title
            if len(common) >= 2 or exact or any(t.isascii() and len(t) >= 3 for t in common):
                scores.append((3 * len(exact) + len(common), source, paragraph))
        selected = {}
        for _, source, paragraph in sorted(scores, reverse=True):
            selected.setdefault(source, paragraph)
            if len(selected) == 3:
                break
        return selected


def ocr(paths):
    if not paths:
        return {}
    runner = Path(__file__).with_name('read_screen_text.swift')
    result = subprocess.run(['/usr/bin/swift', str(runner), '--json', *paths],
                            capture_output=True, text=True, timeout=8)
    if not result.stdout:
        raise RuntimeError('本机截图文字识别失败')
    return json.loads(result.stdout)


class LiveMeeting:
    def __init__(self, run, state, stopping, model_factory=Codex, read_frames=ocr):
        self.run, self.state, self.stopping = run, state, stopping
        self.model_factory, self.read_frames = model_factory, read_frames
        self.model = None
        self.context = None
        self.initial_context_sent = False
        self.sent = set()
        self.timeline = Timeline(run / 'capture')
        self.cursor = 0
        self.allowed = {}
        self.last_screen = ''
        self.snapshot = dict(phase='waiting', summary='', items=[], translations=[])
        self.save()

    def save(self, **changes):
        self.snapshot.update(changes)
        write_json(self.run / 'live.json', self.snapshot)

    def pending(self, limit):
        self.timeline.read()
        events = []
        frames = 0
        for key, event in self.timeline.evidence.items():
            if key <= self.cursor:
                continue
            if event.get('changed'):
                if frames == 6:
                    break
                frames += 1
            events.append(event)
            if len(events) == limit:
                break
        return events

    def prepare(self, events):
        candidates = [event['image'] for event in events if event.get('changed')]
        try:
            recognized = self.read_frames(list(dict.fromkeys(candidates))) if candidates else {}
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            self.save(screen_error='部分截图文字识别失败')
            recognized = {}
        else:
            if candidates and len(recognized) < len(set(candidates)):
                self.save(screen_error='部分截图文字识别失败')
        inputs = []
        image = None
        last_screen = self.last_screen
        for event in events:
            if 'text' in event:
                inputs.append({key: event[key] for key in ('id', 'at', 'end_at', 'source', 'text')})
            elif event.get('changed'):
                text = recognized.get(event['image'], '').strip()[:2200]
                if text and ' '.join(text.split()) != last_screen:
                    inputs.append(dict(id=event['id'], at=event['at'], source='screen', text=text))
                    last_screen = ' '.join(text.split())
                if self.state.get('live_images'):
                    image = event
        image_path = None
        if image:
            image_path = image['image']
            item = next((item for item in inputs if item['id'] == image['id']), None)
            if item is None:
                item = dict(id=image['id'], at=image['at'], source='screen', text='')
                inputs.append(item)
            item['has_image_attachment'] = True
        inputs.sort(key=lambda item: (item['at'], item['id']))
        return inputs, image_path, last_screen

    def connect(self):
        if self.model is None:
            self.model = self.model_factory(self.state['codex'], self.run)
            self.model.start()
        if self.context is None:
            self.context = Context(Path(self.state.get('context_root', self.state['knowledge_root'])))

    def call(self, task, schema, inputs, timeout, stopping=None, image=None, **fields):
        if stopping and stopping.is_set():
            raise InterruptedError()
        self.connect()
        text = ' '.join([self.state['title'], fields.get('question', '')] + [item['text'] for item in inputs])
        snippets = self.context.find(text[:24000], self.sent)
        payload = dict(task=task, meeting=self.state['title'], evidence=inputs, **fields)
        if snippets:
            payload['project_background'] = snippets
        if not self.initial_context_sent:
            payload['selected_references'] = [dict(source=Path(entry['path']).name, text=entry['text'])
                                              for entry in read_json(self.run / 'context.json')]
        value = self.model.ask(payload, schema, timeout, stopping, image)
        self.sent.update(snippets.items())
        self.initial_context_sent = True
        return value

    def update(self, events, stopping=None, preview=True):
        inputs, image, last_screen = self.prepare(events)
        if not inputs:
            self.cursor = events[-1]['id']
            return
        allowed = {**self.allowed, **{item['id']: self.timeline.evidence[item['id']] for item in inputs}}
        self.save(phase='thinking' if preview else 'finalizing', error=None)
        result = self.call(
            '翻译新增语音并更新当前要点，不重复翻译已处理的语音；事项保留仍有效的前文。'
            '翻译按时间排序，每条只引用本轮的语音证据。屏幕文字用于解释语音和提炼要点。',
            LIVE, inputs, 40, stopping, image,
            previous=dict(summary=self.snapshot['summary'], items=self.snapshot['items']))
        validate(dict(summary=result['summary'] or '暂无新增要点', items=result['items']), allowed)
        speech = {item['id']: item['at'] for item in inputs if item['source'] != 'screen'}
        recent = list(self.snapshot['translations'])
        for line in result['translations']:
            refs = line['evidence']
            if not refs or any(type(ref) is not int or ref not in speech for ref in refs):
                raise ValueError('实时译文引用了无效的语音证据')
            recent.append(dict(text=line['text'], evidence=refs, at=min(speech[ref] for ref in refs)))
        self.allowed = allowed
        self.cursor = events[-1]['id']
        self.last_screen = last_screen
        self.save(phase='ready' if preview else 'finalizing', translations=sorted(recent, key=lambda line: line['at'])[-12:],
                  items=result['items'], summary=result['summary'],
                  through=max([self.snapshot.get('through', '')] + [item.get('end_at', item['at']) for item in inputs]))

    def question(self):
        return next(iter(sorted((self.run / 'questions').glob('*.json'))), None)

    def answer(self, path):
        question = read_json(path)['question']
        self.save(phase='thinking', question=question, answer='', error=None)
        try:
            result = self.call('根据本场会议和项目背景回答这个问题，区分当场内容与以往信息。',
                               ANSWER, [], 25, self.stopping, question=question)
            self.save(phase='ready', answer=result['answer'])
        finally:
            path.unlink(missing_ok=True)

    def loop(self):
        preparing = True
        due = time.monotonic() + INTERVAL
        while not self.stopping.wait(0.2):
            try:
                capture = read_json(self.run / 'capture' / 'manifest.json')
                if capture['status'] != 'recording':
                    continue
                if preparing:
                    preparing = False
                    self.save(phase='connecting', error=None)
                    self.connect()
                    self.save(phase='waiting')
                if time.monotonic() >= due:
                    due = time.monotonic() + INTERVAL
                    events = self.pending(80)
                    if events:
                        self.update(events, self.stopping)
                question = self.question()
                if question:
                    self.answer(question)
            except InterruptedError:
                break
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self.save(phase='error', error=str(error))

    def final(self):
        self.save(phase='finalizing', error=None)
        while True:
            events = self.pending(120)
            if not events:
                break
            self.update(events, preview=False)
        if not self.allowed:
            return dict(summary=NO_LIVE_EVIDENCE, items=[])
        minutes = self.call(
            '按时间核对本场会议证据，整理可归档的最终纪要。区分决定、行动项、提议和未决项。'
            '引用会议中的有效证据编号，背景可引用已提供的知识库主题名称。',
            MINUTES, [], 90, previous=dict(summary=self.snapshot['summary'], items=self.snapshot['items']))
        return validate(minutes, self.allowed)

    def close(self):
        if self.model is not None:
            self.model.close()
