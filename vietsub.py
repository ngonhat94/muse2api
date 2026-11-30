"""Mandarin library video -> Vietnamese subtitles and an owned subtitled MP4."""
from functools import lru_cache
import html
import json
import math
import os
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from fastapi import HTTPException
from shorts_render import Pipeline, capability as ffmpeg_capability

LIMIT = 64 * 1024**2
WORKER = Path(__file__).with_name('vietsub_worker.py').resolve()


@lru_cache(maxsize=4)
def runtime_ready(python, modified):
    # Probe optional dependencies without loading weights into the API process.
    script = ("from importlib.util import find_spec; "
              "raise SystemExit(not all(find_spec(m) for m in "
              "('qwen_asr','torch','transformers','sentencepiece','accelerate','sacremoses')))")
    try:
        return subprocess.run([python, '-I', '-c', script], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env={'PATH': os.defpath}, timeout=5).returncode == 0 and ffmpeg_capability()['burn_captions']
    except (OSError, subprocess.TimeoutExpired):
        return False


def settings():
    paths = [os.getenv('MUSE_VIETSUB_' + key, '') for key in ('PYTHON', 'ASR', 'ALIGNER', 'TRANSLATOR')]
    if not all(Path(p).is_absolute() for p in paths):
        return None
    if not Path(paths[0]).is_file() or not os.access(paths[0], os.X_OK):
        return None
    for directory in map(Path, paths[1:]):
        if not (directory / 'config.json').is_file() or not (
                any(directory.glob('*.safetensors')) or any(directory.glob('pytorch_model*.bin'))):
            return None
    return paths if runtime_ready(paths[0], Path(paths[0]).stat().st_mtime_ns) else None


def translate(root, paths):
    env = {'PATH': os.defpath, 'HOME': str(root), 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
           'HF_HUB_DISABLE_TELEMETRY': '1', 'OMP_NUM_THREADS': '2'}
    output = root / 'cues.json'
    subprocess.run([paths[0], str(WORKER), str(root/'speech.wav'), str(output), *paths[1:]],
                   env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=900, check=True)
    if output.stat().st_size > 256 * 1024:
        raise ValueError('Caption limit exceeded')
    return json.loads(output.read_text(encoding='utf-8'))


def captions(cues, duration, fmt):
    if not isinstance(cues, list) or not 1 <= len(cues) <= 500:
        raise ValueError('Empty or excessive cues')
    def stamp(ms):
        sep = ',' if fmt == 'srt' else '.'
        return f'{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}{sep}{ms%1000:03}'
    blocks = []
    previous = 0
    for cue in cues:
        start, end = cue['start'], cue['end']
        if type(start) is not int or type(end) is not int or not previous <= start < end <= duration:
            raise ValueError('Invalid timestamps')
        previous = end
        text = ' '.join(cue['text'].split()).translate(str.maketrans({'{':'｛','}':'｝','\\':'＼'}))
        if not text or len(text) > 512 or any(ord(ch) < 32 for ch in text):
            raise ValueError('Invalid caption')
        blocks.append(f'{len(blocks)+1}\n{stamp(start)} --> {stamp(end)}\n{html.escape(text, quote=False)}\n')
    return ('WEBVTT\n\n' if fmt == 'vtt' else '') + '\n'.join(blocks)


def render(store, owner, media, root, check, recognize):
    pipe = Pipeline(store, owner, root, time.monotonic()+1100)
    source = pipe.local(media, 'input.mp4', LIMIT)
    safe = ['-protocol_whitelist', 'file', '-format_whitelist', 'mov']
    probe = json.loads(pipe.run(['ffprobe','-v','error',*safe,'-show_streams','-show_format','-of','json',str(source)],True))
    seconds = float(probe['format']['duration'])
    streams = probe['streams']
    video = next((s for s in streams if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic')), {})
    if (not math.isfinite(seconds) or not 0 < seconds <= 120 or
            not 0 < video.get('width',0)*video.get('height',0) <= 3840*2160 or
            not any(s['codec_type']=='audio' for s in streams)):
        raise ValueError('Unsupported source')
    base = ['ffmpeg','-v','error','-nostdin','-threads','2','-filter_threads','1',*safe,'-i',str(source),'-t',str(seconds)]
    pipe.run([*base,'-map','0:a:0','-af','aresample=async=1:first_pts=0','-ac','1','-ar','16000',str(root/'speech.wav')])
    check()
    cues = recognize(root)
    check()
    duration = round(seconds*1000)
    srt, vtt = [captions(cues,duration,fmt) for fmt in ('srt','vtt')]
    (root/'vi.srt').write_text(srt, encoding='utf-8')
    # Fixed relative subtitle filename; FFmpeg never parses user paths as filters.
    subprocess.run([*base,'-map',f"0:{video['index']}",'-map','0:a:0','-vf',
                    "fps=30,scale=trunc(iw/2)*2:trunc(ih/2)*2,subtitles=vi.srt:force_style='FontName=DejaVu Sans,FontSize=24,Outline=1.5,MarginV=12'",
                    '-c:v','libx264','-threads','2','-pix_fmt','yuv420p','-preset','veryfast',
                    '-c:a','aac','-movflags','+faststart','-map_metadata','-1','-fs',str(LIMIT),'out.mp4'],
                   cwd=root, timeout=180, check=True, stderr=subprocess.DEVNULL)
    output = root/'out.mp4'
    info = pipe.probe(output)
    rendered = next(s for s in info['streams'] if s['codec_type']=='video')
    if output.stat().st_size >= LIMIT or abs(float(rendered['duration'])-seconds) > .15:
        raise ValueError('Incomplete output')
    check()
    return srt, vtt, output.read_bytes()


class VietsubService:
    def __init__(self, projects, store, config=settings, transcribe=translate):
        self.db, self.store = projects, store
        self.config, self.transcribe = config, transcribe
        self.jobs = projects.data.setdefault('vietsub_jobs', {})
        interrupted = False
        for key, job in self.jobs.items():
            if job['status'] == 'processing':
                staged = job.pop('staged', None)
                if staged:
                    self.store.delete_media(staged, owner_id=key.rsplit(':', 1)[0])
                job['status'] = 'interrupted'
                interrupted = True
        if interrupted:
            projects.save()

    def get(self, owner, rid):
        with self.db.lock:
            job = self.jobs.get(f'{owner}:{rid}')
            if not job:
                raise HTTPException(404, 'Receipt not found')
            return {k: v for k, v in job.items() if k != 'staged'}

    def submit(self, owner, rid, media, admit, reserve):
        key = f'{owner}:{rid}'
        with self.db.lock:
            if key in self.jobs:
                job = self.jobs[key]
                if job['media_id'] != media:
                    raise HTTPException(409, 'Receipt bound to another video')
                return dict(job)
            if not media.lower().endswith('.mp4') or self.store.media_owner(media) != owner:
                raise HTTPException(404, 'Library MP4 not found')
            if any(j['status']=='processing' for j in self.jobs.values()):
                raise HTTPException(429, 'Local worker busy')
            if any(key in self.db.data.get(table, {}) for table in
                   ('requests', 'reference_imports', 'image_imports', 'web_download_requests')):
                raise HTTPException(409, 'UUID already used for another action')
            # Retain small UUID receipts after output deletion, release caption storage.
            retained = 0
            for previous_key, previous in self.jobs.items():
                if not previous_key.startswith(owner + ':') or previous['status'] != 'completed':
                    continue
                if self.store.media_owner(previous['output']) == owner:
                    retained += 1
                else:
                    previous.update(status='removed')
                    for field in ('srt', 'vtt', 'output'):
                        previous.pop(field, None)
            if retained >= 128:
                raise HTTPException(429, 'Remove an old Vietsub output before creating another')
            paths = self.config()
            if not paths:
                raise HTTPException(503, 'Local Vietsub worker unavailable')
            admit()
            authority = reserve()
            job = dict(request_id=rid, media_id=media, status='processing')
            self.jobs[key] = job
            try:
                self.db.save()
                threading.Thread(target=self._run, args=(owner,job,authority,paths),daemon=True).start()
            except BaseException:
                self.jobs.pop(key)
                authority.release()
                self.db.save()
                raise
            return dict(job)

    def _run(self, owner, job, authority, paths):
        mid = None
        def check():
            authority.check()
            if self.store.media_owner(job['media_id']) != owner:
                raise ValueError('Source removed')
        try:
            check()
            with tempfile.TemporaryDirectory(prefix='muse-vietsub-') as folder:
                srt,vtt,data = render(self.store, owner, job['media_id'], Path(folder), check,
                                      lambda root: self.transcribe(root, paths))
            with self.db.lock:
                check()
                name = f'vietsub-{uuid.uuid4().hex}.mp4'
                job['staged'] = name
                self.db.save()
                self.store.write_media(name,data,owner)
                mid = name
                check()
                job.pop('staged')
                job.update(status='completed',output=name,srt=srt,vtt=vtt)
                self.db.save()
        except Exception:
            with self.db.lock:
                if mid:
                    self.store.delete_media(mid, owner_id=owner)
                for field in ('staged','output','srt','vtt'):
                    job.pop(field,None)
                job['status'] = 'failed'
                self.db.save()
        finally:
            authority.release()
