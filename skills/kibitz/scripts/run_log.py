"""Local, append-only companion evidence with readable Markdown/HTML reports."""
import hashlib
import html
import json
import os
from pathlib import Path
import queue
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def private_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temp.open('x', encoding='utf-8') as out:
        os.chmod(temp, 0o600)
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write('\n')
    temp.replace(path)


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def retention(root, days=7, limit=20*1024**3, current=None):
    """Delete only complete, unpinned runs. Never remove a live owner's data."""
    candidates, total = [], 0
    for path in sorted(Path(root).glob('*')):
        if not path.is_dir() or path.is_symlink():
            continue
        size = sum(p.stat().st_size for p in path.rglob('*') if p.is_file() and not p.is_symlink())
        total += size
        try:
            meta = json.loads((path/'manifest.json').read_text())
        except (OSError, ValueError):
            continue
        if path == current or (path/'KEEP').exists() or alive(meta.get('pid')):
            continue
        candidates.append((path, size, path.stat().st_mtime))
    for path, size, changed in candidates:
        if time.time()-changed > days*86400 or total >= limit:
            shutil.rmtree(path)
            total -= size
    return total


HEADER = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; base-uri 'none'">
<title>Kibitz 运行记录</title><style>
body{font:16px/1.65 system-ui;margin:32px auto;max-width:1040px;padding:0 20px;color:#25323b;background:#f7f8fa}
section{background:white;border:1px solid #dce2e8;border-radius:10px;padding:18px;margin:16px 0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.6 ui-monospace,monospace}img{max-width:100%;max-height:480px}
summary{cursor:pointer;color:#37638a}a{color:#276590}h1,h2,h3{line-height:1.4}audio{max-width:100%}
</style><body><h1>Kibitz 运行记录</h1><p><a href="summary.html">运行统计与覆盖范围（停止后生成）</a></p><p>画面解析是同一轮模型报告的识别结果；决策摘要不是完整内部思考。未读取的帧没有解析。宿主钩子快照不等同于最终网络请求。</p>'''


def pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def transcript_text(channel):
    lines = []
    for item in channel.get('segments', []):
        lines.append('['+item.get('start_at', '?')+' — '+item.get('end_at', '?')+'] '+
                     str(item.get('id', '?'))+'\n'+item.get('text', ''))
    if not lines:
        state = channel.get('status', {})
        lines.append('该通道已关闭。' if state.get('enabled') is False else
                     '本轮没有新增最终转写；不代表没有声音。状态：'+str(state.get('status', '未知')))
    if channel.get('gaps'):
        lines.append('采集或转写缺口：\n'+pretty(channel['gaps']))
    return '\n\n'.join(lines)


def frame_text(items):
    if not isinstance(items, list):
        return '未提供，存在记录缺口。'
    return '\n\n'.join(item.get('frame_id', '?')+'（'+
        ('已读取' if item.get('status') == 'read' else '无法读取')+'）\n看到：'+item.get('observed', '')+
        '\n读到的文字：'+(item.get('visible_text') or '无')+'\n不确定：'+(item.get('uncertainties') or '未报告') for item in items)


def notebook_html(notebook):
    body = [HEADER.replace('href="summary.html"','href="../summary.html"'),
            '<h2>活动笔记 · r'+str(notebook['revision'])+'</h2>']
    statuses = dict(active='当前活动',background='后台活动',waiting='等待',completed='已完成',archived='已归档')
    labels = dict(context='背景',progress='进展',purpose='目的',goal='目标',unknowns='待确认',sources='资料来源')
    for tid, thread in notebook['threads'].items():
        body.append('<section><h2>'+html.escape(thread['title'])+'</h2><p>'+html.escape(tid)+' · '+
                    statuses.get(thread['status'],thread['status'])+'</p>')
        for key, content in thread['sections'].items():
            body.append('<h3>'+html.escape(labels.get(key,key))+'</h3><pre>'+html.escape(content)+'</pre>')
        questions = [q for q in notebook['questions'].values() if q['thread_id']==tid]
        for q in questions:
            body.append('<details><summary>提问：'+html.escape(q['text'])+'</summary><pre>'+html.escape(pretty(q))+'</pre></details>')
        body.append('</section>')
    body.append('</body></html>')
    return '\n'.join(body)


def parts(event):
    """Use only escaped text and recorder-generated relative artifact URLs."""
    kind, data = event['event'], event.get('data', {})
    title = {'run_started':'运行开始', 'request':'观察输入', 'model_response':'模型原始返回',
             'turn_result':'观察结果与执行', 'turn_error':'观察失败或中断', 'audio':'音频事件',
             'frame':'采集画面', 'feedback':'用户反馈', 'run_stopped':'运行结束',
             'observer':'OpenClaw 上下文与工具', 'runtime':'运行事件',
             'dialogue':'提问与口头回答', 'notebook_version':'活动笔记版本',
             'presentation':'通知与播报'}.get(kind, kind)
    clock = datetime.fromisoformat(event['time'].replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Shanghai'))
    title += ' · ' + clock.strftime('%H:%M:%S')
    if event.get('turn_index'):
        title = '第 '+str(event['turn_index'])+' 轮 · '+title
    elif event.get('turn_id'):
        title += ' · 请求 '+event['turn_id'][-8:]
    text, links, images, details = [], [], [], []
    if kind == 'run_started':
        text = ['运行编号：'+data['run_id']+'\n开始时间：'+clock.strftime('%Y-%m-%d %H:%M:%S')+
                '\n每轮依次展示输入画面、两路转写、模型识别、连续理解、决策摘要与实际执行。辅助事件可展开查看。']
        details = [('运行配置与记录边界', pretty(data))]
    elif kind == 'frame':
        text = [f"截图编号：{data['frame_id']}；采集时间：{data['captured_at']}。是否提供给模型请见各轮输入；只有模型回报的帧有识别记录。"]
        links = [('原图', data['artifact'])]
        details = [('截图详情', pretty(data))]
    elif kind == 'request':
        observation = data.get('observation', {})
        text = ['系统音轨转文字：\n'+transcript_text(observation.get('system_audio', {})),
                '麦克风转文字：\n'+transcript_text(observation.get('microphone', {})),
                ('活动笔记：沿用版本 r'+str(observation['activity_notebook']['revision'])+
                 '，共 '+str(len(observation['activity_notebook']['threads']))+' 条活动线索；完整内容见输入详情。'
                 if 'activity_notebook' in observation else
                 '此前活动笔记：\n'+observation.get('previous_activity_notes', ''))]
        for item in data.get('frames', []):
            images.append((item['frame_id']+' · '+item['captured_at'], item['artifact']))
        links = [('Kibitz 完整请求（不含宿主后续组装）', data['artifact'])]
        details = [('完整观察输入', pretty(observation))]
    elif kind == 'model_response':
        text = ['模型返回已在解析前保存。即使解析失败也可查看。']
        links = [('完整原始返回', data['artifact'])]
    elif kind == 'turn_result':
        reply = data['reply']
        decision = reply.get('decision')
        explanation = (str(decision.get('basis', ''))+'\n证据：'+pretty(decision.get('evidence', []))
                       if isinstance(decision, dict) else '未提供，存在记录缺口。')
        text = ['模型逐帧识别：\n'+frame_text(reply.get('frame_observations')),
                (('活动笔记沿用 r'+str(data['notebook']['revision'])+'，没有新进展，本轮无修改。'
                  if data['notebook']['base_revision']==data['notebook']['revision'] else
                  '活动笔记：r'+str(data['notebook']['base_revision'])+' → r'+str(data['notebook']['revision'])+
                  '\n本轮局部修改：\n'+pretty(data['notebook']['changes'])+
                  ('\n口头回答关联：\n'+pretty(data['notebook']['answers']) if data['notebook']['answers'] else ''))
                 if data.get('notebook') else '连续活动理解：\n'+reply.get('activity_notes', '')),
                '决策摘要（模型自述）：\n'+explanation,
                '模型候选评论：\n'+(reply.get('comment') or '保持沉默。'),
                '程序执行：\n'+pretty(data['execution']),
                '关注度与耗时：\n'+pretty(data.get('diagnostics', {}))]
        if data.get('notebook'):
            links.append(('查看此版本完整多线笔记', data['notebook']['artifact'].replace('.json','.html')))
    elif kind == 'notebook_version':
        text = ['完整活动笔记已归档为版本 r'+str(data['revision'])+'；后续无进展时继续引用该版本。']
        links = [('查看活动笔记', data['artifact'].replace('.json','.html'))]
    elif kind == 'observer':
        text = ['宿主事件：'+data['hook']+'；范围：'+data.get('coverage', '宿主观察钩子')]
        links = [('查看宿主上下文/工具记录（内容以引用去重保存）', data['artifact'])]
        details = [('宿主事件摘要', pretty(data))]
    elif kind == 'audio':
        text = [pretty(data)]
        artifact = data.get('payload', {}).get('artifact')
        if artifact:
            links = [('实际采集音频', artifact)]
    else:
        text = [pretty(data)]
    return title, text, links, images, details


def render_event(event):
    if event['event'] == 'audio' and event['data'].get('payload', {}).get('event') in ('level', 'level_summary'):
        return '', ''  # High-rate signal meters remain in canonical JSONL, outside the reading view.
    if event['event'] == 'runtime' and event['data'].get('event') == 'observation':
        return '', ''  # Legacy observation duplicates the complete turn_result above.
    title, texts, links, images, details = parts(event)
    md = ['\n## '+title+'\n'] + ['<pre>'+html.escape(t)+'</pre>\n' for t in texts]
    body = ['<section><h2>'+html.escape(title)+'</h2>']
    body += ['<pre>'+html.escape(t)+'</pre>' for t in texts]
    for label, href in links:
        md.append(f'[{label}]({href})\n')
        body.append('<p><a href="'+html.escape(href, quote=True)+'">'+html.escape(label)+'</a></p>')
    for label, href in images:
        md.append(f'![{label}]({href})\n')
        body.append('<figure><img loading="lazy" src="'+html.escape(href, quote=True)+'"><figcaption>'+html.escape(label)+'</figcaption></figure>')
    for label, content in details:
        md.append('<details><summary>'+html.escape(label)+'</summary>\n\n<pre>'+html.escape(content)+'</pre>\n</details>\n')
        body.append('<details><summary>'+html.escape(label)+'</summary><pre>'+html.escape(content)+'</pre></details>')
    body.append('</section>\n')
    if event['event'] in ('frame', 'audio', 'observer'):
        body = ['<details><summary>'+html.escape(title)+'</summary>'+''.join(body)+'</details>\n']
    return '\n'.join(md), '\n'.join(body)


def rebuild(path):
    path = Path(path)
    for snapshot in (path/'artifacts').glob('notebook-r*.json'):
        view = snapshot.with_suffix('.html')
        with view.open('w') as out:
            os.chmod(view, 0o600)
            out.write(notebook_html(json.loads(snapshot.read_text())))
    # Write temporary outputs; a failed rebuild leaves the previous reports intact.
    md_path, ht_path = path/'report.md.tmp', path/'report.html.tmp'
    with md_path.open('w') as md, ht_path.open('w') as ht:
        os.chmod(md_path, 0o600); os.chmod(ht_path, 0o600)
        md.write('# Kibitz 运行记录\n\n逐帧观察与决策摘要是模型自述；不是完整内部思考。\n')
        ht.write(HEADER)
        with (path/'events.jsonl').open() as source:
            for line in source:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # Recover complete events after interrupted final append.
                a, b = render_event(event); md.write(a); ht.write(b)
        ht.write('</body></html>')
    md_path.replace(path/'report.md'); ht_path.replace(path/'report.html')
    return dict(markdown=str(path/'report.md'), html=str(path/'report.html'))


class RunLog:
    def __init__(self, home, config, *, max_bytes=20*1024**3, retention_days=7, captures=False):
        self.home = Path(home)
        self.root = self.home/'runs'
        self.root.mkdir(exist_ok=True, parents=True, mode=0o700)
        retention(self.root, days=retention_days, limit=max_bytes)
        self.path = self.root/(datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
        self.path.mkdir(mode=0o700)
        for name in ('artifacts', 'observer', 'audio'):
            (self.path/name).mkdir(mode=0o700)
        self.manifest = dict(schema=1, run_id=self.path.name, pid=os.getpid(), started_at=stamp(),
            status='running', config=config, vision='same_turn_model_report_no_local_ocr',
            retention=dict(days=retention_days, max_bytes=max_bytes),
            host_coverage='llm_input assembly snapshot + tools + agent_end; NOT final provider wire payload',
            internal_reasoning='unavailable unless explicitly exposed by backend; decision is a short self-report')
        if captures:
            self.manifest['capture_events'] = 'capture/events.jsonl'
        private_json(self.path/'manifest.json', self.manifest)
        self.queue = queue.Queue(maxsize=256)
        self.error = None
        self.closing = False
        self.frames = {}
        self.lock = threading.RLock()
        self.routes = []
        self.turn_numbers = {}
        self.observer_seen = set()
        self.observer_index = []
        self.max_bytes = max_bytes
        self.retention_days = retention_days
        self.last_budget = 0
        self.pending_bytes = 0
        self.audio_levels = {}
        self.audio_speech = {}
        self.notebook_versions = set()
        self.thread = threading.Thread(target=self._loop, name='kibitz-log', daemon=True)
        self.thread.start()
        self.emit('run_started', self.manifest)

    def fail(self, reason):
        with self.lock:
            if self.error:
                return
            self.error = reason
        try:
            private_json(self.path/'recording-error.json', dict(time=stamp(), error=reason))
        except OSError:
            pass

    def emit(self, kind, data, turn_id=None, binary=None):
        if self.closing or self.error:
            return False
        event = dict(event=kind, time=stamp(), monotonic_ns=time.monotonic_ns(),
                     run_id=self.path.name, turn_id=turn_id,
                     turn_index=self.turn_numbers.get(turn_id), data=data)
        # Freeze data at occurrence, not later when the writer catches up.
        serialized = json.dumps(event, ensure_ascii=False)
        size = len(serialized.encode()) + (len(binary[1]) if binary else 0)
        with self.lock:
            if self.pending_bytes + size > 64*1024**2:
                self.fail('Log memory queue exceeded 64 MiB; recording incomplete')
                return False
            self.pending_bytes += size
        try:
            self.queue.put_nowait((serialized, binary, size))
            return True
        except queue.Full:
            with self.lock:
                self.pending_bytes -= size
            self.fail('Log event queue overflow; recording incomplete')
            return False

    def frame(self, path, captured_at, capture_record=None):
        key = str(path)
        with self.lock:
            if key in self.frames:
                return self.frames[key]
            if capture_record:
                item = dict(capture_record, artifact='capture/'+capture_record['artifact'])
                binary = None
            else:
                content = Path(path).read_bytes()
                ident = 'F'+str(len(self.frames)+1).zfill(6)
                artifact = 'artifacts/'+hashlib.sha256(content).hexdigest()+'.jpg'
                item = dict(frame_id=ident, captured_at=captured_at, artifact=artifact,
                            original_path=key)
                binary = (artifact, content)
            self.frames[key] = item
        self.emit('frame', item, binary=binary)
        return item

    def request(self, ident, params, observation, frames):
        self.turn_numbers[ident] = len(self.turn_numbers)+1
        artifact = 'artifacts/request-'+ident+'.json'
        self.emit('request', dict(artifact=artifact, observation=observation, frames=frames), ident,
                  binary=(artifact, pretty(params).encode()))
        registry = Path('~/.kibitz/observer-routes').expanduser()
        registry.mkdir(parents=True, exist_ok=True, mode=0o700)
        route = registry/(ident+'.json')
        private_json(route, dict(runId=ident, sessionKey=params['sessionKey'], pid=os.getpid(),
                                directory=str(self.path), expires=time.time()+params['timeout']+60))
        self.routes.append(route)

    def response(self, ident, data):
        artifact = 'artifacts/response-'+ident+'.json'
        self.emit('model_response', dict(artifact=artifact), ident,
                  binary=(artifact, pretty(data).encode()))

    def notebook_snapshot(self, notebook):
        artifact = 'artifacts/notebook-r'+str(notebook['revision'])+'.json'
        if notebook['revision'] in self.notebook_versions:
            return artifact.replace('.json','.html')
        self.notebook_versions.add(notebook['revision'])
        self.emit('notebook_version', dict(revision=notebook['revision'], artifact=artifact),
                  binary=(artifact, pretty(notebook).encode()))
        return artifact.replace('.json','.html')

    def audio_directory(self, source, epoch):
        folder = self.path/'audio'/(source+'-'+epoch)
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder

    def audio_event(self, source, epoch, payload):
        payload = dict(payload)
        key = (source, epoch)
        if payload.get('event') == 'level':
            with self.lock:
                item = self.audio_levels.setdefault(key, dict(event='level_summary', started=stamp(),
                    monotonic_start=time.monotonic(), samples=0, peak_max=0))
                item.update(samples=item['samples']+1, peak_max=max(item['peak_max'], payload.get('peak', 0)),
                            buffers=payload.get('buffers'), ended=stamp())
            self.flush_audio_levels()
            return
        if payload.get('event') == 'speech':
            with self.lock:
                if self.audio_speech.get(key) == payload.get('detected'):
                    return
                self.audio_speech[key] = payload.get('detected')
        if payload.get('event') in ('stopped', 'error', 'safety_pause', 'recording_error'):
            self.flush_audio_levels(force=True)
        if payload.get('path'):
            try:
                payload['artifact'] = str(Path(payload.pop('path')).relative_to(self.path))
            except ValueError:
                payload.pop('path', None)
        self.emit('audio', dict(source=source, capture_epoch=epoch, received_at=stamp(), payload=payload))
        if payload.get('event') == 'recording_error':
            self.fail('Raw audio recording failed; see audio event log')

    def flush_audio_levels(self, force=False):
        ready = []
        with self.lock:
            for key, item in list(self.audio_levels.items()):
                if force or time.monotonic()-item['monotonic_start'] >= 10:
                    ready.append((key, self.audio_levels.pop(key)))
        for (source, epoch), item in ready:
            item.pop('monotonic_start', None)
            self.emit('audio', dict(source=source, capture_epoch=epoch, received_at=stamp(), payload=item))

    def _observers(self, events, md, ht):
        for path in sorted((self.path/'observer').glob('event-*.json')):
            if path.name in self.observer_seen:
                continue
            try:
                info = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            self.observer_seen.add(path.name)
            data = dict(hook=info['hook'], coverage=info.get('coverage'), artifact='observer/'+path.name)
            if info['hook'] == 'user_feedback':
                event = dict(event='feedback', time=info['time'], run_id=self.path.name,
                             turn_id=info.get('runId'), data=info['payload'])
            else:
                # A readable host detail page expands deduplicated references.
                payload = info.get('payload', {})
                def expand(value):
                    if isinstance(value, dict) and set(value) == {'$ref'}:
                        reference = value['$ref']
                        if Path(reference).name != reference:
                            return {'unavailable': 'Invalid observer artifact reference'}
                        try:
                            return json.loads((self.path/'observer'/reference).read_text())
                        except (OSError, ValueError):
                            return {'unavailable': reference}
                    if isinstance(value, list):
                        return [expand(v) for v in value]
                    if isinstance(value, dict):
                        return {k:expand(v) for k,v in value.items()}
                    return value
                display = self.path/'observer'/(path.stem+'.html')
                with display.open('w') as out:
                    os.chmod(display, 0o600)
                    out.write(HEADER.replace('href="summary.html"', 'href="../summary.html"')+'<h2>'+html.escape(info['hook'])+'</h2><pre>'+html.escape(pretty(expand(payload)))+'</pre></body></html>')
                data['artifact'] = 'observer/'+display.name
                event = dict(event='observer', time=info['time'], run_id=self.path.name,
                             turn_id=info.get('runId'), turn_index=self.turn_numbers.get(info.get('runId')), data=data)
            self.observer_index.append(dict(runId=info.get('runId'), hook=info['hook']))
            self._write(event, events, md, ht)
        error = self.path/'observer-error.json'
        if error.exists():
            self.fail('OpenClaw observer failed; see observer-error.json')

    def _write(self, event, events, md, ht):
        events.write(json.dumps(event, ensure_ascii=False)+'\n'); events.flush()
        a, b = render_event(event); md.write(a); ht.write(b)
        md.flush(); ht.flush()

    def _loop(self):
        try:
            paths = [self.path/name for name in ('events.jsonl', 'report.md', 'report.html')]
            with paths[0].open('a') as events, paths[1].open('w') as md, paths[2].open('w') as ht:
                for path in paths:
                    path.chmod(0o600)
                md.write('# Kibitz 运行记录\n\n识别结果与决策摘要是模型自述；完整内部思考不可获取。\n')
                ht.write(HEADER)
                while True:
                    try:
                        item = self.queue.get(timeout=.25)
                    except queue.Empty:
                        self._observers(events, md, ht)
                        continue
                    if item is None:
                        self.queue.task_done()
                        self._observers(events, md, ht)
                        break
                    serialized, binary, size = item
                    try:
                        if binary:
                            destination = self.path/binary[0]
                            if not destination.exists():
                                with destination.open('xb') as target:
                                    os.chmod(destination, 0o600); target.write(binary[1])
                        event = json.loads(serialized)
                        if event['event'] == 'notebook_version':
                            view = (self.path/event['data']['artifact']).with_suffix('.html')
                            with view.open('w') as out:
                                os.chmod(view, 0o600)
                                out.write(notebook_html(json.loads(binary[1])))
                        self._write(event, events, md, ht)
                        self._observers(events, md, ht)
                        if time.monotonic()-self.last_budget > 30:
                            self.last_budget = time.monotonic()
                            if retention(self.root, current=self.path, days=self.retention_days, limit=self.max_bytes) >= self.max_bytes:
                                self.fail('Log disk budget reached; recording incomplete')
                    finally:
                        with self.lock:
                            self.pending_bytes -= size
                        self.queue.task_done()
                ht.write('</body></html>')
        except BaseException as error:
            self.fail('Log writer failed: '+type(error).__name__)

    def close(self, outcome=None):
        if self.closing:
            return
        self.flush_audio_levels(force=True)
        self.emit('run_stopped', dict(outcome=outcome, recording_error=self.error))
        self.closing = True
        if self.thread.is_alive():
            try:
                self.queue.put(None, timeout=5)
            except queue.Full:
                self.fail('Log could not drain on shutdown')
            self.thread.join(timeout=10)
        if self.thread.is_alive():
            self.fail('Log writer did not stop')
        for route in self.routes:
            route.unlink(missing_ok=True)
        self.manifest.update(status='incomplete' if self.error else 'stopped', stopped_at=stamp(),
                             recording_error=self.error, observer_events=self.observer_index)
        requests = []
        try:
            requests = [json.loads(line)['turn_id'] for line in (self.path/'events.jsonl').read_text().splitlines()
                        if json.loads(line)['event'] == 'request']
        except (OSError, ValueError):
            pass
        observed = {e['runId'] for e in self.observer_index if e['hook'] == 'llm_input'}
        self.manifest['missing_host_input_snapshots'] = [r for r in requests if r not in observed]
        self.manifest['provider_wire_payloads_recorded'] = False
        private_json(self.path/'manifest.json', self.manifest)
        try:
            summarize(self.path)
        except (OSError, ValueError, TypeError, AttributeError):
            self.fail('Could not generate run summary')


def feedback(path, text, turn_id=None):
    path = Path(path)
    manifest = json.loads((path/'manifest.json').read_text())
    if not turn_id:
        turns = [json.loads(line) for line in (path/'events.jsonl').read_text().splitlines()]
        turn_id = next((e['turn_id'] for e in reversed(turns)
                        if e['event'] == 'turn_result' and e['data']['reply'].get('comment')
                        and not e['data']['execution'].get('suppression')), None)
    event = dict(event='feedback', time=stamp(), run_id=manifest['run_id'], turn_id=turn_id,
                 data=dict(text=text))
    # Separate producer inbox; the recorder imports it while live, rebuild imports after stop.
    target = path/'observer'/('event-'+uuid.uuid4().hex+'.json')
    private_json(target, dict(hook='user_feedback', time=event['time'], runId=turn_id,
                              coverage='explicit user feedback', payload=dict(text=text)))
    if manifest['status'] != 'running' or not alive(manifest['pid']):
        with (path/'events.jsonl').open('a') as out:
            out.write(json.dumps(event, ensure_ascii=False)+'\n')
        rebuild(path)
        summarize(path)
    return dict(recorded=True, turn_id=turn_id, report=str(path/'report.html'))


def summarize(path):
    path = Path(path)
    manifest = json.loads((path/'manifest.json').read_text())
    counts, durations, suppressed = {}, [], {}
    selected = 0
    with (path/'events.jsonl').open() as events:
        for line in events:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            name = event['event']; counts[name] = counts.get(name, 0)+1
            if name == 'turn_result':
                execution = event['data']['execution']
                selected += bool(execution.get('selected'))
                reason = execution.get('suppression')
                if reason: suppressed[reason] = suppressed.get(reason, 0)+1
                duration = (event['data'].get('diagnostics', {}).get('agent_timing') or {}).get('total_ms')
                if isinstance(duration, (int, float)): durations.append(duration)
    durations.sort()
    elapsed = max(1, (datetime.fromisoformat(manifest.get('stopped_at', stamp()))-
                      datetime.fromisoformat(manifest['started_at'])).total_seconds())
    summary = dict(run_id=manifest['run_id'], duration_seconds=round(elapsed, 1), counts=counts,
        selected_comments=selected, selected_comments_per_minute=round(selected/elapsed*60, 2),
        suppressed=suppressed, full_agent_latency_ms=dict(
            median=durations[len(durations)//2] if durations else None,
            p95=durations[min(len(durations)-1, int(len(durations)*.95))] if durations else None),
        missing_host_input_snapshots=manifest.get('missing_host_input_snapshots', []),
        provider_wire_payloads_recorded=False, recording_error=manifest.get('recording_error'))
    private_json(path/'summary.json', summary)
    with (path/'summary.html').open('w') as out:
        os.chmod(path/'summary.html', 0o600)
        out.write(HEADER+'<h2>运行统计与覆盖范围</h2><pre>'+html.escape(pretty(summary))+'</pre></body></html>')
    return summary
