"""Project context and durable meeting artifacts."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile


def write_text(path, text, mode=0o600, expected=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, encoding='utf-8',
                                     mode='w') as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.chmod(mode)
            if expected is not None and path.read_text(encoding='utf-8') != expected:
                raise RuntimeError('归档时项目页已更新，请重试以合并会议结论')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def project_path(brain, project):
    relative = Path(project)
    if relative.is_absolute() or relative.suffix != '.md' or '..' in relative.parts:
        raise ValueError('请选择知识库内的 Markdown 项目页')
    path = (brain / relative).resolve(strict=True)
    if not path.is_relative_to(brain) or not path.is_file():
        raise ValueError('请选择知识库内的 Markdown 项目页')
    if any(char in path.relative_to(brain).as_posix() for char in '[]|#\r\n'):
        raise ValueError('项目路径包含知识库双链无法使用的字符')
    return path


def load_context(brain, project, references=()):
    page = project_path(brain, project)
    text = page.read_text(encoding='utf-8')
    paths = [page]
    if (brain / 'README.md').is_file():
        paths.append(project_path(brain, 'README.md'))
    paths.extend(project_path(brain, relative) for relative in references)
    nodes = {}
    for path in brain.glob('entities/**/*.md'):
        nodes.setdefault(path.stem, []).append(path)
    for link in re.findall(r'!?\[\[([^\]|#]+)', text):
        target = link if link.endswith('.md') else link + '.md'
        matches = nodes.get(Path(link).stem, [])
        candidates = [brain / target, page.parent / target]
        if len(matches) == 1:
            candidates.extend(matches)
        for candidate in candidates:
            if candidate.is_file() and candidate.resolve().is_relative_to(brain):
                paths.append(candidate.resolve())
                break
    result = []
    remaining = 36_000
    for path in dict.fromkeys(paths):
        if len(result) >= 16 or remaining <= 0:
            break
        content = text if path == page else path.read_text(encoding='utf-8')
        limit = min(remaining, 12_000 if path == page else 4_000)
        result.append(dict(path=path.relative_to(brain).as_posix(),
                           text=content[:limit], truncated=len(content) > limit))
        remaining -= min(len(content), limit)
    return result


def one_line(value):
    return ' '.join(value.split())


def markdown_text(value):
    text = one_line(value)
    return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', text)


LABELS = {'decision': '已确认决定', 'action': '行动项', 'proposal': '提议', 'open': '待确认'}


def evidence_label(event):
    at = datetime.fromisoformat(event['at']).astimezone().strftime('%H:%M:%S')
    return f'{at} · #{event["id"]}'


def entry_line(item, evidence):
    suffix = []
    if item.get('owner'):
        suffix.append('负责人 ' + markdown_text(item['owner']))
    if item.get('due'):
        suffix.append('截止 ' + markdown_text(item['due']))
    suffix.extend(evidence_label(evidence[key]) for key in item['evidence'])
    return '- ' + markdown_text(item['text']) + '（' + '，'.join(suffix) + '）'


def publish(brain, state, minutes, evidence):
    page = project_path(brain, state['project'])
    ident = state['meeting_id']
    path = brain / 'events' / 'meetings' / f'{ident}.md'
    if not path.resolve().is_relative_to(brain):
        raise ValueError('会议归档目录超出知识库')
    relative = path.relative_to(brain).with_suffix('').as_posix()
    project = page.relative_to(brain).with_suffix('').as_posix()
    title = markdown_text(state['title'])
    sections = [f'# {title}', f'项目 [[{project}]]',
                '开始时间 ' + state['created_at'], '覆盖状态 ' + state['coverage'],
                '## 摘要\n\n' + markdown_text(minutes['summary'])]
    for kind, label in LABELS.items():
        lines = [entry_line(item, evidence) for item in minutes['items'] if item['kind'] == kind]
        if lines:
            sections.append('## ' + label + '\n\n' + '\n'.join(lines))
    write_text(path, '\n\n'.join(sections) + '\n')

    begin = '<!-- kibitz-meeting:' + ident + ' -->'
    end = '<!-- /kibitz-meeting:' + ident + ' -->'
    confirmed = [item for item in minutes['items'] if item['kind'] in ('decision', 'action')]
    links = [f'- [[{relative}|会议纪要]] · {title}']
    for item in confirmed:
        line = entry_line(item, evidence)
        links.append(f'  - {LABELS[item["kind"]]} · {line[2:]}')
    block = '\n'.join([begin, *links, end])
    original = page.read_text(encoding='utf-8')
    if begin in original:
        pattern = re.escape(begin) + r'.*?' + re.escape(end)
        updated, count = re.subn(pattern, lambda _: block, original, flags=re.DOTALL)
        if count != 1:
            raise ValueError('项目页中的会议引用块不完整或重复')
    else:
        heading = '## 会议记录'
        if re.search(r'^## 会议记录\s*$', original, flags=re.MULTILINE):
            updated = re.sub(r'^(## 会议记录)[ \t]*$', lambda m: m[1] + '\n\n' + block,
                             original, count=1, flags=re.MULTILINE)
        else:
            updated = original.rstrip() + '\n\n' + heading + '\n\n' + block + '\n'
    if updated != original:
        write_text(page, updated, mode=page.stat().st_mode & 0o777, expected=original)
    return str(path)
