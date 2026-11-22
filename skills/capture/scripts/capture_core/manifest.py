"""Atomic capture manifest updates for the CLI and the recorder worker."""

import json
import uuid


MANIFEST = 'manifest.json'


def write_manifest(directory, manifest):
    temporary = directory / ('.manifest-' + uuid.uuid4().hex)
    try:
        with temporary.open('x', encoding='utf-8') as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        temporary.replace(directory / MANIFEST)
    finally:
        temporary.unlink(missing_ok=True)


def read_manifest(directory):
    with (directory / MANIFEST).open(encoding='utf-8') as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict) or manifest.get('run_id') != directory.name:
        raise ValueError('Capture manifest does not match run ' + directory.name)
    return manifest


def update_manifest(directory, **changes):
    manifest = read_manifest(directory)
    manifest.update(changes)
    write_manifest(directory, manifest)
