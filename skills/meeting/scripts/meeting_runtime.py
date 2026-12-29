"""Read stable evidence from a growing local capture timeline."""
import json


def recent_speech(directory):
    """Read a small tail of finalized local transcription for the live window."""
    try:
        with (directory / 'events.jsonl').open('rb') as stream:
            size = stream.seek(0, 2)
            offset = max(0, size - 65536)
            stream.seek(offset)
            if offset:
                stream.readline()
            rows = stream.read().splitlines(keepends=True)
    except FileNotFoundError:
        return []
    result = []
    for row in reversed(rows):
        if not row.endswith(b'\n'):
            continue
        try:
            event = json.loads(row)
        except (UnicodeError, json.JSONDecodeError):
            continue
        if event['event'] != 'audio':
            continue
        source = event['data']['source']
        payload = event['data']['payload']
        if payload.get('event') != 'segment' or not payload.get('final') or not payload.get('text'):
            continue
        text = ' '.join(payload['text'].split())
        if text:
            result.append(dict(source=source, at=payload['end_at'], text=text[-240:]))
        if len(result) == 2:
            break
    return result


class Timeline:
    def __init__(self, directory):
        self.directory = directory.resolve()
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
                return dict(id=ident, at=data['captured_at'], image=str(path), changed=data.get('changed', True))
        if event['event'] == 'audio':
            payload = data['payload']
            if payload.get('event') == 'segment' and payload.get('final'):
                return dict(id=ident, at=payload['start_at'], end_at=payload['end_at'],
                            source=data['source'], text=payload['text'])
            if payload.get('event') in ('gap', 'bridge_gap', 'error', 'recording_error'):
                self.coverage_gaps.append(at)
        if (event['event'] == 'capture_error'
                or event['event'] == 'runtime' and data.get('event') == 'monitoring_paused'):
            self.coverage_gaps.append(at)
        return None
