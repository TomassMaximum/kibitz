#!/usr/bin/env python3
"""Record with Kibitz Capture and archive minutes supplied by the active agent."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4
from urllib.parse import quote, urlencode

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parents[2] / 'capture' / 'scripts'))
from capture_core.manifest import update_manifest, write_manifest
from capture_runtime import record
from meeting_codex import executable as codex_executable
from meeting_live import LiveMeeting
from meeting_runtime import Timeline, recent_speech
from meeting_store import clean_archived_media, local_context, publish, read_json, validate, write_json

TERMINAL = {'ready', 'archived', 'failed'}


def stamp():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


@contextmanager
def lease(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / 'active.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock


def locate(home, ident=None):
    if ident is None:
        pointer = home / 'current.json'
        if not pointer.is_file():
            raise ValueError('没有已登记的会议')
        ident = read_json(pointer)['meeting_id']
    if not re.fullmatch(r'[a-f0-9]{32}', ident):
        raise ValueError('无效的会议编号')
    return home / 'runs' / ident


def status(home, run):
    result = capture_status(home, run)
    live = run / 'live.json'
    if result.get('live_enabled') and live.is_file():
        result['live'] = read_json(live)
    return result


def capture_status(home, run):
    state = read_json(run / 'manifest.json')
    if state['status'] in TERMINAL:
        return state
    with lease(home) as lock:
        state = read_json(run / 'manifest.json')
        if state['status'] in TERMINAL:
            return state
        if lock:
            return dict(state, status='failed', error='采集进程已退出，可从保留的证据整理')
    capture = run / 'capture' / 'manifest.json'
    if state['status'] == 'finalizing':
        return state
    if (run / 'stop').exists():
        return dict(state, status='stopping')
    if capture.is_file():
        current = read_json(capture)
        if current['status'] in {'recording', 'paused'}:
            return dict(state, status=current['status'], pause_reasons=current.get('pause_reasons', []))
    return state


def start(home, args):
    if sys.platform != 'darwin':
        raise RuntimeError('Kibitz 桌面采集需要 macOS')
    sources = dict(screen=not args.no_screen, microphone=not args.no_microphone,
                   system_audio=not args.no_system_audio)
    if args.display < 1 or not any(sources.values()) or (args.audio_app and not sources['system_audio']):
        raise ValueError('请选择有效显示器和采集通道')
    root = args.knowledge_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError('请选择现有知识库目录')
    context = local_context(path.expanduser().resolve(strict=True) for path in args.reference)
    title = args.title.strip()
    if not title:
        raise ValueError('需要会议标题')
    live_config = {}
    if args.live:
        context_root = (args.context_root or root).expanduser().resolve(strict=True)
        if not context_root.is_dir():
            raise ValueError('实时背景知识库需要现有目录')
        live_config = dict(live_enabled=True, context_root=str(context_root), live_images=args.live_images,
                           codex=codex_executable())
        if not live_config['codex']:
            raise ValueError('没有找到 Codex CLI，无法开启实时窗口')
    elif args.live_images or args.context_root:
        raise ValueError('实时背景和关键帧配置需要 --live')
    with lease(home) as lock:
        if lock is None:
            raise RuntimeError('已有会议正在采集')
        run = locate(home, uuid4().hex)
        run.mkdir(mode=0o700, parents=True)
        config = dict(**sources, display=args.display, audio_language=args.language,
                      audio_app=args.audio_app, screen_interval=5, fixed_screen_interval=5,
                      helper_home=str(home))
        if args.live:
            config['exclude_screen_bundle'] = 'local.kibitz.meeting'
        state = dict(meeting_id=run.name, status='starting', title=title, created_at=stamp(),
                     knowledge_root=str(root), context=str(run / 'context.json'), capture=config,
                     directory=str(run), events=str(run / 'capture' / 'events.jsonl'), **live_config)
        write_json(run / 'context.json', context)
        write_json(run / 'manifest.json', state)
        write_json(home / 'current.json', dict(meeting_id=run.name))
        argv = [sys.executable, str(SCRIPT), '--home', str(home), '_worker', run.name, str(lock.fileno())]
        try:
            with (run / 'worker.log').open('ab') as log:
                subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 pass_fds=(lock.fileno(),), start_new_session=True)
        except OSError as error:
            write_json(run / 'manifest.json', dict(state, status='failed', error=str(error)))
            raise
    if args.live:
        url = 'kibitz-meeting://live?' + urlencode(dict(id=run.name))
        bundle = Path('~/Applications/Kibitz Meeting.app').expanduser()
        target = ['-a', str(bundle)] if bundle.is_dir() else ['-b', 'local.kibitz.meeting']
        try:
            subprocess.run(['/usr/bin/open', *target, url], check=True, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            state['window_error'] = '实时分析已请求，无法打开 Kibitz 小窗，请检查菜单栏 App 是否已构建。'
    return state


def worker(home, run, fd):
    with os.fdopen(fd, 'a+b') as lock:
        if not os.path.samestat(os.fstat(lock.fileno()), (home / 'active.lock').stat()):
            raise ValueError('无效的会议进程锁')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = read_json(run / 'manifest.json')
        stopping, finished = threading.Event(), threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())

        def watch_stop():
            while not finished.wait(0.1):
                if (run / 'stop').exists():
                    stopping.set()
                    return

        capture = run / 'capture'
        capture.mkdir(mode=0o700)
        write_manifest(capture, dict(run_id='capture', status='starting'))
        watch = threading.Thread(target=watch_stop, daemon=True)
        watch.start()
        live = None
        analysis = None
        try:
            if state.get('live_enabled'):
                live = LiveMeeting(run, state, stopping)
                analysis = threading.Thread(target=live.loop, daemon=True)
                analysis.start()
            record(capture, state['capture'], stopping)
            update_manifest(capture, status='stopped', finished_at=stamp())
            state.update(status='ready', finished_at=stamp())
        except Exception as error:
            update_manifest(capture, status='failed', error=str(error), finished_at=stamp())
            state.update(status='failed', error=str(error), finished_at=stamp())
        finally:
            finished.set()
            watch.join()
            stopping.set()
            if live is not None:
                if analysis is not None:
                    analysis.join()
                try:
                    if state['status'] == 'ready' or timeline(run).evidence:
                        write_json(run / 'manifest.json', dict(state, status='finalizing'))
                        minutes = live.final()
                        archive_minutes(run, state, minutes, live.timeline, finalizing=True)
                        live.save(phase='archived', summary=minutes['summary'], items=minutes['items'])
                except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                    live.save(phase='error', error=str(error))
                finally:
                    live.close()
            write_json(run / 'manifest.json', state)
    return int(state['status'] == 'failed')


def stop(home, run, wait=True):
    state = status(home, run)
    if state['status'] in TERMINAL:
        return state
    (run / 'stop').touch(mode=0o600)
    if not wait:
        return status(home, run)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        state = status(home, run)
        if state['status'] in TERMINAL:
            return state
        time.sleep(0.15)
    return status(home, run)


def timeline(run):
    result = Timeline(run / 'capture')
    result.read()
    return result


def evidence(run, args):
    data = timeline(run)
    remaining = [e for e in data.evidence.values() if e['id'] > args.after
                 and (args.kind == 'all' or (args.kind == 'screen') == ('image' in e))]
    page = remaining[:args.limit]
    return dict(events=page, after=page[-1]['id'] if page else args.after,
                more=len(remaining) > len(page), coverage_gaps=len(data.coverage_gaps))


def archive(home, run, args):
    with lease(home) as lock:
        if lock is None:
            raise ValueError('请等待采集结束后再归档')
        state = read_json(run / 'manifest.json')
        if state['status'] == 'archived':
            if state.get('media_cleanup') in {'pending', 'incomplete'}:
                finish_cleanup(run, state, timeline(run))
                write_json(run / 'manifest.json', state)
            return state
        # A released lease also identifies a worker interrupted before writing its final manifest.
        data = timeline(run)
        if not (run / 'capture' / 'events.jsonl').is_file():
            raise ValueError('没有可整理的采集记录')
        supplied = json.load(sys.stdin) if args.minutes == '-' else read_json(Path(args.minutes))
        archive_minutes(run, state, supplied, data)
        write_json(run / 'manifest.json', state)
        return state


def archive_minutes(run, state, minutes, data, finalizing=False):
    if not isinstance(minutes, dict) or ('title' in minutes and not isinstance(minutes['title'], str)):
        raise ValueError('纪要需要 JSON 对象，title 为文本')
    validate(minutes, data.evidence)
    if not data.evidence:
        minutes = dict(summary='本次录制没有可辨认的会议证据。', items=[])
    incomplete = state['status'] != 'ready' or data.coverage_gaps
    state.update(finished_at=state.get('finished_at') or stamp(),
                 coverage='部分采集缺失，请按会议证据核对' if incomplete else '录制已结束，结论依据可辨认证据')
    draft = run / 'minutes.json'
    if draft.exists() and read_json(draft) != minutes:
        raise ValueError('已有待归档的纪要，请复用本地 minutes.json')
    write_json(draft, minutes)
    write_json(run / 'manifest.json', dict(state, status='finalizing') if finalizing else state)
    result, digest = publish(Path(state['knowledge_root']), state, minutes, data.evidence)
    state.update(status='archived', archive=result, archive_sha256=digest, media_cleanup='pending')
    state.pop('error', None)
    write_json(run / 'manifest.json', state)
    finish_cleanup(run, state, data)


def finish_cleanup(run, state, data):
    try:
        count = clean_archived_media(run, state, data)
    except (ValueError, OSError, RuntimeError, KeyError) as error:
        state.update(media_cleanup='incomplete', media_cleanup_error=str(error))
    else:
        state.update(media_cleanup='done', media_removed=count)
        state.pop('media_cleanup_error', None)


def ask(home, run, question):
    state = capture_status(home, run)
    if state['status'] != 'recording' or not state.get('live_enabled'):
        raise ValueError('仅在实时会议采集期间可向本场 Codex 提问')
    question = question.strip()
    if not question or len(question) > 1000:
        raise ValueError('请输入 1–1000 字的会议问题')
    write_json(run / 'questions' / f'{time.time_ns()}-{uuid4().hex}.json', dict(question=question))
    return dict(queued=True, meeting_id=run.name)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path('~/.kibitz-agent-meeting'))
    commands = parser.add_subparsers(dest='command', required=True)
    begin = commands.add_parser('start')
    link = commands.add_parser('link')
    for entry in (begin, link):
        entry.add_argument('--knowledge-root', type=Path, required=True)
        entry.add_argument('--title', required=True)
    begin.add_argument('--reference', type=Path, action='append', default=[])
    for source in ('screen', 'system-audio', 'microphone'):
        begin.add_argument('--no-' + source, action='store_true')
    begin.add_argument('--display', type=int, default=1)
    begin.add_argument('--language', default='zh_CN')
    begin.add_argument('--audio-app', action='append', default=[])
    for entry in (begin, link):
        entry.add_argument('--live', action='store_true')
        entry.add_argument('--context-root', type=Path)
    begin.add_argument('--live-images', action='store_true')
    for name in ('status', 'stop', 'evidence', 'archive', 'ask', '_worker'):
        commands.add_parser(name).add_argument('meeting_id', nargs=None if name == '_worker' else '?')
    commands.choices['_worker'].add_argument('fd', type=int)
    commands.choices['archive'].add_argument('--minutes', required=True)
    commands.choices['status'].add_argument('--preview', action='store_true', help='include a short local transcription preview')
    commands.choices['stop'].add_argument('--no-wait', action='store_true')
    commands.choices['ask'].add_argument('--question', required=True)
    selection = commands.choices['evidence']
    selection.add_argument('--after', type=int, default=0)
    selection.add_argument('--limit', type=int, choices=range(1, 501), metavar='1–500', default=150)
    selection.add_argument('--kind', choices=('all', 'speech', 'screen'), default='speech')
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    try:
        if args.command == 'link':
            root = args.knowledge_root.expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError('请选择现有知识库目录')
            fields = dict(root=str(root), title=args.title)
            if args.live:
                fields['live'] = '1'
                if args.context_root:
                    fields['context'] = str(args.context_root.expanduser().resolve(strict=True))
            query = urlencode(fields, quote_via=quote)
            print('[准备会议](kibitz-meeting://prepare?' + query + ')')
            return 0
        if args.command == 'start':
            result = start(home, args)
        elif args.command == 'status' and not args.meeting_id and not (home / 'current.json').is_file():
            result = dict(status='idle')
        else:
            run = locate(home, args.meeting_id)
            if args.command == '_worker':
                return worker(home, run, args.fd)
            if args.command == 'evidence':
                result = evidence(run, args)
            elif args.command == 'archive':
                if args.minutes == '@existing':
                    args.minutes = str(run / 'minutes.json')
                result = archive(home, run, args)
            elif args.command == 'ask':
                question = sys.stdin.read(1001) if args.question == '-' else args.question
                result = ask(home, run, question)
            elif args.command == 'stop':
                result = stop(home, run, not args.no_wait)
            else:
                result = status(home, run)
                if args.preview and result.get('live_enabled') and result['status'] in {'recording', 'paused'}:
                    result['recent_speech'] = recent_speech(run / 'capture')
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(json.dumps(dict(error=str(error)), ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
