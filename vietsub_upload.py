"""Authenticated, content-addressed MP4 sources for Vietsub."""
import asyncio
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import uuid

from fastapi import HTTPException

from vietsub import LIMIT

_slots = threading.BoundedSemaphore(2)
_publish = threading.Lock()


def source_name(owner, digest):
    if not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise HTTPException(422, 'Invalid upload digest')
    return f'vietsub-source-{uuid.uuid5(uuid.NAMESPACE_URL, owner + ":" + digest).hex}.mp4'


def receipt(store, owner, digest):
    name = source_name(owner, digest)
    if store.media_owner(name) != owner:
        raise HTTPException(404, 'Source unavailable')
    return {'media_id': name}


def validate_source(path):
    with path.open('rb') as source:
        header = source.read(12)
    if header[4:8] != b'ftyp' or header[8:12] == b'qt  ':
        raise HTTPException(422, 'Expected MP4 video')
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-format_whitelist', 'mov',
            '-select_streams', 'V:0', '-show_entries', 'stream=width,height:format=duration',
            '-of', 'json', str(path)
        ], capture_output=True, check=True, timeout=12)
        probe = json.loads(result.stdout)
        seconds = float(probe['format']['duration'])
        video = probe['streams'][0]
        if not (math.isfinite(seconds) and 0 < seconds <= 120 and
                0 < video['width'] * video['height'] <= 3840 * 2160):
            raise ValueError()
    except FileNotFoundError:
        raise HTTPException(503, 'FFprobe unavailable') from None
    except (subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise HTTPException(422, 'Unsupported MP4 source') from None


async def receive(request, store, owner, digest, check, preflight):
    name = source_name(owner, digest)
    if request.headers.get('content-type', '').split(';')[0].lower() != 'video/mp4':
        raise HTTPException(415, 'Expected video/mp4')
    length = request.headers.get('content-length')
    if length and (not length.isdecimal() or len(length) > 9 or int(length) > LIMIT):
        raise HTTPException(413, 'MP4 exceeds size limit')
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, 'Uploads busy')
    try:
        if store.media_owner(name) != owner:
            preflight()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'source.mp4'
            checksum = hashlib.sha256()
            try:
                async with asyncio.timeout(180):
                    with path.open('wb') as dest:
                        async for part in request.stream():
                            if dest.tell() + len(part) > LIMIT:
                                raise HTTPException(413, 'MP4 exceeds size limit')
                            checksum.update(part)
                            dest.write(part)
            except TimeoutError:
                raise HTTPException(408, 'Upload timed out') from None
            if checksum.hexdigest() != digest:
                raise HTTPException(409, 'Upload digest mismatch')

            def publish():
                check()
                if store.media_owner(name) == owner:
                    return
                validate_source(path)
                with _publish:
                    check()
                    if store.media_owner(name) != owner:
                        store.write_media(name, path.read_bytes(), owner)

            await asyncio.to_thread(publish)
            return receipt(store, owner, digest)
    finally:
        _slots.release()
