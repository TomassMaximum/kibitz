"""Versioned runtime activity threads. Semantics come from the agent, never from game rules."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from run_log import private_json

MAX_NOTEBOOK_CHARS = 48000


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', value) is not None


def text(value, label, limit=12000, empty=True):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError('Invalid '+label)
    return value


def evidence_ids(observation):
    allowed = {}
    for source in ('microphone',):
        channel = observation.get(source, {})
        for item in channel.get('segments', []):
            allowed[f"{source}:{channel.get('capture_epoch', '')}:{item['id']}"] = item
    for item in (observation.get('sampling') or {}).get('audio_before_pause', []):
        if item.get('source') == 'microphone':
            allowed[f"microphone:{item.get('capture_epoch', '')}:{item['id']}"] = item
    for note in observation.get('user_notes', []):
        allowed['user_notes:'+note['id']] = note
    return allowed


class Notebook:
    def __init__(self, home, session_key):
        folder = Path(home)/'notebooks'
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest = hashlib.sha256(session_key.encode()).hexdigest()[:24]
        self.path = folder/(digest+'.json')
        existing = self.read()
        self.data = existing if existing is not None else dict(schema=1, session_key=session_key, revision=0, threads={}, questions={})
        if self.data.get('session_key') != session_key or self.data.get('schema') != 1:
            raise ValueError('Activity notebook does not match this session')
        if not isinstance(self.data.get('threads'), dict) or not isinstance(self.data.get('questions'), dict):
            raise ValueError('Activity notebook is damaged; preserve it for recovery')
        if existing is None:
            private_json(self.path, self.data)

    def read(self):
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return None

    def snapshot(self):
        return deepcopy(self.data)

    def pending(self):
        return [deepcopy(q) for q in self.data['questions'].values() if q['status'] in ('pending', 'uncertain')]

    def prepare(self, update, dialogue, observation):
        if not isinstance(update, dict) or type(update.get('base_revision')) is not int:
            raise ValueError('Notebook update must declare its base_revision')
        if update['base_revision'] != self.data['revision']:
            raise ValueError('Stale notebook revision; reread before modifying')
        if not isinstance(update.get('changes'), list):
            raise ValueError('Notebook changes must be a list; use [] for no progress')
        if set(update)-{'base_revision','changes','close_questions','remove_questions'}:
            raise ValueError('Unknown notebook update fields')
        candidate = self.snapshot()
        for field in ('close_questions','remove_questions'):
            items = update.get(field, [])
            if not isinstance(items, list) or not all(isinstance(i,str) for i in items):
                raise ValueError('Question cleanup must list question identifiers')
            for qid in items:
                question = candidate['questions'].get(qid)
                if not question:
                    raise ValueError('Cannot clean up an unknown question')
                if field == 'close_questions':
                    question['status'] = 'closed'
                else:
                    if question['status'] not in ('answered', 'closed'):
                        raise ValueError('Close an obsolete question before removing it')
                    del candidate['questions'][qid]
        touched = set()
        for change in update['changes']:
            if not isinstance(change, dict) or not identifier(change.get('thread_id')):
                raise ValueError('Invalid activity thread identifier')
            tid = change['thread_id']
            if tid in touched:
                raise ValueError('Only one patch per activity thread per turn')
            touched.add(tid)
            if set(change)-{'thread_id','set','sections','remove_sections','delete'}:
                raise ValueError('Unknown notebook patch fields')
            if change.get('delete') is True:
                if set(change) != {'thread_id','delete'} or tid not in candidate['threads']:
                    raise ValueError('Invalid thread deletion')
                if any(q['thread_id']==tid and q['status'] in ('pending','uncertain') for q in candidate['questions'].values()):
                    raise ValueError('Cannot delete an activity with an unanswered question')
                del candidate['threads'][tid]
                continue
            if 'delete' in change:
                raise ValueError('delete is only valid when true')
            before = deepcopy(candidate['threads'].get(tid))
            entry = deepcopy(before) if before else dict(title='',status='active',sections={})
            values = change.get('set', {})
            if not isinstance(values, dict) or set(values)-{'title','status'}:
                raise ValueError('Only thread title/status may be set')
            if 'title' in values:
                entry['title'] = text(values['title'], 'thread title', limit=200, empty=False)
            if 'status' in values:
                if values['status'] not in ('active','background','waiting','completed','archived'):
                    raise ValueError('Invalid activity status')
                entry['status'] = values['status']
            sections = change.get('sections', {})
            removed = change.get('remove_sections', [])
            if not isinstance(sections, dict) or not isinstance(removed, list):
                raise ValueError('Thread section changes must be mappings/lists')
            for key, value in sections.items():
                if not identifier(key): raise ValueError('Invalid section identifier')
                entry['sections'][key] = text(value, 'section text')
            for key in removed:
                if not identifier(key) or key not in entry['sections'] or key in sections:
                    raise ValueError('Invalid section removal')
                del entry['sections'][key]
            if not entry['title'].strip() or not entry['sections']:
                raise ValueError('New activity threads need a title and meaningful sections')
            if len(entry['sections']) > 32:
                raise ValueError('Too many sections in an activity thread')
            if entry != before:
                entry['updated_at'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
                candidate['threads'][tid] = entry
        self.validate_dialogue(dialogue, candidate, observation)
        for answer in dialogue['answers']:
            question = candidate['questions'][answer['question_id']]
            question.update(status=answer['status'], answer=answer['answer'], evidence=answer['evidence'],
                            answer_basis=answer['basis'])
        self.bounded(candidate)
        ask = dialogue['ask']
        if ask and not self.question_suppression(ask, candidate):
            reserved = deepcopy(candidate)
            reserved['questions'][ask['id']] = dict(ask, status='pending',
                asked_at=datetime.now(timezone.utc).isoformat(timespec='milliseconds'))
            self.bounded(reserved)  # Check capacity before a question can be presented.
        return candidate

    def validate_dialogue(self, dialogue, candidate, observation):
        if not isinstance(dialogue, dict) or set(dialogue) != {'ask','answers'} or not isinstance(dialogue['answers'], list):
            raise ValueError('Dialogue must contain ask and answers')
        seen = set()
        available = evidence_ids(observation)
        for answer in dialogue['answers']:
            if not isinstance(answer, dict) or set(answer) != {'question_id','status','answer','evidence','basis'}:
                raise ValueError('Invalid spoken answer record')
            qid = answer['question_id']
            if not identifier(qid):
                raise ValueError('Invalid answer question identifier')
            question = candidate['questions'].get(qid)
            if not question or question['status'] not in ('pending','uncertain') or qid in seen:
                raise ValueError('Answer must refer to one existing unanswered question')
            seen.add(qid)
            if answer['status'] not in ('answered','uncertain'):
                raise ValueError('Answer status must be answered/uncertain')
            text(answer['answer'], 'answer', limit=4000, empty=False)
            text(answer['basis'], 'answer basis', limit=2000, empty=False)
            ids = answer['evidence']
            if not isinstance(ids, list) or not ids or not all(isinstance(i,str) and i in available for i in ids):
                raise ValueError('Spoken answers need current microphone or explicit note evidence')
            for ident in ids:
                if ident.startswith('microphone:'):
                    try:
                        ended = datetime.fromisoformat(available[ident]['end_at'].replace('Z','+00:00'))
                        asked = datetime.fromisoformat(question['asked_at'].replace('Z','+00:00'))
                    except (ValueError, KeyError, AttributeError):
                        raise ValueError('Spoken answer evidence needs valid occurrence timestamps') from None
                    if ended.tzinfo is None or asked.tzinfo is None:
                        raise ValueError('Spoken answer evidence needs timezone timestamps')
                    if ended <= asked:
                        raise ValueError('Speech from before a question cannot answer that question')
        ask = dialogue['ask']
        if ask is not None:
            if not isinstance(ask, dict) or set(ask) != {'id','thread_id','text'}:
                raise ValueError('Invalid question candidate')
            if not identifier(ask['id']) or not identifier(ask['thread_id']) or ask['thread_id'] not in candidate['threads']:
                raise ValueError('Question must belong to an existing activity thread')
            text(ask['text'], 'question', limit=160, empty=False)

    @staticmethod
    def bounded(candidate):
        if len(candidate['threads']) > 24 or len(candidate['questions']) > 100:
            raise ValueError('Notebook needs consolidation; no automatic truncation')
        if len(json.dumps(candidate, ensure_ascii=False)) > MAX_NOTEBOOK_CHARS:
            raise ValueError('Notebook exceeds 48000 characters; agent must consolidate')

    def commit(self, candidate):
        disk = self.read()
        if disk is not None and disk != self.data:
            raise ValueError('Activity notebook changed concurrently; refusing stale overwrite')
        if candidate == self.data:
            return False
        candidate = deepcopy(candidate)
        candidate['revision'] = self.data['revision']+1
        self.bounded(candidate)
        private_json(self.path, candidate)
        self.data = candidate
        return True

    def question_suppression(self, ask, candidate=None):
        data = candidate or self.data
        if ask['id'] in data['questions'] or any(q['text']==ask['text'] for q in data['questions'].values()):
            return 'question_already_asked'
        if sum(q['status'] in ('pending','uncertain') for q in data['questions'].values()) >= 3:
            return 'too_many_unanswered_questions'
        return None

    def asked(self, ask, at):
        if self.question_suppression(ask):
            return False
        candidate = self.snapshot()
        candidate['questions'][ask['id']] = dict(ask, status='pending', asked_at=at)
        self.commit(candidate)
        return True
