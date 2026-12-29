"""Standalone capture lifecycle. Consumers read the archive as it grows."""
from pathlib import Path
import sys
import tempfile

from capture_core.archive import CaptureArchive
from capture_core.inputs import CaptureRuntime
from capture_core.manifest import update_manifest


def capture_loop(runtime, archive, directory, stopping):
    previous_status = None
    while not stopping.is_set():
        if archive.error or runtime.sampler.error:
            raise RuntimeError(archive.error or str(runtime.sampler.error))
        try:
            runtime.recover_watcher()
            runtime.health()
            if runtime.pause.is_set():
                runtime.close_inputs()
                runtime.resume()
            if runtime.allowed():
                runtime.ensure_inputs()
                runtime.audio_controls()
        except InterruptedError:
            if not stopping.is_set() and not runtime.pause.is_set():
                raise
        snapshot = runtime.snapshot()
        status = 'recording' if snapshot['monitoring'] else 'paused'
        state = status, snapshot['pause_reasons']
        if state != previous_status and not stopping.is_set():
            update_manifest(directory, status=status, pause_reasons=state[1])
            previous_status = state
        stopping.wait(0.1)


def record(directory, config, stopping):
    directory = Path(directory)
    archive = CaptureArchive(directory)
    try:
        sources = [name for name in ('screen', 'microphone', 'system_audio') if config[name]]
        if archive.emit('capture_started', dict(sources=sources)) is None:
            raise RuntimeError(archive.error or 'Capture archive is unavailable')
        if not stopping.is_set():
            if sys.platform != 'darwin':
                raise RuntimeError('Desktop capture requires macOS')
            with tempfile.TemporaryDirectory(prefix='samples-', dir=directory) as temporary:
                runtime = CaptureRuntime(Path(temporary), stopping, Path(config['helper_home']),
                    display=config['display'], screen=config['screen'],
                    system_audio=config['system_audio'], microphone=config['microphone'],
                    audio_language=config['audio_language'], audio_apps=config['audio_app'],
                    archive=archive, max_screen_interval=config['screen_interval'],
                    fixed_screen_interval=config.get('fixed_screen_interval'),
                    exclude_screen_bundle=config.get('exclude_screen_bundle'))
                try:
                    runtime.start()
                    capture_loop(runtime, archive, directory, stopping)
                except InterruptedError:
                    if not stopping.is_set():
                        raise
                finally:
                    runtime.close()
        if archive.error:
            raise RuntimeError(archive.error)
        archive.emit('capture_stopped', {})
    except Exception as error:
        archive.emit('capture_error', dict(message=str(error)))
        raise
    finally:
        archive.close()
    if archive.error:
        raise RuntimeError(archive.error)
