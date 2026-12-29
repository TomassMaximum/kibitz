"""Project context and durable meeting artifacts."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile


UNCHECKED = object()
NO_LIVE_EVIDENCE = '本次录制没有可辨认的语音或屏幕文字。'


def write_text(path, text, mode=0o600, expected=UNCHECKED):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, encoding='utf-8',
                                     mode='w') as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.chmod(mode)
            if expected is not UNCHECKED:
                current = path.read_text(encoding='utf-8') if path.exists() else None
                if current != expected:
                    raise RuntimeError('归档时会议索引已更新，请重试')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def local_context(paths):
    result = []
    remaining = 36_000
    for path in dict.fromkeys(paths):
        if not remaining:
            break
        if not path.is_file() or path.suffix.lower() not in {'.md', '.txt'}:
            raise ValueError('背景资料需要是已选定的 Markdown 或文本文件')
        limit = min(remaining, 8_000)
        with path.open(encoding='utf-8') as handle:
            content = handle.read(limit + 1)
        result.append(dict(path=str(path), text=content[:limit], truncated=len(content) > limit))
        remaining -= len(content[:limit])
    return result


def one_line(value):
    return ' '.join(value.split())


def markdown_text(value):
    text = one_line(value)
    return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', text)


LABELS = {'decision': '已确认决定', 'action': '行动项', 'proposal': '提议', 'open': '待确认'}


def evidence_label(event):
    at = datetime.fromisoformat(event['at'].replace('Z', '+00:00')).astimezone().strftime('%H:%M:%S')
    return f'{at} · #{event["id"]}'


def entry_line(item, evidence):
    suffix = []
    if item.get('owner'):
        suffix.append('负责人 ' + markdown_text(item['owner']))
    if item.get('due'):
        suffix.append('截止 ' + markdown_text(item['due']))
    suffix.extend(evidence_label(evidence[key]) for key in item['evidence'])
    return '- ' + markdown_text(item['text']) + '（' + '，'.join(suffix) + '）'


def validate(value, evidence):
    if not isinstance(value, dict) or not isinstance(value.get('summary'), str) or not value['summary'].strip():
        raise ValueError('纪要需要非空 summary')
    items = value.get('items')
    if not isinstance(items, list) or len(items) > 150:
        raise ValueError('纪要需要 items 列表，最多 150 项')
    background = value.get('background', [])
    if not isinstance(background, list) or not all(isinstance(line, str) for line in background):
        raise ValueError('background 需要文本列表')
    for item in items:
        if not isinstance(item, dict) or item.get('kind') not in LABELS:
            raise ValueError('会议事项类型无效')
        refs = item.get('evidence')
        if not isinstance(refs, list) or not refs or any(type(ref) is not int or ref not in evidence for ref in refs):
            raise ValueError('会议事项需要引用实际截图或转写事件')
        if not isinstance(item.get('text'), str) or not item['text'].strip():
            raise ValueError('会议事项需要非空 text')
        if any(not isinstance(item.get(field, ''), str) for field in ('owner', 'due')):
            raise ValueError('负责人和日期需要文本')
    return value


def publish(root, state, minutes, evidence):
    base = root / 'meetings'
    path = base / f'{state["created_at"][:10]}-{state["meeting_id"]}.md'
    index = base / 'INDEX.md'
    if any(p.is_symlink() or not p.resolve().is_relative_to(root) for p in (base, path, index)):
        raise ValueError('会议归档路径须在知识库内')
    mode = 0o644
    title = markdown_text(minutes.get('title') or state['title'])
    sections = [f'# {title}', '录制开始 ' + state['created_at'] + '  ·  录制结束 ' + state['finished_at'],
                '覆盖状态 ' + state['coverage'], '## 摘要\n\n' + markdown_text(minutes['summary'])]
    for kind, label in LABELS.items():
        lines = [entry_line(item, evidence) for item in minutes['items'] if item['kind'] == kind]
        if lines:
            sections.append('## ' + label + '\n\n' + '\n'.join(lines))
    if minutes.get('background'):
        sections.append('## 知识库背景\n\n' + '\n'.join('- ' + markdown_text(line) for line in minutes['background']))
    sections.append('## 来源\n\n会议内容来自本地采集的截图或语音转写。条目后的时间采用录制设备时区，编号对应原始采集事件。')
    text = '\n\n'.join(sections) + '\n'
    if path.exists():
        if path.read_text(encoding='utf-8') != text:
            raise ValueError('同一会议已有不同内容的纪要，保留现有归档')
    else:
        write_text(path, text, mode=mode, expected=None)
    original = index.read_text(encoding='utf-8') if index.exists() else None
    link = f'[{title}]({path.name})'
    if f']({path.name})' not in (original or ''):
        updated = (original or '# 会议纪要\n').rstrip() + f'\n\n- {state["created_at"][:10]} {link}\n'
        write_text(index, updated, mode=mode, expected=original)
    return str(path), sha256(text.encode('utf-8')).hexdigest()


def clean_archived_media(run, state, data):
    """Called under the meeting lease. Never use event-supplied paths for deletion."""
    capture = run / 'capture'
    events = capture / 'events.jsonl'
    if (run.name != state['meeting_id'] or run.is_symlink() or run.parent.is_symlink()
            or capture.is_symlink() or events.is_symlink() or capture.resolve() != data.directory):
        raise ValueError('采集目录与本场会议不匹配')
    if data.offset != events.stat().st_size:
        raise ValueError('采集记录尚未完整读取')
    path = Path(state['archive'])
    index = path.parent / 'INDEX.md'
    archived = path.read_bytes()
    if (sha256(archived).hexdigest() != state['archive_sha256']
            or f']({path.name})' not in index.read_text(encoding='utf-8')):
        raise ValueError('纪要或会议索引回读不一致')

    audio = capture / 'audio'
    frames = capture / 'frames'
    targets = []
    for folder, suffix in ((audio, '.caf'), (frames, '.jpg')):
        if folder.is_symlink():
            raise ValueError('采集媒体目录不能是符号链接')
        if not folder.exists():
            continue
        for directory, children, files in os.walk(folder, onerror=_walk_error):
            base = Path(directory)
            if any((base / child).is_symlink() for child in children):
                raise ValueError('媒体子目录不能是符号链接')
            for name in files:
                item = base / name
                if item.suffix.lower() == suffix and not item.is_symlink() and item.is_file():
                    targets.append(item)
    lines = [f"[{item['at']}] #{item['id']} {item['source']}  {item['text'].strip()}\n"
             for item in data.evidence.values() if item.get('text', '').strip()]
    if not lines:
        summary = read_json(run / 'minutes.json')['summary'].strip()
        if (any(p.suffix.lower() == '.caf' for p in targets)
                or not any('image' in item for item in data.evidence.values())
                or not summary or summary == NO_LIVE_EVIDENCE
                or '## 摘要\n\n' + markdown_text(summary) + '\n' not in archived.decode('utf-8')):
            raise ValueError('缺少可辨认的语音转写或画面纪要')
    if lines:
        transcript = run / 'transcript.txt'
        text = ''.join(lines)
        if transcript.is_symlink():
            raise ValueError('转写文件不能是符号链接')
        if not transcript.exists():
            write_text(transcript, text, expected=None)
        if transcript.read_text(encoding='utf-8') != text:
            raise ValueError('本地转写回读不一致')
        state['transcript'] = str(transcript)
    for item in targets:
        item.unlink()
    return len(targets)


def _walk_error(error):
    raise error
