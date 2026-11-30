"""Durable owner-bound editorial state. Never persists credentials or signed URLs."""
import copy
import json
import os
import threading
import time
import uuid
import shutil
import subprocess
import tempfile
import math
import logging
from pathlib import Path
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal


PLANNING_MESSAGES = {
    'no_account': 'No eligible planning account; ask the administrator to check account availability or edit manually.',
    'auth_failed': 'Planning authorization failed; check session and account health with the administrator.',
    'upstream_failed': 'Planning service request failed; check service health before explicitly authorizing a new request.',
    'invalid_json': 'Planner returned invalid JSON; edit manually or explicitly authorize a new request.',
    'invalid_schema': 'Planner draft did not match the required script/scene schema; edit manually or authorize a new request.',
    'project_changed': 'Project edited during planning; draft not applied. Refresh before continuing.',
    'unknown': 'Planning outcome could not be diagnosed; inspect the request receipt or ask the administrator. No automatic resubmission.',
}


class PlanningFailure(Exception):
    """Only fixed categories and stages cross the adapter boundary."""
    def __init__(self, code, stage='adapter'):
        self.code = code
        self.stage = stage
        super().__init__(PLANNING_MESSAGES[code])


def planning_content(result):
    try:
        content = result['choices'][0]['message']['content']
    except (KeyError, IndexError, TypeError):
        raise PlanningFailure('upstream_failed', 'adapter_response') from None
    if not isinstance(content, str) or len(content) > 64000:
        raise PlanningFailure('upstream_failed', 'adapter_response')
    return content


def parse_planning_json(text):
    """Normalize one whole-response JSON fence, never repair or search for JSON."""
    if not isinstance(text, str) or len(text) > 64000:
        raise PlanningFailure('upstream_failed', 'adapter_response')
    text = text.strip().lstrip('\ufeff').strip()
    if text.startswith('```'):
        header, separator, body = text.partition('\n')
        if not separator or header.strip().lower() not in ('```', '```json') or not body.endswith('```'):
            raise json.JSONDecodeError('Invalid JSON wrapper', '', 0)
        text = body[:-3].strip()

    def invalid(*_):
        # Do not retain model content in exception messages.
        raise json.JSONDecodeError('Invalid JSON value', '', 0)

    # Bound decoder nesting even on runtimes with permissive recursion limits.
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '{[':
            depth += 1
            if depth > 64:
                invalid()
        elif char in '}]':
            depth -= 1

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                invalid()
            result[key] = value
        return result

    try:
        return json.loads(text, object_pairs_hook=unique_object, parse_constant=invalid)
    except (RecursionError, ValueError) as exc:
        if isinstance(exc, json.JSONDecodeError):
            raise
        raise json.JSONDecodeError('Invalid JSON value', '', 0) from None


def planning_diagnostic(exc, stage):
    code = 'unknown'
    if isinstance(exc, PlanningFailure):
        code, stage = exc.code, exc.stage
    elif isinstance(exc, json.JSONDecodeError):
        code = 'invalid_json'
    elif isinstance(exc, HTTPException):
        if stage == 'apply' and exc.status_code == 409:
            code = 'project_changed'
        elif stage == 'adapter':
            if exc.status_code in (401, 403):
                code = 'auth_failed'
            elif exc.status_code in (429, 502, 503, 504):
                code = 'upstream_failed'
    elif stage == 'schema' and isinstance(exc, ValueError):
        code = 'invalid_schema'
    return code, stage


def log_planning_failure(pid, request_id, job_id, code, stage, exc):
    # No exception text, traceback, validation input, prompt or provider response.
    cause = exc.__cause__ if isinstance(exc, PlanningFailure) and exc.__cause__ else exc
    status = getattr(cause, 'status_code', None)
    logging.getLogger(__name__).warning(json.dumps(dict(
        event='planning_failed', project_id=pid, request_id=request_id, job_id=job_id,
        error_code=code, error_stage=stage, exception_class=type(cause).__name__,
        schema_location='draft' if code == 'invalid_schema' else None,
        http_status=status if type(status) is int and 100 <= status <= 599 else None)))


class SceneEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str | None = None
    order: int = Field(ge=0, le=11)
    narration: str = Field(max_length=4000)
    prompt: str = Field(min_length=1, max_length=8000)
    duration: int = Field(ge=1, le=15)
    approved: bool = False
    selected_attempt_id: str | None = None


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    title: str = Field(min_length=1, max_length=200)
    idea: str = Field(min_length=1, max_length=12000)
    aspect_ratio: Literal['16:9', '9:16'] = '16:9'


class ProjectPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    idea: str | None = Field(default=None, min_length=1, max_length=12000)
    aspect_ratio: Literal['16:9', '9:16'] | None = None
    script: str | None = Field(default=None, max_length=24000)
    script_approved: bool | None = None
    scenes: list[SceneEdit] | None = Field(default=None, max_length=12)


# Up to 24 source shots plus the extra 15-second pieces of a 120-second source.
GROUPED_SCENE_LIMIT = 32
GROUPED_DURATION_LIMIT = 144


class GroupedSceneEdit(SceneEdit):
    order: int = Field(ge=0, lt=GROUPED_SCENE_LIMIT)


class GroupedProjectPatch(ProjectPatch):
    scenes: list[GroupedSceneEdit] | None = Field(default=None, max_length=GROUPED_SCENE_LIMIT)


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: int = Field(ge=1)


class Submission(Revision):
    request_id: str


class NarrationSubmission(Submission):
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    confirm_cost: Literal[True]


class PlanningSubmission(Revision):
    request_id: str | None = None


def validated(model, data):
    try:
        return model.model_validate(data).model_dump(exclude_none=True)
    except ValueError:
        raise HTTPException(422, 'Invalid video project payload') from None


def render_capability():
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise HTTPException(503, 'Rendering unavailable: ffmpeg and ffprobe are required on server PATH')


def render_mp4(store, owner, clips, aspect, scratch, *, grouped=False):
    """Only owner-opened regular media; isolated local copies; no remote protocols."""
    render_capability()
    if aspect not in ('16:9', '9:16') or not 1 <= len(clips) <= (GROUPED_SCENE_LIMIT if grouped else 12):
        raise ValueError('Invalid render bounds')
    if any(type(c['duration']) is not int or not 1 <= c['duration'] <= 15 for c in clips) or sum(c['duration'] for c in clips) > (GROUPED_DURATION_LIMIT if grouped else 120):
        raise ValueError('Invalid render duration')
    usage = store.storage_usage(owner)
    from protection import StorageQuotaExceeded
    if usage['bytes'] >= usage['limits']['bytes'] or usage['files'] >= usage['limits']['files']:
        raise StorageQuotaExceeded('Storage quota exceeded')
    Path(scratch).mkdir(parents=True, exist_ok=True)
    width, height = (1280, 720) if aspect == '16:9' else (720, 1280)
    deadline = time.monotonic() + 300
    def run(args, probe=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Render time limit exceeded')
        result = subprocess.run(args, stdout=subprocess.PIPE if probe else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=min(remaining, 30 if probe else 90), check=True)
        return result.stdout
    with tempfile.TemporaryDirectory(prefix='project-render-', dir=scratch) as folder:
        root = Path(folder)
        total_bytes = 0
        encoded_bytes = 0
        for i, clip in enumerate(clips):
            mid = clip['media_id']
            if store.media_owner(mid) != owner:
                raise ValueError('Media is not owned by this tenant')
            source = root / f'input{i}.mp4'
            with store.open_media(mid) as src, source.open('xb') as dst:
                size = os.fstat(src.fileno()).st_size
                total_bytes += size
                if size > 256 * 1024**2 or total_bytes > 512 * 1024**2:
                    raise ValueError('Render input size limit exceeded')
                shutil.copyfileobj(src, dst, 1024 * 1024)
            info = json.loads(run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-show_streams', '-show_format', '-of', 'json', str(source)], True))
            streams = info.get('streams', [])
            video = next((s for s in streams if s.get('codec_type') == 'video'), None)
            duration = float(info.get('format', {}).get('duration', 0))
            if not video or not math.isfinite(duration) or not 0 < duration <= 300 or not 0 < video.get('width', 0) <= 4096 or not 0 < video.get('height', 0) <= 4096:
                raise ValueError('Unsupported video dimensions or duration')
            # Probe source frame rate explicitly, then normalize all inputs to 24fps.
            num, den = video.get('avg_frame_rate', '0/1').split('/')
            if not 0 < float(num) / float(den) <= 240:
                raise ValueError('Unsupported source frame rate')
            audio = any(s.get('codec_type') == 'audio' for s in streams)
            cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-threads', '1', '-filter_threads', '1', '-protocol_whitelist', 'file', '-i', str(source)]
            narration_id = clip.get('audio_media_id')
            if narration_id:
                from narration import validate_audio, MAX_AUDIO
                if store.media_owner(narration_id) != owner:
                    raise ValueError('Narration is not owned by this tenant')
                with store.open_media(narration_id) as src:
                    data = src.read(MAX_AUDIO + 1)
                validate_audio(data, clip['duration'])
                speech = root / f'audio{i}.wav'
                speech.write_bytes(data)
                cmd += ['-protocol_whitelist', 'file', '-i', str(speech)]
            elif not audio:
                cmd += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
            cmd += ['-map', '0:v:0', '-map', '1:a:0' if narration_id else ('0:a:0' if audio else '1:a:0'),
                    '-vf', f'scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,tpad=stop_mode=clone:stop_duration=15',
                    '-af', 'aresample=48000,apad', '-t', str(clip['duration']), '-c:v', 'libx264', '-threads', '1', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', '-ac', '2', '-ar', '48000', '-b:a', '128k', '-map_metadata', '-1', '-fs', str(64*1024**2), str(root/f'part{i}.mp4')]
            run(cmd)
            source.unlink()
            encoded_bytes += (root / f'part{i}.mp4').stat().st_size
            if encoded_bytes > 256 * 1024**2:
                raise ValueError('Render output size limit exceeded')
        listing = root / 'cuts.txt'
        listing.write_text(''.join(f"file 'part{i}.mp4'\n" for i in range(len(clips))))
        output = root / 'final.mp4'
        run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-protocol_whitelist', 'file', '-f', 'concat', '-safe', '1', '-i', str(listing), '-c', 'copy', '-movflags', '+faststart', '-fs', str(256*1024**2), str(output)])
        final = json.loads(run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-show_streams', '-show_format', '-of', 'json', str(output)], True))
        streams = final.get('streams', [])
        video = next((s for s in streams if s.get('codec_type') == 'video'), {})
        audio = next((s for s in streams if s.get('codec_type') == 'audio'), {})
        duration = float(final.get('format', {}).get('duration', 0))
        expected = sum(c['duration'] for c in clips)
        if (not math.isfinite(duration) or abs(duration - expected) > .3
                or video.get('codec_name') != 'h264' or video.get('width') != width or video.get('height') != height
                or audio.get('codec_name') != 'aac' or len(streams) != 2
                or abs(float(audio.get('duration', 0)) - expected) > .3
                or abs(float(video.get('duration', 0)) - expected) > .3):
            raise ValueError('Rendered stream verification failed')
        # Metadata is not decode evidence. Reject truncated/corrupt frames before persistence.
        run(['ffmpeg', '-v', 'error', '-xerror', '-nostdin', '-threads', '1', '-protocol_whitelist', 'file',
             '-i', str(output), '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'])
        if any(c.get('audio_media_id') for c in clips):
            pcm = run(['ffmpeg', '-v', 'error', '-xerror', '-nostdin', '-protocol_whitelist', 'file', '-i', str(output),
                       '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'], True)
            import struct
            if max((abs(v[0]) for v in struct.iter_unpack('<h', pcm)), default=0) < 32:
                raise ValueError('Rendered narration is silent')
        if not 0 < output.stat().st_size < 256 * 1024**2:
            raise ValueError('Rendered size failed validation')
        if output.read_bytes()[4:8] != b'ftyp':
            raise ValueError('Rendered container failed validation')
        name = 'project_' + uuid.uuid4().hex + '.mp4'
        store.write_media(name, output.read_bytes(), owner)
        return name


class ProjectService:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.active = set()
        self.threads = []
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {'projects': {}, 'requests': {}}
        dirty = False
        for p in self.data['projects'].values():
            for scene in p['scenes']:
                audio = scene.get('narration_audio')
                if audio and audio['status'] in ('queued', 'processing'):
                    audio.update(status='unknown', error='Narration interrupted; no automatic resubmission.', error_code='unknown')
                    dirty = True
            planning = p.get('planning')
            if planning and planning['status'] in ('queued', 'processing'):
                planning.update(status='unknown', stage='unknown',
                                error_code='unknown', error_stage=planning.get('stage'),
                                error='Planning interrupted; no automatic resubmission.', updated_at=int(time.time()))
                self.changed(p)
                dirty = True
        if dirty:
            self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            os.chmod(tmp, 0o600)
            json.dump(self.data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def owned(self, owner, pid):
        p = self.data['projects'].get(pid)
        if not p or p['owner_id'] != owner:
            raise HTTPException(404, 'Project not found')
        return p

    @staticmethod
    def public(p):
        result = copy.deepcopy({k: v for k, v in p.items() if k != 'owner_id'})
        result.setdefault('audio_mode', 'legacy')
        result.setdefault('first_frame_mode', 'text')
        return result

    def get(self, owner, pid):
        with self.lock:
            return self.public(self.owned(owner, pid))

    def list(self, owner):
        with self.lock:
            return {'projects': [self.public(p) for p in self.data['projects'].values() if p['owner_id'] == owner]}

    def create(self, owner, data):
        fields = validated(ProjectCreate, data)
        with self.lock:
            if sum(p['owner_id'] == owner for p in self.data['projects'].values()) >= 100:
                raise HTTPException(429, 'Project limit reached')
            now = int(time.time())
            p = dict(fields, id=uuid.uuid4().hex, owner_id=owner, revision=1, script='',
                     script_approved=False, scenes=[], render=None, created_at=now, updated_at=now)
            self.data['projects'][p['id']] = p
            self.save()
            return self.public(p)

    @staticmethod
    def revision(p, revision):
        if p['revision'] != revision:
            raise HTTPException(409, 'Stale project revision; refresh before editing')

    def request_status(self, owner, pid, request_id):
        with self.lock:
            p = self.owned(owner, pid)
            try:
                rid = str(uuid.UUID(request_id))
            except (ValueError, AttributeError):
                raise HTTPException(422, 'request_id must be a UUID') from None
            receipt = self.data['requests'].get(owner + ':' + rid)
            if receipt and receipt['project'] != pid:
                receipt = None
            action = receipt['action'].split(':')[0] if receipt else None
            sid = receipt['action'].split(':', 1)[1] if receipt and action in ('generate', 'narration') else None
            state = self.receipt_state(p, receipt) if receipt else {}
            return dict(request_id=request_id, action=action, accepted=bool(receipt),
                        status=state.get('status', 'unknown') if receipt else 'not_found',
                        scene_id=sid, task_id=receipt['id'] if receipt else None,
                        error=state.get('error'), error_code=state.get('error_code'),
                        error_stage=state.get('error_stage'))

    @staticmethod
    def receipt_state(p, receipt):
        action, _, sid = receipt['action'].partition(':')
        if action == 'narration':
            state = next((s.get('narration_audio') for s in p['scenes'] if s['id'] == sid), None)
            if state and state['id'] != receipt['id']:
                state = None
        elif action == 'generate':
            state = next((a for s in p['scenes'] if s['id'] == sid
                          for a in s['attempts'] if a['id'] == receipt['id']), None)
        else:
            state = p.get('planning' if action == 'plan' else 'render')
            if state and state['id'] != receipt['id']:
                state = None
        if state:
            return state
        previous = receipt.get('state', {'status': 'unknown', 'error': None})
        if previous.get('status') in ('queued', 'processing'):
            return {'status': 'unknown', 'error': 'Referenced work is no longer observable; no automatic resubmission.'}
        return previous

    def changed(self, p):
        for receipt in self.data['requests'].values():
            if receipt['project'] == p['id']:
                state = self.receipt_state(p, receipt)
                receipt['state'] = {k: state.get(k) for k in ('status', 'error', 'error_code', 'error_stage')}
        p['revision'] += 1
        p['updated_at'] = int(time.time())
        self.save()

    def receipt(self, owner, pid, action, request):
        fields = validated(Submission, request)
        try:
            uuid.UUID(fields['request_id'])
        except (ValueError, AttributeError):
            raise HTTPException(422, 'request_id must be a UUID') from None
        key = owner + ':' + str(uuid.UUID(fields['request_id']))
        if key in self.data.get('reference_imports', {}) or key in self.data.get('image_imports', {}) or key in self.data.get('web_download_requests', {}) or any(key in self.data.get(t, {}) for t in ('vietsub_jobs','facebook_publications')):
            raise HTTPException(409, 'request_id already used for reference import')
        previous = self.data['requests'].get(key)
        if previous:
            if previous['project'] != pid or previous['action'] != action:
                raise HTTPException(409, 'request_id already used for another action')
            return key, True
        return key, False

    async def generate(self, owner, pid, sid, request, submit, preflight=lambda: None, *, frame_reference=None):
        with self.lock:
            p = self.owned(owner, pid)
            key, replay = self.receipt(owner, pid, 'generate:' + sid, request)
            if replay:
                return self.public(p)
            self.revision(p, request['revision'])
            scene = next((s for s in p['scenes'] if s['id'] == sid), None)
            if not scene:
                raise HTTPException(404, 'Scene not found')
            if not p['script'].strip() or not p['script_approved'] or not scene['approved']:
                raise HTTPException(409, 'Approve the script and scene before generating')
            if len(scene['attempts']) >= 50:
                raise HTTPException(429, 'Scene attempt limit reached')
            frame = scene.get('first_frame')
            reference = None
            if p.get('first_frame_mode') == 'review' or frame:
                if not frame or not frame['approved'] or frame_reference is None:
                    raise HTTPException(409, 'Review the scene first frame before generating')
                reference = frame_reference(frame)
            preflight()
            aid = uuid.uuid4().hex
            attempt = dict(id=aid, task_id=aid, status='queued', media_id=None, url=None, error=None)
            if frame:
                attempt['first_frame_id'] = frame['id']
            scene['attempts'].append(attempt)
            self.data['requests'][key] = {'project': pid, 'action': 'generate:' + sid, 'id': aid}
            self.changed(p)  # WAL: save authorization before any upstream submission.
            snapshot = dict(copy.deepcopy(scene), aspect_ratio=p['aspect_ratio'], reference_image=reference)
        try:
            await submit(aid, snapshot)
        except BaseException:
            with self.lock:
                current = self.owned(owner, pid)
                current_scene = next((s for s in current['scenes'] if s['id'] == sid), None)
                current_attempt = next((a for a in current_scene['attempts'] if a['id'] == aid), None) if current_scene else None
                if current_attempt:
                    current_attempt.update(status='unknown', error='Submission outcome uncertain; refresh or explicitly authorize a new request.')
                    self.changed(current)
        return self.get(owner, pid)

    def reconcile(self, owner, pid, observe, owns):
        with self.lock:
            p = self.owned(owner, pid)
            dirty = False
            for scene in p['scenes']:
                for attempt in scene['attempts']:
                    if attempt['status'] not in ('queued', 'processing', 'unknown'):
                        continue
                    state = observe(attempt['task_id']) or {'status': 'unknown'}
                    status = state.get('status', 'unknown')
                    if status not in ('queued', 'processing', 'completed', 'failed', 'unknown'):
                        status = 'unknown'
                    media = state.get('media_id')
                    if status == 'completed' and (not media or not owns(media)):
                        status, media = 'failed', None
                    error = ('Generation failed; inspect account health or authorize a new take.' if status == 'failed' else
                             'Worker outcome unknown; no automatic resubmission.' if status == 'unknown' else None)
                    updates = dict(status=status, media_id=media if status == 'completed' else None, error=error)
                    if any(attempt[k] != v for k, v in updates.items()):
                        attempt.update(updates)
                        dirty = True
                    if status == 'completed' and scene['selected_attempt_id'] is None:
                        scene['selected_attempt_id'] = attempt['id']
                        if p['render']:
                            p['render']['outdated'] = True
                        dirty = True
            r = p['render']
            if r and r['status'] in ('queued', 'processing') and r['id'] not in self.active:
                r.update(status='unknown', error='Render interrupted; explicitly authorize a new render.')
                dirty = True
            if dirty:
                self.changed(p)
            return self.public(p)

    async def plan(self, owner, pid, request, planner, preflight=lambda: None):
        if request.get('request_id') is None:
            preflight()
            return await self.legacy_plan(owner, pid, request, planner)
        with self.lock:
            p = self.owned(owner, pid)
            key, replay = self.receipt(owner, pid, 'plan', request)
            if replay:
                return self.public(p)
            self.revision(p, request['revision'])
            if p.get('planning', {}).get('status') in ('queued', 'processing'):
                raise HTTPException(409, 'Planning already active')
            if sum(x.get('planning', {}).get('status') in ('queued', 'processing')
                   for x in self.data['projects'].values()) >= 8:
                raise HTTPException(429, 'Planning capacity reached')
            preflight()
            now = int(time.time())
            jid = uuid.uuid4().hex
            p['planning'] = dict(id=jid, request_id=request['request_id'], status='queued',
                                 stage='queued', error=None, error_code=None, error_stage=None,
                                 started_at=now, updated_at=now)
            self.data['requests'][key] = {'project': pid, 'action': 'plan', 'id': jid}
            self.changed(p)
            revision = p['revision']
            snapshot = self.public(p)
            accepted = self.public(p)
        def transition(status, stage, error=None, error_code=None, error_stage=None):
            current = self.owned(owner, pid)
            current['planning'].update(status=status, stage=stage, error=error,
                                       error_code=error_code, error_stage=error_stage, updated_at=int(time.time()))
            self.changed(current)
            return current
        def worker():
            import asyncio
            stage = 'adapter'
            try:
                with self.lock:
                    transition('processing', 'planning')
                text = asyncio.run(planner(snapshot))
                stage = 'parse'
                if not isinstance(text, str) or len(text) > 64000:
                    raise PlanningFailure('upstream_failed', 'adapter_response')
                draft = parse_planning_json(text)
                stage = 'schema'
                fields = self.draft_fields(draft, revision)
                stage = 'apply'
                with self.lock:
                    current = transition('processing', 'validating')
                    # Only our own factual progress increments are permitted.
                    if current['revision'] != revision + 2:
                        raise HTTPException(409, 'Project edited during planning')
                    fields['revision'] = current['revision']
                    self.patch(owner, pid, fields)
                    transition('completed', 'completed')
            except Exception as exc:
                code, failing_stage = planning_diagnostic(exc, stage)
                log_planning_failure(pid, request['request_id'], jid, code, failing_stage, exc)
                with self.lock:
                    transition('failed', 'failed', PLANNING_MESSAGES[code], code, failing_stage)
        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(thread)
            thread.start()
        except BaseException:
            with self.lock:
                transition('unknown', 'unknown', 'Planning admission interrupted; no automatic resubmission.',
                           'unknown', 'admission')
        return accepted

    @staticmethod
    def draft(text, revision):
        if not isinstance(text, str) or len(text) > 64000:
            raise ValueError('Invalid planner response')
        return ProjectService.draft_fields(parse_planning_json(text), revision)

    @staticmethod
    def draft_fields(draft, revision):
        if (not isinstance(draft, dict) or set(draft) != {'script', 'scenes'}
                or not isinstance(draft['script'], str) or not draft['script'].strip()
                or not isinstance(draft['scenes'], list) or not draft['scenes']):
            raise ValueError('Invalid draft')
        fields = ProjectPatch.model_validate(dict(draft, revision=revision)).model_dump(exclude_none=True)
        for scene in fields['scenes']:
            if scene.get('id') or scene.get('selected_attempt_id') or scene.get('approved'):
                raise ValueError('Planner must return an unapproved draft')
        scenes = fields['scenes']
        if len({s['order'] for s in scenes}) != len(scenes) or sum(s['duration'] for s in scenes) > 120:
            raise ValueError('Invalid scene order or total duration')
        return fields

    async def legacy_plan(self, owner, pid, request, planner):
        fields = validated(Revision, request)
        with self.lock:
            p = self.owned(owner, pid)
            self.revision(p, fields['revision'])
            snapshot = self.public(p)
        try:
            text = await planner(snapshot)
            if not isinstance(text, str) or len(text) > 64000:
                raise ValueError('Invalid planner response')
            draft = parse_planning_json(text)
            if set(draft) != {'script', 'scenes'} or not draft['script'].strip() or not draft['scenes']:
                raise ValueError('Invalid draft')
            fields = validated(ProjectPatch, dict(draft, revision=request['revision']))
            # No upstream may approve, select, or name server-owned scenes.
            for scene in fields['scenes']:
                if scene.get('id') or scene.get('selected_attempt_id') or scene.get('approved'):
                    raise ValueError('Planner must return an unapproved draft')
        except Exception:
            raise HTTPException(502, 'Planning unavailable or invalid draft. Your project is unchanged; edit script and scenes manually.') from None
        return self.patch(owner, pid, fields)

    def narrate(self, owner, pid, sid, request, synthesize, preflight=lambda: None, *, provider='openai'):
        from narration import binding
        fields = validated(NarrationSubmission, request)
        with self.lock:
            p = self.owned(owner, pid)
            key, replay = self.receipt(owner, pid, 'narration:' + sid,
                                       {k: fields[k] for k in ('revision', 'request_id')})
            if replay:
                if self.data['requests'][key].get('voice') != fields.get('voice'):
                    raise HTTPException(409, 'request_id already used for a different voice')
                return self.public(p)
            self.revision(p, fields['revision'])
            scene = next((s for s in p['scenes'] if s['id'] == sid), None)
            if not scene:
                raise HTTPException(404, 'Scene not found')
            if not scene['narration'].strip():
                raise HTTPException(409, 'Scene narration text is required')
            active = [(x['owner_id'], s) for x in self.data['projects'].values() for s in x['scenes']
                      if s.get('narration_audio', {}).get('status') in ('queued', 'processing')]
            if len(active) >= 2 or any(o == owner for o, _ in active):
                raise HTTPException(429, 'Narration capacity reached')
            action = 'narration:' + sid
            if sum(r['project'] == pid and r['action'] == action for r in self.data['requests'].values()) >= 50:
                raise HTTPException(429, 'Scene narration attempt limit reached')
            preflight()
            jid = uuid.uuid4().hex
            scene['narration_audio'] = dict(id=jid, request_id=fields['request_id'], status='queued',
                source_revision=binding(scene), provider=provider, model=None, voice=fields.get('voice'),
                media_id=None, duration=None, error=None, error_code=None)
            p['audio_mode'] = 'spoken'
            if p['render']:
                p['render']['outdated'] = True
            self.data['requests'][key] = dict(project=pid, action=action, id=jid, voice=fields.get('voice'))
            self.changed(p)  # Durable authorization before any provider side effect.
            snapshot, accepted = copy.deepcopy(scene), self.public(p)
        def locate():
            current = self.owned(owner, pid)
            target = next((s for s in current['scenes'] if s['id'] == sid), None)
            audio = target.get('narration_audio') if target else None
            return current, target, audio if audio and audio['id'] == jid else None
        def worker():
            try:
                with self.lock:
                    current, target, audio = locate()
                    if not audio or binding(target) != snapshot['narration_audio']['source_revision']:
                        return
                    audio['status'] = 'processing'
                    self.changed(current)
                result = synthesize(snapshot)
                with self.lock:
                    current, target, audio = locate()
                    if audio:
                        if binding(target) != snapshot['narration_audio']['source_revision']:
                            audio.update(status='stale', error='Narration text changed; generate a new narration.', error_code='stale')
                        else:
                            audio.update(result, status='completed', error=None, error_code=None)
                        self.changed(current)
            except Exception:
                with self.lock:
                    current, target, audio = locate()
                    if audio:
                        audio.update(status='failed', media_id=None, duration=None,
                            error='Narration failed; check provider configuration, audio duration and storage quota.', error_code='narration_failed')
                        self.changed(current)
        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(thread)
            thread.start()
        except BaseException:
            with self.lock:
                current, target, audio = locate()
                if audio:
                    audio.update(status='unknown', error='Narration admission interrupted; no automatic resubmission.', error_code='unknown')
                    self.changed(current)
        return accepted

    def render_media(self, owner, pid):
        with self.lock:
            p = self.owned(owner, pid)
            r = p['render']
            return self.data.get('render_media', {}).get(r['id']) if r and r['status'] == 'completed' and not (p.get('audio_mode') == 'spoken' and r.get('outdated')) else None

    def render(self, owner, pid, request, renderer, owns, preflight=lambda: None):
        with self.lock:
            p = self.owned(owner, pid)
            key, replay = self.receipt(owner, pid, 'render', request)
            if replay:
                return self.public(p)
            self.revision(p, request['revision'])
            if not p['script'].strip() or not p['script_approved'] or not p['scenes']:
                raise HTTPException(409, 'Approve script and all selected scenes before rendering')
            clips = []
            for scene in sorted(p['scenes'], key=lambda s: s['order']):
                take = next((a for a in scene['attempts'] if a['id'] == scene['selected_attempt_id']), None)
                if not scene['approved'] or not take or take['status'] != 'completed' or not take['media_id'] or not owns(take['media_id']):
                    raise HTTPException(409, 'Every scene needs an approved completed owned selected take')
                clip = {'media_id': take['media_id'], 'duration': scene['duration']}
                if p.get('audio_mode') == 'spoken':
                    from narration import current_audio
                    audio = current_audio(scene)
                    if not owns(audio['media_id']):
                        raise HTTPException(409, 'Narration audio is unavailable')
                    clip['audio_media_id'] = audio['media_id']
                clips.append(clip)
            if len(self.active) >= 2 or any(self.data['projects'][x]['owner_id'] == owner and self.data['projects'][x]['render'] and self.data['projects'][x]['render']['id'] in self.active for x in self.data['projects']):
                raise HTTPException(429, 'Render capacity reached; wait for the active render')
            preflight()
            rid = uuid.uuid4().hex
            # Bind a one-shot Facebook instruction to this exact render before saving it.
            for publication in self.data.get('facebook_publications', {}).values():
                if (publication['owner'] == owner and publication['pid'] == pid
                        and publication['status'] == 'waiting' and publication['render_id'] is None):
                    publication['render_id'] = rid
            p['render'] = dict(id=rid, status='queued', url=None, error=None, outdated=False)
            self.data['requests'][key] = {'project': pid, 'action': 'render', 'id': rid}
            self.active.add(rid)
            self.changed(p)
            aspect = p['aspect_ratio']
        def worker():
            try:
                with self.lock:
                    current = self.owned(owner, pid)
                    current['render']['status'] = 'processing'
                    self.changed(current)
                mid = renderer(clips, aspect)
                if not owns(mid):
                    raise ValueError('Output ownership invalid')
                with self.lock:
                    self.data.setdefault('render_media', {})[rid] = mid
                    current = self.owned(owner, pid)
                    current['render'].update(status='completed', error=None)
                    self.changed(current)
            except Exception:
                with self.lock:
                    current = self.owned(owner, pid)
                    current['render'].update(status='failed', error='Render failed: check owned source media, storage quota and server rendering capability.')
                    self.changed(current)
            finally:
                with self.lock:
                    self.active.discard(rid)
        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(thread)
            thread.start()
        except BaseException:
            with self.lock:
                self.active.discard(rid)
                p['render'].update(status='unknown', error='Render admission interrupted; no automatic resubmission.')
                self.changed(p)
        return self.get(owner, pid)

    def patch(self, owner, pid, data):
        with self.lock:
            original = self.owned(owner, pid)
            grouped = original.get('grouped_reference') is True
            fields = validated(GroupedProjectPatch if grouped else ProjectPatch, data)
            self.revision(original, fields.pop('revision'))
            p = copy.deepcopy(original)
            global_change = any(k in fields and fields[k] != p[k] for k in ('idea', 'aspect_ratio', 'script'))
            editorial = global_change
            scene_data = fields.pop('scenes', None)
            p.update(fields)
            if scene_data is not None:
                existing = {s['id']: s for s in original['scenes']}
                scenes = []
                seen = set()
                for s in scene_data:
                    sid = s.get('id')
                    if sid and sid not in existing:
                        raise HTTPException(422, 'Scene does not belong to this project')
                    sid = sid or uuid.uuid4().hex
                    if sid in seen:
                        raise HTTPException(422, 'Duplicate scene')
                    seen.add(sid)
                    old = existing.get(sid)
                    new = dict(s, id=sid, attempts=copy.deepcopy(old['attempts']) if old else [])
                    if old and old.get('first_frame'):
                        new['first_frame'] = copy.deepcopy(old['first_frame'])
                    if old and old.get('narration_audio'):
                        new['narration_audio'] = copy.deepcopy(old['narration_audio'])
                        from narration import binding
                        if binding(new) != new['narration_audio']['source_revision']:
                            new['narration_audio']['status'] = 'stale'
                    new.setdefault('selected_attempt_id', None)
                    selected = new.get('selected_attempt_id')
                    if selected and not any(a['id'] == selected and a['status'] == 'completed' for a in new['attempts']):
                        raise HTTPException(422, 'Select a completed take from this scene')
                    content_change = not old or any(new[k] != old[k] for k in ('prompt', 'narration', 'duration'))
                    if content_change or global_change:
                        new['approved'] = False
                    editorial |= content_change or not old or any(new.get(k) != old.get(k) for k in ('order', 'approved', 'selected_attempt_id'))
                    scenes.append(new)
                limit = GROUPED_DURATION_LIMIT if grouped else 120
                if len({s['order'] for s in scenes}) != len(scenes) or sum(s['duration'] for s in scenes) > limit:
                    raise HTTPException(422, f'Scene order must be unique; total duration must not exceed {limit} seconds')
                editorial |= set(existing) != seen
                p['scenes'] = sorted(scenes, key=lambda s: s['order'])
            if global_change:
                p['script_approved'] = False
                for s in p['scenes']:
                    s['approved'] = False
            editorial |= p['script_approved'] != original['script_approved']
            if editorial and p['render']:
                p['render']['outdated'] = True
            self.data['projects'][pid] = p
            self.changed(p)
            return self.public(p)
