"""Kurzgesagt-inspired pure-code Explainer Video Studio service for muse2api.

Compiles structured multi-act science explainer scripts into deterministic
HTML5/Canvas2D scenes using the local explainer-video runtime, synthesizes
word-aligned neural TTS voiceovers, runs automated dual-aspect readcheck QA,
mixes -14 LUFS broadcast audio, renders 1080p H.264 MP4s, and persists outputs
into tenant-isolated Muse media storage.
"""
from __future__ import annotations

import copy
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from reelmimic_engine import (
    ANIMATION_STYLES,
    ANIMATION_STYLE_MAP,
    PACINGS,
    TRANSITIONS,
    analyze_reference_video,
    builtin_renderer_ready,
    compile_reelmimic_html,
    render_reelmimic_builtin,
    sanitize_palette,
)

VISUAL_TEMPLATES = (
    'cosmic_earth_hook',
    'clock_rhythm',
    'daylight_bird_hill',
    'isometric_climate',
    'ocean_bulge_cutaway',
    'cosmic_finale',
)

SFX_CUES = (
    'whoosh', 'pop', 'chime', 'riser', 'radar_ping', 'sub_drop',
    'click', 'keystroke', 'stamp', 'shutter', 'data_tick', 'marker',
)

BGM_STYLES = ('editorial_pulse', 'bento_warm', 'neon_cyber', 'none')

VOICES: dict[str, dict[str, str]] = {
    'vi-male': {'voice': 'vi-VN-NamMinhNeural', 'lang': 'vi', 'label': 'Tiếng Việt · Nam Minh (Nam)'},
    'vi-female': {'voice': 'vi-VN-HoaiMyNeural', 'lang': 'vi', 'label': 'Tiếng Việt · Hoài My (Nữ)'},
    'en-male': {'voice': 'en-US-ChristopherNeural', 'lang': 'en', 'label': 'English · Christopher (Male)'},
    'en-female': {'voice': 'en-US-AriaNeural', 'lang': 'en', 'label': 'English · Aria (Female)'},
}

PRESETS: list[dict[str, Any]] = [
    {
        'id': 'spin_earth_vi',
        'title': 'Trái Đất quay nhanh gấp đôi thì sao?',
        'subtitle': 'Lấy cảm hứng từ @kurzgesagt · What Happens If We Spin the Earth Twice as Fast?',
        'language': 'vi',
        'voice_id': 'vi-male',
        'aspect_ratio': '16:9',
        'bgm': 'editorial_pulse',
        'acts': [
            {
                'visual': 'cosmic_earth_hook',
                'title': 'TRÁI ĐẤT QUAY GẤP ĐÔI',
                'metric': '2X · 3.340 KM/H',
                'speech_bubble': '',
                'narration': 'Điều gì xảy ra nếu Trái Đất đột ngột quay nhanh gấp đôi hiện tại?',
                'sfx': 'whoosh',
            },
            {
                'visual': 'clock_rhythm',
                'title': 'MỘT NGÀY CHỈ CÒN 12 GIỜ',
                'metric': '12 GIỜ / NGÀY',
                'speech_bubble': 'Chưa kịp ngủ!',
                'narration': 'Một ngày sẽ rút ngắn còn mười hai giờ, nhưng đồng hồ sinh học của cơ thể bạn vẫn mắc kẹt ở nhịp hai mươi bốn giờ cũ.',
                'sfx': 'pop',
            },
            {
                'visual': 'daylight_bird_hill',
                'title': 'MÂY TAN VÀ BẦU TRỜI NÓNG LÊN',
                'metric': '+2°C TOÀN CẦU',
                'speech_bubble': 'Mây đâu mất rồi?',
                'narration': 'Không khí bốc lên yếu đi khiến mây ít hình thành hơn, để nhiều ánh nắng chiếu thẳng xuống mặt đất hơn mỗi ngày.',
                'sfx': 'chime',
            },
            {
                'visual': 'ocean_bulge_cutaway',
                'title': 'ĐẠI DƯƠNG DỒN VỀ XÍCH ĐẠO',
                'metric': '+100M MỰC NƯỚC',
                'speech_bubble': '',
                'narration': 'Lực ly tâm mạnh hơn kéo phồng hành tinh và hút hàng tỉ tấn nước biển về xích đạo, nhấn chìm nhiều vùng đất thấp.',
                'sfx': 'riser',
            },
            {
                'visual': 'cosmic_finale',
                'title': 'GẤP ĐÔI HOÀNG HÔN MỖI NGÀY',
                'metric': '2X HOÀNG HÔN',
                'speech_bubble': 'Ít nhất cũng đẹp!',
                'narration': 'Dù khí hậu hỗn loạn và đại dương dâng cao, ít nhất chúng ta cũng được ngắm hoàng hôn nhiều gấp đôi mỗi ngày.',
                'sfx': 'chime',
            },
        ],
    },
    {
        'id': 'spin_earth_en',
        'title': 'What If Earth Spun Twice as Fast?',
        'subtitle': 'Inspired by @kurzgesagt · Flat-vector science cosmos explainer',
        'language': 'en',
        'voice_id': 'en-male',
        'aspect_ratio': '16:9',
        'bgm': 'editorial_pulse',
        'acts': [
            {
                'visual': 'cosmic_earth_hook',
                'title': 'EARTH TWICE AS FAST',
                'metric': '2X · 3,340 KM/H',
                'speech_bubble': '',
                'narration': 'What happens if we spin the Earth twice as fast as it turns today?',
                'sfx': 'whoosh',
            },
            {
                'visual': 'clock_rhythm',
                'title': 'TWELVE-HOUR DAYS',
                'metric': '12H CYCLE',
                'speech_bubble': 'Still sleepy!',
                'narration': 'With twelve-hour days, your schedule runs twice as fast, while your body stays trapped in its ancient twenty-four-hour rhythm.',
                'sfx': 'pop',
            },
            {
                'visual': 'daylight_bird_hill',
                'title': 'FEWER CLOUDS, MORE HEAT',
                'metric': '+6 W/M²',
                'speech_bubble': 'Oh.',
                'narration': 'Weaker rising air means fewer clouds to reflect sunlight, quietly pushing global temperatures up by two degrees.',
                'sfx': 'chime',
            },
            {
                'visual': 'ocean_bulge_cutaway',
                'title': 'OCEANS PULLED TO THE EQUATOR',
                'metric': 'EQUATORIAL BULGE',
                'speech_bubble': '',
                'narration': 'Stronger centrifugal force stretches the planet and drags vast oceans toward the equator, flooding more than a dozen nations.',
                'sfx': 'riser',
            },
            {
                'visual': 'cosmic_finale',
                'title': 'TWICE AS MANY SUNSETS',
                'metric': '2X SUNSETS',
                'speech_bubble': 'Worth it?',
                'narration': 'Even in a wilder, wetter world, at least we would get to enjoy twice as many sunsets.',
                'sfx': 'chime',
            },
        ],
    },
    {
        'id': 'two_hearts_vi',
        'title': 'Nếu con người có hai trái tim?',
        'subtitle': 'Lấy cảm hứng từ @kurzgesagt · Could You Have Two Hearts?',
        'language': 'vi',
        'voice_id': 'vi-male',
        'aspect_ratio': '16:9',
        'bgm': 'editorial_pulse',
        'acts': [
            {
                'visual': 'cosmic_earth_hook',
                'title': 'HAI TRÁI TIM TRONG MỘT CƠ THỂ',
                'metric': '2X CÔNG SUẤT',
                'speech_bubble': '',
                'narration': 'Điều gì sẽ xảy ra nếu cơ thể bạn tiến hóa để sở hữu cùng lúc hai trái tim khỏe mạnh?',
                'sfx': 'whoosh',
            },
            {
                'visual': 'isometric_climate',
                'title': 'BƠM MÁU GẤP ĐÔI NĂNG LƯỢNG',
                'metric': '10 LÍT / PHÚT',
                'speech_bubble': '',
                'narration': 'Hai trái tim hoạt động song song có thể đẩy lượng oxy gấp đôi đến cơ bắp, giúp bạn chạy bền bỉ như vận động viên siêu hạng.',
                'sfx': 'radar_ping',
            },
            {
                'visual': 'clock_rhythm',
                'title': 'NHỊP ĐẬP PHẢI ĐỒNG BỘ TUYỆT ĐỐI',
                'metric': 'SYNC 100%',
                'speech_bubble': 'Đập đều nhé!',
                'narration': 'Nhưng nếu hai trái tim đập lệch pha dù chỉ một tích tắc, áp suất máu va chạm sẽ gây rối loạn tuần hoàn nghiêm trọng.',
                'sfx': 'pop',
            },
            {
                'visual': 'daylight_bird_hill',
                'title': 'CÁI GIÁ CỦA NĂNG LƯỢNG',
                'metric': '+600 KCAL/NGÀY',
                'speech_bubble': 'Đói bụng quá!',
                'narration': 'Bạn sẽ phải ăn nhiều hơn mỗi ngày chỉ để nuôi thêm một cỗ máy bơm không bao giờ ngừng nghỉ suốt cả cuộc đời.',
                'sfx': 'chime',
            },
            {
                'visual': 'cosmic_finale',
                'title': 'MỘT TRÁI TIM VẪN LÀ TUYỆT TÁC',
                'metric': '3 TỈ NHỊP ĐẬP',
                'speech_bubble': 'Quá đỉnh!',
                'narration': 'Hóa ra tiến hóa đã chọn phương án tối ưu nhất: một trái tim nhỏ bé nhưng đủ sức đập hơn ba tỉ lần trong đời.',
                'sfx': 'chime',
            },
        ],
    },
]


class ExplainerActInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    visual: str = Field(default='cosmic_earth_hook')
    title: str = Field(min_length=1, max_length=80)
    metric: str = Field(default='', max_length=40)
    speech_bubble: str = Field(default='', max_length=48)
    narration: str = Field(min_length=3, max_length=420)
    sfx: str = Field(default='whoosh')

    @field_validator('visual')
    @classmethod
    def check_visual(cls, value: str) -> str:
        if value not in VISUAL_TEMPLATES:
            raise ValueError(f'visual must be one of {", ".join(VISUAL_TEMPLATES)}')
        return value

    @field_validator('sfx')
    @classmethod
    def check_sfx(cls, value: str) -> str:
        if value not in SFX_CUES:
            raise ValueError(f'sfx must be one of {", ".join(SFX_CUES)}')
        return value


class ExplainerCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(min_length=36, max_length=36)
    title: str = Field(min_length=1, max_length=120)
    style: str = Field(default='kurzgesagt-cosmos')
    aspect_ratio: str = Field(default='16:9')
    voice_id: str = Field(default='vi-male')
    bgm: str = Field(default='editorial_pulse')
    burn_captions: bool = Field(default=True)
    fps: int = Field(default=24, ge=12, le=30)
    palette: list[str] = Field(default_factory=list, max_length=6)
    transition: str = Field(default='fade')
    pacing: str = Field(default='medium')
    acts: list[ExplainerActInput] = Field(min_length=2, max_length=8)

    @field_validator('request_id')
    @classmethod
    def check_request_id(cls, value: str) -> str:
        try:
            canonical = str(uuid.UUID(value))
        except (ValueError, AttributeError):
            raise ValueError('request_id must be a canonical UUID') from None
        if canonical != value:
            raise ValueError('request_id must be a canonical lowercase UUID')
        return canonical

    @field_validator('style')
    @classmethod
    def check_style(cls, value: str) -> str:
        if value not in ANIMATION_STYLE_MAP:
            raise ValueError(f'style must be one of {", ".join(ANIMATION_STYLE_MAP)}')
        return value

    @field_validator('transition')
    @classmethod
    def check_transition(cls, value: str) -> str:
        if value not in TRANSITIONS:
            raise ValueError(f'transition must be one of {", ".join(TRANSITIONS)}')
        return value

    @field_validator('pacing')
    @classmethod
    def check_pacing(cls, value: str) -> str:
        if value not in PACINGS:
            raise ValueError(f'pacing must be one of {", ".join(PACINGS)}')
        return value

    @field_validator('aspect_ratio')
    @classmethod
    def check_aspect(cls, value: str) -> str:
        if value not in ('16:9', '9:16'):
            raise ValueError('aspect_ratio must be 16:9 or 9:16')
        return value

    @field_validator('voice_id')
    @classmethod
    def check_voice(cls, value: str) -> str:
        if value not in VOICES:
            raise ValueError(f'voice_id must be one of {", ".join(VOICES)}')
        return value

    @field_validator('bgm')
    @classmethod
    def check_bgm(cls, value: str) -> str:
        if value not in BGM_STYLES:
            raise ValueError(f'bgm must be one of {", ".join(BGM_STYLES)}')
        return value


class ExplainerPlanRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    topic: str = Field(min_length=3, max_length=400)
    language: str = Field(default='vi')
    aspect_ratio: str = Field(default='16:9')
    act_count: int = Field(default=5, ge=3, le=6)
    style: str = Field(default='kurzgesagt-cosmos')
    pacing: str = Field(default='medium')
    transition: str = Field(default='fade')
    palette: list[str] = Field(default_factory=list, max_length=6)
    reference_title: str = Field(default='', max_length=160)

    @field_validator('language')
    @classmethod
    def check_lang(cls, value: str) -> str:
        if value not in ('vi', 'en'):
            raise ValueError('language must be vi or en')
        return value

    @field_validator('aspect_ratio')
    @classmethod
    def check_aspect(cls, value: str) -> str:
        if value not in ('16:9', '9:16'):
            raise ValueError('aspect_ratio must be 16:9 or 9:16')
        return value

    @field_validator('style')
    @classmethod
    def check_style(cls, value: str) -> str:
        if value not in ANIMATION_STYLE_MAP:
            raise ValueError(f'style must be one of {", ".join(ANIMATION_STYLE_MAP)}')
        return value

    @field_validator('pacing')
    @classmethod
    def check_pacing(cls, value: str) -> str:
        if value not in PACINGS:
            raise ValueError(f'pacing must be one of {", ".join(PACINGS)}')
        return value

    @field_validator('transition')
    @classmethod
    def check_transition(cls, value: str) -> str:
        if value not in TRANSITIONS:
            raise ValueError(f'transition must be one of {", ".join(TRANSITIONS)}')
        return value


class ExplainerReferenceRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    url: str = Field(min_length=8, max_length=1000)


def find_explainer_root() -> Path | None:
    candidates = []
    env_root = os.getenv('MUSE_EXPLAINER_ROOT', '').strip()
    if env_root:
        candidates.append(Path(env_root))
    here = Path(__file__).resolve().parent
    candidates.append(here.parent / 'explainer-video')
    candidates.append(Path.home() / '.cache' / 'doorlessai' / 'explainer-video')
    for root in candidates:
        if (
            (root / 'core' / 'runtime' / 'stage.js').is_file()
            and (root / 'core' / 'render' / 'render-video.mjs').is_file()
            and (root / 'core' / 'render' / 'readcheck.mjs').is_file()
            and (root / 'core' / 'audio' / 'tts_align.py').is_file()
            and (root / 'core' / 'audio' / 'mix_master.py').is_file()
            and (root / 'node_modules' / 'three').is_dir()
        ):
            return root
    return None


def _python_audio_bin() -> str:
    env_py = os.getenv('MUSE_EXPLAINER_PYTHON', '').strip()
    if env_py and Path(env_py).is_file():
        return env_py
    for candidate in ('/usr/bin/python3', shutil.which('python3') or ''):
        if not candidate or not Path(candidate).is_file():
            continue
        res = subprocess.run(
            [candidate, '-c', 'import numpy, scipy, PIL'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if res.returncode == 0:
            return candidate
    return shutil.which('python3') or 'python3'


def capability() -> dict[str, Any]:
    root = find_explainer_root()
    has_node = bool(shutil.which('node'))
    has_ffmpeg = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))
    builtin_ok = builtin_renderer_ready()
    available = bool(builtin_ok or (root and has_node and has_ffmpeg))
    return {
        'available': available,
        'style': 'kurzgesagt-cosmos',
        'styles': copy.deepcopy(ANIMATION_STYLES),
        'transitions': list(TRANSITIONS),
        'pacings': list(PACINGS),
        'reference_cloning': True,
        'reference_channel': 'https://www.youtube.com/@kurzgesagt',
        'aspect_ratios': ['16:9', '9:16'],
        'visual_templates': list(VISUAL_TEMPLATES),
        'bgm_styles': list(BGM_STYLES),
        'voices': [dict(id=k, **v) for k, v in VOICES.items()],
        'presets': copy.deepcopy(PRESETS),
        'engine_ready': bool(root or builtin_ok),
        'builtin_ready': builtin_ok,
        'node_ready': has_node,
        'ffmpeg_ready': has_ffmpeg,
    }


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace('</', '<\\/')


def _format_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    hrs = ms_total // 3600000
    rem = ms_total % 3600000
    mins = rem // 60000
    rem %= 60000
    secs = rem // 1000
    ms = rem % 1000
    return f'{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}'


def build_srt(captions: list[dict[str, Any]]) -> str:
    lines = []
    for idx, cue in enumerate(captions, 1):
        lines.append(str(idx))
        lines.append(f"{_format_srt_time(cue['start'])} --> {_format_srt_time(cue['end'])}")
        lines.append(str(cue['text']))
        lines.append('')
    return '\n'.join(lines)


def _concat_wavs_with_gaps(act_wavs: list[tuple[Path, float]], out_wav: Path, gap_sec: float = 0.35, lead_sec: float = 0.0, tail_sec: float = 0.55) -> tuple[float, list[tuple[float, float]]]:
    """Concatenate 48kHz stereo 16-bit WAV clips with clean pauses and return act timing windows."""
    sr = 48000
    ch = 2
    sw = 2
    silence = lambda sec: b'\x00' * (int(round(sec * sr)) * ch * sw)
    chunks: list[bytes] = [silence(lead_sec)]
    cursor = lead_sec
    windows: list[tuple[float, float]] = []
    for idx, (wav_path, _) in enumerate(act_wavs):
        with wave.open(str(wav_path), 'rb') as wf:
            frames = wf.readframes(wf.getnframes())
            dur = wf.getnframes() / float(wf.getframerate() or sr)
        start = cursor
        chunks.append(frames)
        cursor += dur
        pause = tail_sec if idx == len(act_wavs) - 1 else gap_sec
        chunks.append(silence(pause))
        end = cursor + (pause if idx == len(act_wavs) - 1 else pause * 0.5)
        windows.append((round(start, 3), round(end, 3)))
        cursor += pause
    # Ensure exact contiguous act coverage from 0 to total duration (accounting for mix_master 0.25s voice offset)
    total_with_lead = round(cursor + 0.25, 3)
    if windows:
        contiguous: list[tuple[float, float]] = []
        for i, (s, e) in enumerate(windows):
            a_start = 0.0 if i == 0 else contiguous[-1][1]
            a_end = total_with_lead if i == len(windows) - 1 else round(e + 0.25, 3)
            contiguous.append((a_start, a_end))
        windows = contiguous
    with wave.open(str(out_wav), 'wb') as out:
        out.setnchannels(ch)
        out.setsampwidth(sw)
        out.setframerate(sr)
        for chunk in chunks:
            out.writeframes(chunk)
    return total_with_lead, windows


def synthesize_acts_audio(
    root: Path,
    acts: list[dict[str, Any]],
    voice_id: str,
    work_dir: Path,
    force_offline: bool = False,
) -> dict[str, Any]:
    """Synthesize each act's voiceover so scene cuts align cleanly between sentences."""
    py_bin = _python_audio_bin()
    voice_cfg = VOICES[voice_id]
    tts_script = root / 'core' / 'audio' / 'tts_align.py'
    act_wavs: list[tuple[Path, float]] = []
    raw_cues_per_act: list[list[dict[str, Any]]] = []
    engine_used = 'edge-tts'

    for idx, act in enumerate(acts):
        wav_path = work_dir / f'act_{idx:02d}.wav'
        json_path = work_dir / f'act_{idx:02d}.json'
        cmd = [
            py_bin,
            str(tts_script),
            '--text', act['narration'],
            '--voice', voice_cfg['voice'],
            '--lang', 'en' if voice_cfg['lang'] == 'en' else 'en',
            '--out-wav', str(wav_path),
            '--out-json', str(json_path),
        ]
        if force_offline:
            cmd.append('--offline')
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        meta = json.loads(json_path.read_text(encoding='utf-8'))
        if meta.get('engine') != 'edge-tts':
            engine_used = str(meta.get('engine') or 'offline-fallback')
        act_wavs.append((wav_path, float(meta.get('duration', 3.5))))
        # Re-chunk words into crisp 3-5 word Kurzgesagt captions
        words = meta.get('words') or []
        cues: list[dict[str, Any]] = []
        if words:
            buf: list[dict[str, Any]] = []
            for w in words:
                buf.append(w)
                punct = str(w.get('text', '')).endswith(('.', '!', '?', ',', ';', ':'))
                if len(buf) >= 5 or (punct and len(buf) >= 2):
                    cues.append({
                        'start': float(buf[0]['start']),
                        'end': float(buf[-1]['end']),
                        'text': ' '.join(str(x['text']) for x in buf),
                    })
                    buf = []
            if buf:
                cues.append({
                    'start': float(buf[0]['start']),
                    'end': float(buf[-1]['end']),
                    'text': ' '.join(str(x['text']) for x in buf),
                })
        else:
            cues = [dict(c) for c in (meta.get('cues') or [])]
        raw_cues_per_act.append(cues)

    voice_wav = work_dir / 'voice.wav'
    total_duration, windows = _concat_wavs_with_gaps(act_wavs, voice_wav)

    # Shift caption cues by each act's speech onset
    captions: list[dict[str, Any]] = []
    speech_cursor = 0.25
    for idx, ((wav_path, _), cues) in enumerate(zip(act_wavs, raw_cues_per_act)):
        with wave.open(str(wav_path), 'rb') as wf:
            clip_dur = wf.getnframes() / float(wf.getframerate() or 48000)
        for cue in cues:
            c_start = round(speech_cursor + float(cue['start']), 3)
            c_end = round(min(total_duration - 0.05, speech_cursor + float(cue['end'])), 3)
            if c_end > c_start:
                captions.append({'start': c_start, 'end': c_end, 'text': str(cue['text']).strip()})
        speech_cursor += clip_dur + (0.55 if idx == len(act_wavs) - 1 else 0.35)

    timeline_acts = []
    events: list[dict[str, Any]] = []
    for idx, (act, (start, end)) in enumerate(zip(acts, windows)):
        entry = dict(act, start=start, end=end, index=idx)
        timeline_acts.append(entry)
        events.append({'t': round(start + 0.12, 3), 'sfx': act.get('sfx', 'whoosh'), 'gain': 0.55})
        if end - start >= 3.2:
            mid_sfx = 'pop' if act.get('speech_bubble') else 'data_tick'
            events.append({'t': round(start + (end - start) * 0.45, 3), 'sfx': mid_sfx, 'gain': 0.35})

    return {
        'engine': engine_used,
        'voice': voice_cfg['voice'],
        'duration': total_duration,
        'voice_wav': voice_wav,
        'acts': timeline_acts,
        'captions': captions,
        'events': events,
        'srt': build_srt(captions),
    }


def compile_kurzgesagt_html(spec: dict[str, Any]) -> str:
    """Compile a deterministic Kurzgesagt-style HTML5/Canvas2D scene compatible with ExplainerStage."""
    safe_title = html.escape(str(spec.get('title', 'Kurzgesagt Explainer')))
    payload_js = _safe_json_for_script(spec)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title} · Kurzgesagt Cosmos Studio</title>
</head>
<body>
<script type="module">
  import {{ ExplainerStage }} from "/core/runtime/stage.js";
  import {{ TAU, lerp, clamp, smoothstep, Easing, createRng, withAlpha, spring }} from "/core/runtime/motion.js";

  const SPEC = {payload_js};
  const ACTS = SPEC.acts;
  const CAPTIONS = SPEC.captions || [];
  const BURN_CAPTIONS = SPEC.burn_captions !== false;

  const st = new ExplainerStage({{
    id: "kurzgesagt-cosmos-studio",
    title: SPEC.title,
    fps: SPEC.fps || 30,
    duration: SPEC.duration,
    bg: "#070B2A",
    chapters: ACTS.map((a) => ({{ start: a.start, end: a.end, title: a.title, text: a.narration }})),
    captions: CAPTIONS,
    events: SPEC.events || [],
  }});
  st.meta.bgm = SPEC.bgm || "editorial_pulse";
  st.meta.narration = ACTS.map((a) => a.narration).join(" ");

  const g = st.ctx;
  const {{ sin, cos, PI, abs, min, max }} = Math;
  const rng = createRng("kurzgesagt-muse-" + SPEC.title);
  const STARS = Array.from({{ length: 140 }}, () => ({{
    x: rng(), y: rng(), r: 1.2 + rng() * 3.1, ph: rng() * TAU, hue: rng(),
  }}));
  const CLOUDS = Array.from({{ length: 7 }}, (_, i) => ({{
    x: (i / 7) + rng() * 0.12, y: 0.16 + rng() * 0.24, s: 0.75 + rng() * 0.65, spd: 0.012 + rng() * 0.014,
  }}));

  function fillRectGrad(x, y, w, h, c0, c1, c2) {{
    const grad = g.createLinearGradient(x, y, x, y + h);
    grad.addColorStop(0, c0);
    if (c2) {{
      grad.addColorStop(0.55, c1);
      grad.addColorStop(1, c2);
    }} else {{
      grad.addColorStop(1, c1);
    }}
    g.fillStyle = grad;
    g.fillRect(x, y, w, h);
  }}

  function glow(x, y, r, color, a = 0.55) {{
    const grad = g.createRadialGradient(x, y, 0, x, y, r);
    grad.addColorStop(0, withAlpha(color, a));
    grad.addColorStop(0.45, withAlpha(color, a * 0.35));
    grad.addColorStop(1, withAlpha(color, 0));
    g.fillStyle = grad;
    g.beginPath();
    g.arc(x, y, r, 0, TAU);
    g.fill();
  }}

  function drawStarfield(t, W, H, tint = "#78EBF9") {{
    for (const s of STARS) {{
      const tw = 0.45 + 0.55 * sin(t * 2.4 + s.ph);
      const sx = s.x * W;
      const sy = s.y * H;
      g.fillStyle = withAlpha(s.hue > 0.72 ? tint : s.hue > 0.45 ? "#C692C6" : "#FFFFFF", 0.3 + 0.65 * tw);
      g.beginPath();
      g.arc(sx, sy, s.r * (0.85 + 0.25 * tw), 0, TAU);
      g.fill();
    }}
  }}

  function drawSparkle(x, y, size, color, rot = 0) {{
    g.save();
    g.translate(x, y);
    g.rotate(rot);
    g.scale(size, size);
    g.fillStyle = color;
    g.beginPath();
    g.moveTo(0, -1);
    g.quadraticCurveTo(0.16, -0.16, 1, 0);
    g.quadraticCurveTo(0.16, 0.16, 0, 1);
    g.quadraticCurveTo(-0.16, 0.16, -1, 0);
    g.quadraticCurveTo(-0.16, -0.16, 0, -1);
    g.closePath();
    g.fill();
    g.restore();
  }}

  function drawEarthGlobe(cx, cy, R, t, opts = {{}}) {{
    const spin = (opts.spinSpeed || 1.0) * t;
    const stretchX = opts.stretchX || 1.0;
    const stretchY = opts.stretchY || 1.0;
    const oceanBulge = opts.oceanBulge || 0.0;

    g.save();
    g.translate(cx, cy);

    // Outer cosmic orbital halo rings (signature Kurzgesagt)
    glow(0, 0, R * 1.85, "#2B7FFF", 0.32);
    g.fillStyle = withAlpha("#1B3B8C", 0.42);
    g.beginPath();
    g.ellipse(0, 0, R * (1.28 + oceanBulge * 0.22), R * (1.28 - oceanBulge * 0.06), 0, 0, TAU);
    g.fill();

    // Equatorial ocean bulge glow layer
    if (oceanBulge > 0.01) {{
      g.fillStyle = withAlpha("#56FFE8", 0.35 + 0.25 * oceanBulge);
      g.beginPath();
      g.ellipse(0, 0, R * (stretchX + oceanBulge * 0.26), R * (stretchY * 0.56), 0, 0, TAU);
      g.fill();
    }}

    // Clipped flat-vector Earth sphere
    g.save();
    g.scale(stretchX, stretchY);
    g.beginPath();
    g.arc(0, 0, R, 0, TAU);
    g.clip();

    // Ocean gradient
    const og = g.createLinearGradient(-R, -R, R, R);
    og.addColorStop(0, "#1D9BF0");
    og.addColorStop(0.55, "#0E6FD6");
    og.addColorStop(1, "#0B4DA2");
    g.fillStyle = og;
    g.fillRect(-R - 4, -R - 4, R * 2 + 8, R * 2 + 8);

    // Scrolling flat-vector layered continents (emerald -> lime -> desert gold)
    const offset = ((spin * 150) % (R * 3.2));
    for (let rep = -1; rep <= 1; rep++) {{
      const bx = rep * R * 3.2 - offset;
      // Northern lush continent
      g.fillStyle = "#19B87A";
      g.beginPath();
      g.roundRect(bx - R * 0.85, -R * 0.68, R * 1.45, R * 0.52, R * 0.24);
      g.fill();
      g.fillStyle = "#62D96B";
      g.beginPath();
      g.roundRect(bx - R * 0.68, -R * 0.42, R * 1.15, R * 0.26, R * 0.13);
      g.fill();
      // Equatorial golden desert band
      g.fillStyle = "#FFD147";
      g.beginPath();
      g.roundRect(bx - R * 0.45, -R * 0.14, R * 0.96, R * 0.32, R * 0.16);
      g.fill();
      // Southern landmass
      g.fillStyle = "#22C58B";
      g.beginPath();
      g.roundRect(bx + R * 0.65, R * 0.18, R * 1.05, R * 0.44, R * 0.22);
      g.fill();
      g.fillStyle = "#FF8B3D";
      g.beginPath();
      g.roundRect(bx + R * 0.82, R * 0.34, R * 0.65, R * 0.22, R * 0.11);
      g.fill();
    }}

    // Equatorial turquoise flood band when bulging
    if (oceanBulge > 0.05) {{
      g.fillStyle = withAlpha("#56FFE8", 0.72 * oceanBulge);
      g.fillRect(-R - 4, -R * 0.26 * oceanBulge, R * 2 + 8, R * 0.52 * oceanBulge);
    }}

    // Puffed white flat clouds drifting faster than terrain
    const cOff = ((spin * 225) % (R * 3.4));
    g.fillStyle = withAlpha("#F2FFFA", 0.88);
    for (let rep = -1; rep <= 1; rep++) {{
      const cx0 = rep * R * 3.4 - cOff;
      g.beginPath();
      g.roundRect(cx0 - R * 0.4, -R * 0.55, R * 0.78, R * 0.16, R * 0.08);
      g.roundRect(cx0 + R * 0.5, R * 0.06, R * 0.88, R * 0.18, R * 0.09);
      g.roundRect(cx0 - R * 0.9, R * 0.45, R * 0.65, R * 0.14, R * 0.07);
      g.fill();
    }}

    // Crisp Kurzgesagt crescent shadow on lower-right limb
    g.fillStyle = withAlpha("#08184A", 0.28);
    g.beginPath();
    g.arc(R * 0.28, R * 0.24, R * 1.04, 0, TAU);
    g.arc(0, 0, R * 1.04, 0, TAU, true);
    g.fill();

    // Inner bright cyan rim highlight
    g.strokeStyle = withAlpha("#78EBF9", 0.65);
    g.lineWidth = max(4, R * 0.032);
    g.beginPath();
    g.arc(0, 0, R - 2, 0, TAU);
    g.stroke();
    g.restore();

    // Optional fast-forward icon (matching Kurzgesagt Shot #1)
    if (opts.showFastForward) {{
      const pulse = 1 + 0.06 * sin(t * 7.5);
      g.save();
      g.scale(pulse, pulse);
      g.fillStyle = withAlpha("#070B2A", 0.32);
      const s = R * 0.28;
      for (const ox of [-s * 0.62, s * 0.34]) {{
        g.beginPath();
        g.moveTo(ox - s * 0.4, -s * 0.72 + 8);
        g.lineTo(ox + s * 0.72, 8);
        g.lineTo(ox - s * 0.4, s * 0.72 + 8);
        g.closePath();
        g.fill();
      }}
      g.fillStyle = "#FFFFFF";
      for (const ox of [-s * 0.62, s * 0.34]) {{
        g.beginPath();
        g.moveTo(ox - s * 0.4, -s * 0.72);
        g.lineTo(ox + s * 0.72, 0);
        g.lineTo(ox - s * 0.4, s * 0.72);
        g.closePath();
        g.fill();
      }}
      g.restore();
    }}

    g.restore();
  }}

  // Signature Kurzgesagt flat-vector bird (no black outlines, pure vibrant fills)
  function drawKurzgesagtBird(x, y, scale, t, opts = {{}}) {{
    const body = opts.body || "#E91E63";
    const shade = opts.shade || "#B81450";
    const wing = opts.wing || "#00C8DC";
    const beak = opts.beak || "#FFD349";
    const tail = opts.tail || "#FF6D3F";
    const flip = opts.flip ? -1 : 1;
    const bob = sin(t * 4.2 + (opts.phase || 0)) * 5;
    const wingAngle = -0.18 + sin(t * 5.6 + (opts.phase || 0)) * 0.14;
    const blink = (t % 3.4) > 3.25 ? 0.15 : 1.0;

    g.save();
    g.translate(x, y + bob);
    g.scale(scale * flip, scale);

    // Legs & feet
    g.fillStyle = beak;
    g.beginPath();
    g.roundRect(-24, 58, 12, 34, 6);
    g.roundRect(10, 58, 12, 34, 6);
    g.roundRect(-30, 84, 28, 10, 5);
    g.roundRect(6, 84, 28, 10, 5);
    g.fill();

    // Tail feather plume
    g.save();
    g.translate(38, 18);
    g.rotate(0.32 + 0.08 * sin(t * 4));
    g.fillStyle = tail;
    g.beginPath();
    g.ellipse(18, 0, 26, 13, 0, 0, TAU);
    g.fill();
    g.restore();

    // Rounded pill-teardrop body
    g.fillStyle = body;
    g.beginPath();
    g.ellipse(0, 6, 46, 62, -0.06, 0, TAU);
    g.fill();

    // Subtle two-tone belly/back highlight
    g.fillStyle = shade;
    g.beginPath();
    g.ellipse(16, 20, 28, 44, -0.1, 0, TAU);
    g.fill();

    // Head crest tuft
    g.fillStyle = tail;
    g.beginPath();
    g.ellipse(8, -56, 16, 9, -0.45, 0, TAU);
    g.fill();

    // Articulated turquoise wing
    g.save();
    g.translate(4, 10);
    g.rotate(wingAngle);
    g.fillStyle = wing;
    g.beginPath();
    g.ellipse(-18, 10, 32, 18, -0.35, 0, TAU);
    g.fill();
    g.restore();

    // Bright yellow triangular beak
    g.fillStyle = beak;
    g.beginPath();
    g.moveTo(-36, -24);
    g.quadraticCurveTo(-66, -18, -56, -6);
    g.lineTo(-34, -4);
    g.closePath();
    g.fill();

    // Expressive round white eye + dark pupil
    g.save();
    g.translate(-22, -26);
    g.scale(1, blink);
    g.fillStyle = "#FFFFFF";
    g.beginPath();
    g.arc(0, 0, 11.5, 0, TAU);
    g.fill();
    g.fillStyle = "#141030";
    g.beginPath();
    g.arc(-3, -1, 5.8, 0, TAU);
    g.fill();
    g.fillStyle = "#FFFFFF";
    g.beginPath();
    g.arc(-5, -3.5, 2.2, 0, TAU);
    g.fill();
    g.restore();

    // Optional nightcap for sleep scene
    if (opts.nightcap) {{
      g.fillStyle = "#56FFE8";
      g.beginPath();
      g.moveTo(-28, -48);
      g.quadraticCurveTo(4, -95, 52, -52);
      g.quadraticCurveTo(18, -42, -28, -48);
      g.fill();
      g.fillStyle = "#FFFFFF";
      g.beginPath();
      g.arc(54, -50, 10, 0, TAU);
      g.fill();
    }}

    g.restore();
  }}

  function drawSpeechBubble(cx, cy, text, alpha) {{
    if (!text || alpha <= 0.04) return;
    const P = st.isPortrait;
    const fontSize = P ? 34 : 30;
    g.save();
    g.globalAlpha = alpha;
    g.font = `800 ${{fontSize}}px "Avenir Next", "Trebuchet MS", sans-serif`;
    const tw = min(P ? 520 : 440, g.measureText(text).width);
    const bw = tw + 56;
    const bh = fontSize + 34;
    const bx = clamp(cx - bw / 2, st.safe.left + 12, st.safe.right - bw - 12);
    const by = clamp(cy - bh / 2, st.safe.top + 140, st.safe.bottom - 220);

    // Bubble tail
    g.fillStyle = "#FFFFFF";
    g.beginPath();
    g.moveTo(bx + bw * 0.5 - 12, by + bh - 4);
    g.lineTo(bx + bw * 0.5 + 8, by + bh + 22);
    g.lineTo(bx + bw * 0.5 + 16, by + bh - 4);
    g.closePath();
    g.fill();

    // Rounded pill
    g.beginPath();
    g.roundRect(bx, by, bw, bh, bh / 2);
    g.fill();
    g.restore();

    st.drawText(text, bx + bw / 2, by + bh / 2 + 1, {{
      size: fontSize,
      weight: 800,
      family: '"Avenir Next", "Trebuchet MS", sans-serif',
      align: "center",
      baseline: "middle",
      color: "#1B1642",
      alpha,
      maxWidth: bw - 32,
      role: "speech",
    }});
  }}

  function drawActChrome(act, lt, dur, darkBg) {{
    const {{ safe, isPortrait: P, W }} = st;
    const enter = smoothstep(0, 0.35, lt);
    const exit = 1 - smoothstep(dur - 0.28, dur, lt);
    const alpha = clamp(enter * exit, 0, 1);
    const yLift = 20 * (1 - spring(lt * 1.4));

    // Top headline (safe-bounded, registered for readcheck)
    const titleY = safe.top + (P ? 96 : 56) + yLift;
    st.drawText(act.title, W / 2, titleY, {{
      size: P ? 56 : 52,
      weight: 900,
      family: '"Avenir Next", Futura, "Trebuchet MS", sans-serif',
      align: "center",
      baseline: "middle",
      color: darkBg ? "#F2FFFA" : "#111B3E",
      shadowColor: darkBg ? "#24B8FF" : "#FFFFFF",
      shadowBlur: darkBg ? 18 : 8,
      alpha,
      maxWidth: safe.w - 48,
      role: "headline",
    }});

    // Metric pill cleanly below headline (zero overlap)
    if (act.metric) {{
      const pillY = titleY + (P ? 76 : 64);
      st.drawChip(act.metric, W / 2, pillY, {{
        size: P ? 30 : 26,
        weight: 800,
        align: "center",
        padX: 28,
        padY: 12,
        radius: 999,
        bg: darkBg ? "#1B2E6B" : "#14204A",
        border: darkBg ? "#56FFE8" : "#FF5770",
        color: "#F2FFFA",
        alpha,
        role: "metric",
      }});
    }}
  }}

  function drawKurzgesagtCaptions(t, darkBg) {{
    if (!BURN_CAPTIONS) return;
    const cue = CAPTIONS.find((c) => t >= c.start && t <= c.end);
    if (!cue) return;
    const {{ safe, isPortrait: P, W }} = st;
    const fade = smoothstep(cue.start, cue.start + 0.08, t) * (1 - smoothstep(cue.end - 0.08, cue.end, t));
    const y = safe.bottom - (P ? 92 : 44);
    st.drawText(cue.text, W / 2, y, {{
      size: P ? 44 : 38,
      weight: 800,
      family: '"Avenir Next", "Trebuchet MS", sans-serif',
      align: "center",
      baseline: "middle",
      color: "#FFFFFF",
      strokeColor: "#0B102E",
      strokeWidth: 7,
      shadowColor: "rgba(7,11,42,0.55)",
      shadowBlur: 12,
      alpha: clamp(fade, 0, 1),
      maxWidth: safe.w - 44,
      role: "caption",
    }});
  }}

  // ---- 6 Kurzgesagt Visual Act Renderers ----

  function renderCosmicEarthHook(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#050924", "#0C184A", "#142466");
    drawStarfield(t, W, H, "#56FFE8");

    st.useCamera({{ zoom: 1.0 + 0.05 * Easing.easeInOutCubic(lt / dur), x: 0, y: 0, t }}, () => {{
      const cx = W / 2;
      const cy = H * (P ? 0.53 : 0.56);
      const R = P ? 275 : 235;
      // Orbital dotted ring
      g.save();
      g.strokeStyle = withAlpha("#56FFE8", 0.25);
      g.lineWidth = 4;
      g.setLineDash([14, 18]);
      g.beginPath();
      g.ellipse(cx, cy, R * 1.62, R * 0.58, -0.22, 0, TAU);
      g.stroke();
      g.restore();

      drawEarthGlobe(cx, cy, R, t, {{ spinSpeed: 1.9, showFastForward: true }});
      drawSparkle(cx - R * 1.25, cy - R * 0.65, 22, "#FFD349", t);
      drawSparkle(cx + R * 1.18, cy + R * 0.58, 16, "#56FFE8", -t);
    }});
    drawActChrome(act, lt, dur, true);
  }}

  function renderClockRhythm(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#160A3E", "#2C1268", "#421B8C");

    // Soft window moonlight beam
    g.fillStyle = withAlpha("#78EBF9", 0.12);
    g.beginPath();
    g.moveTo(W * 0.68, 0);
    g.lineTo(W, 0);
    g.lineTo(W * 0.72, H);
    g.lineTo(W * 0.22, H);
    g.closePath();
    g.fill();

    // Stylized floor horizon
    g.fillStyle = "#1E0E4F";
    g.fillRect(0, H * 0.72, W, H * 0.28);

    st.useCamera({{ zoom: 1.02 + 0.03 * sin(lt * 1.2), x: 0, y: 0, t }}, () => {{
      const clockX = P ? W * 0.5 : W * 0.38;
      const clockY = P ? H * 0.44 : H * 0.55;
      const R = P ? 175 : 165;
      const ring = sin(t * 28) * 0.07 * (sin(t * 4) > 0.2 ? 1 : 0);

      // Oversized crimson alarm clock (inspired by Kurzgesagt Shot #8)
      g.save();
      g.translate(clockX, clockY);
      g.rotate(ring);
      glow(0, 0, R * 1.6, "#FF5770", 0.28);
      // Bells
      g.fillStyle = "#FFD349";
      g.beginPath();
      g.arc(-R * 0.68, -R * 0.78, R * 0.34, PI * 0.85, PI * 2.15);
      g.arc(R * 0.68, -R * 0.78, R * 0.34, PI * 0.85, PI * 2.15);
      g.fill();
      // Legs
      g.fillStyle = "#2A125C";
      g.beginPath();
      g.roundRect(-R * 0.58, R * 0.68, R * 0.22, R * 0.36, 12);
      g.roundRect(R * 0.36, R * 0.68, R * 0.22, R * 0.36, 12);
      g.fill();
      // Body & face
      g.fillStyle = "#D81159";
      g.beginPath();
      g.arc(0, 0, R, 0, TAU);
      g.fill();
      g.fillStyle = "#FFF8EE";
      g.beginPath();
      g.arc(0, 0, R * 0.78, 0, TAU);
      g.fill();
      // 12-hour tick marks
      for (let i = 0; i < 12; i++) {{
        const ang = (i / 12) * TAU - PI / 2;
        g.fillStyle = i % 3 === 0 ? "#D81159" : "#31134D";
        g.beginPath();
        g.arc(cos(ang) * R * 0.62, sin(ang) * R * 0.62, i % 3 === 0 ? 9 : 5, 0, TAU);
        g.fill();
      }}
      // Fast spinning hands
      g.strokeStyle = "#1A1040";
      g.lineCap = "round";
      g.lineWidth = 13;
      g.beginPath();
      g.moveTo(0, 0);
      g.lineTo(cos(t * 2.4 - PI / 2) * R * 0.42, sin(t * 2.4 - PI / 2) * R * 0.42);
      g.stroke();
      g.strokeStyle = "#FF5770";
      g.lineWidth = 8;
      g.beginPath();
      g.moveTo(0, 0);
      g.lineTo(cos(t * 9.5 - PI / 2) * R * 0.6, sin(t * 9.5 - PI / 2) * R * 0.6);
      g.stroke();
      g.fillStyle = "#1A1040";
      g.beginPath();
      g.arc(0, 0, 12, 0, TAU);
      g.fill();
      g.restore();

      // Sleepy Kurzgesagt bird beside clock
      const bx = P ? W * 0.56 : W * 0.68;
      const by = P ? H * 0.73 : H * 0.62;
      drawKurzgesagtBird(bx, by, P ? 1.55 : 1.45, t, {{ nightcap: true }});
      drawSpeechBubble(bx, by - (P ? 165 : 155), act.speech_bubble, smoothstep(0.6, 1.0, lt));
    }});
    drawActChrome(act, lt, dur, true);
  }}

  function renderDaylightBirdHill(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#239BFF", "#5CE1E6", "#A6FFF5");

    // Radiant Kurzgesagt sun growing as clouds dissolve
    const sunProg = smoothstep(0.4, dur * 0.72, lt);
    const sunX = W * (P ? 0.5 : 0.64);
    const sunY = H * (P ? 0.37 : 0.36);
    glow(sunX, sunY, 170 + sunProg * 140, "#FFF799", 0.5 + 0.35 * sunProg);
    g.fillStyle = "#FFF8CC";
    g.beginPath();
    g.arc(sunX, sunY, 44 + 28 * sunProg, 0, TAU);
    g.fill();

    // Puffed flat-vector clouds dissolving into dots (Kurzgesagt Shot #11)
    const cloudFade = 1 - 0.72 * sunProg;
    for (const c of CLOUDS) {{
      const cx = ((c.x + t * c.spd) % 1.25 - 0.12) * W;
      const cy = c.y * H + (P ? 90 : 30);
      const s = c.s * (P ? 54 : 58) * (0.45 + 0.55 * cloudFade);
      g.fillStyle = withAlpha("#FFFFFF", 0.92 * cloudFade);
      for (const [ox, oy, rr] of [[0, 0, s * 0.65], [-s * 0.55, s * 0.16, s * 0.48], [s * 0.58, s * 0.14, s * 0.5]]) {{
        g.beginPath();
        g.arc(cx + ox, cy + oy, rr, 0, TAU);
        g.fill();
      }}
    }}

    st.useCamera({{ zoom: 1.0 + 0.04 * (lt / dur), x: 0, y: 0, t }}, () => {{
      // Curved teal-emerald hillside
      const hillGrad = g.createLinearGradient(0, H * 0.62, 0, H);
      hillGrad.addColorStop(0, "#14C8B4");
      hillGrad.addColorStop(0.5, "#0D8E99");
      hillGrad.addColorStop(1, "#0B4F6C");
      g.fillStyle = hillGrad;
      g.beginPath();
      g.ellipse(W * 0.55, H * 1.12, W * 0.92, H * 0.48, -0.06, 0, TAU);
      g.fill();

      // Two Kurzgesagt birds perched on hill looking skyward
      const b1x = W * (P ? 0.44 : 0.46);
      const b1y = H * (P ? 0.67 : 0.64);
      drawKurzgesagtBird(b1x, b1y, P ? 1.65 : 1.55, t, {{ body: "#E91E63", wing: "#00C8DC" }});
      drawKurzgesagtBird(b1x + (P ? 175 : 185), b1y + 34, P ? 1.05 : 1.0, t, {{
        body: "#C942B8", shade: "#8D268A", wing: "#78EBF9", phase: 1.4,
      }});

      drawSpeechBubble(b1x - 40, b1y - 165, act.speech_bubble, smoothstep(0.55, 0.95, lt));
    }});
    drawActChrome(act, lt, dur, false);
  }}

  function renderIsometricClimate(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#3AC7FF", "#78EBF9", "#B9FFF8");

    st.useCamera({{ zoom: 1.0 + 0.04 * Easing.easeOutCubic(lt / dur), x: 0, y: 0, t }}, () => {{
      const cx = W * 0.5;
      const cy = H * (P ? 0.56 : 0.58);
      const tileW = P ? 145 : 165;
      const tileH = tileW * 0.52;

      // 3x3 Isometric grass tiles grid (inspired by Kurzgesagt Shot #12-#13)
      for (let r = -1; r <= 1; r++) {{
        for (let c = -1; c <= 1; c++) {{
          const tx = cx + (c - r) * (tileW * 0.92);
          const ty = cy + (c + r) * (tileH * 0.92) + sin(t * 2.2 + r + c) * 6;
          // Top emerald diamond
          g.fillStyle = (r + c) % 2 === 0 ? "#8BE04E" : "#6BCB46";
          g.beginPath();
          g.moveTo(tx, ty - tileH);
          g.lineTo(tx + tileW, ty);
          g.lineTo(tx, ty + tileH);
          g.lineTo(tx - tileW, ty);
          g.closePath();
          g.fill();
          // Left bevel
          g.fillStyle = "#3E9F42";
          g.beginPath();
          g.moveTo(tx - tileW, ty);
          g.lineTo(tx, ty + tileH);
          g.lineTo(tx, ty + tileH + 22);
          g.lineTo(tx - tileW, ty + 22);
          g.closePath();
          g.fill();
          // Right bevel
          g.fillStyle = "#2A7A38";
          g.beginPath();
          g.moveTo(tx + tileW, ty);
          g.lineTo(tx, ty + tileH);
          g.lineTo(tx, ty + tileH + 22);
          g.lineTo(tx + tileW, ty + 22);
          g.closePath();
          g.fill();
        }}
      }}

      // Animated rising crimson thermometer at center
      const thermoH = P ? 260 : 230;
      const level = clamp(smoothstep(0.3, dur * 0.78, lt), 0.15, 0.96);
      g.save();
      g.translate(cx, cy - 20);
      glow(0, -thermoH * 0.25, 160, "#FF5770", 0.32 * level);
      g.fillStyle = "#FFFFFF";
      g.beginPath();
      g.roundRect(-26, -thermoH, 52, thermoH, 26);
      g.arc(0, 12, 46, 0, TAU);
      g.fill();
      g.fillStyle = "#E91E63";
      g.beginPath();
      g.roundRect(-14, -thermoH * level, 28, thermoH * level + 10, 14);
      g.arc(0, 12, 34, 0, TAU);
      g.fill();
      g.restore();
    }});
    drawActChrome(act, lt, dur, false);
  }}

  function renderOceanBulgeCutaway(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#050924", "#101E56", "#1C2F78");
    drawStarfield(t, W, H, "#FFD349");

    const deform = smoothstep(0.35, dur * 0.72, lt);
    st.useCamera({{ zoom: 1.0 + 0.04 * deform, x: 0, y: 0, t }}, () => {{
      const cx = W / 2;
      const cy = H * (P ? 0.52 : 0.52);
      const R = P ? 245 : 210;

      // Tilted crimson rotation axis (Kurzgesagt Shot #15)
      g.save();
      g.strokeStyle = "#FF5770";
      g.lineWidth = 10;
      g.lineCap = "round";
      g.beginPath();
      g.moveTo(cx, cy - R * 1.48);
      g.lineTo(cx, cy + R * 1.48);
      g.stroke();

      // Spin loop arrows at poles
      g.strokeStyle = "#FFD349";
      g.lineWidth = 8;
      for (const sgn of [-1, 1]) {{
        g.beginPath();
        g.ellipse(cx, cy + sgn * R * 1.24, R * 0.34, R * 0.11, 0, 0.2, PI * 1.65);
        g.stroke();
      }}
      g.restore();

      // Stretching oblate Earth with glowing cyan equatorial bulge
      drawEarthGlobe(cx, cy, R, t, {{
        spinSpeed: 2.3,
        stretchX: 1.0 + 0.22 * deform,
        stretchY: 1.0 - 0.12 * deform,
        oceanBulge: deform,
      }});

      // Outward centrifugal arrows on left and right equator
      for (const dir of [-1, 1]) {{
        const ax = cx + dir * (R * (1.28 + 0.26 * deform) + 12 * sin(t * 7));
        g.fillStyle = "#56FFE8";
        g.beginPath();
        g.moveTo(ax + dir * 48, cy);
        g.lineTo(ax - dir * 10, cy - 30);
        g.lineTo(ax - dir * 10, cy + 30);
        g.closePath();
        g.fill();
      }}
    }});
    drawActChrome(act, lt, dur, true);
  }}

  function renderCosmicFinale(act, t, lt, dur) {{
    const {{ W, H, isPortrait: P }} = st;
    fillRectGrad(0, 0, W, H, "#23256B", "#8E4BB5", "#FF9A76");
    drawStarfield(t, W, H * 0.55, "#FFD349");

    // Twin golden sunset suns reflecting over ocean (Kurzgesagt Shot #17 finale)
    const sunY = H * (P ? 0.56 : 0.58) - 18 * sin(lt * 0.6);
    glow(W * 0.5, sunY, P ? 280 : 320, "#FFD349", 0.62);
    g.fillStyle = "#FFF5B8";
    g.beginPath();
    g.arc(W * 0.5, sunY, P ? 92 : 108, 0, TAU);
    g.fill();

    // Shimmering deep violet ocean horizon
    const seaTop = H * (P ? 0.60 : 0.62);
    fillRectGrad(0, seaTop, W, H - seaTop, "#462A8B", "#261663", "#120A3D");

    // Golden sunset water shimmer bars
    g.fillStyle = withAlpha("#FFD349", 0.72);
    for (let i = 0; i < 6; i++) {{
      const rw = (170 - i * 22) + 14 * sin(t * 3.5 + i);
      g.beginPath();
      g.roundRect(W * 0.5 - rw / 2, seaTop + 16 + i * 24, rw, 10, 5);
      g.fill();
    }}

    st.useCamera({{ zoom: 1.0 + 0.03 * (lt / dur), x: 0, y: 0, t }}, () => {{
      // Stylized floating magenta-coral island/rooftop foreground
      g.fillStyle = "#D81159";
      g.beginPath();
      g.moveTo(W * 0.16, H * 0.88);
      g.lineTo(W * 0.5, H * 0.71);
      g.lineTo(W * 0.84, H * 0.88);
      g.lineTo(W * 0.84, H);
      g.lineTo(W * 0.16, H);
      g.closePath();
      g.fill();
      g.fillStyle = "#FF5770";
      g.beginPath();
      g.moveTo(W * 0.16, H * 0.88);
      g.lineTo(W * 0.5, H * 0.71);
      g.lineTo(W * 0.5, H);
      g.lineTo(W * 0.16, H);
      g.closePath();
      g.fill();

      // Kurzgesagt bird watching the sunset
      const bx = W * 0.5;
      const by = H * 0.68;
      drawKurzgesagtBird(bx, by, P ? 1.3 : 1.22, t, {{ body: "#E91E63", wing: "#56FFE8" }});
      drawSpeechBubble(bx + (P ? 0 : 190), by - 140, act.speech_bubble, smoothstep(0.6, 1.0, lt));
    }});
    drawActChrome(act, lt, dur, true);
  }}

  const RENDERERS = {{
    cosmic_earth_hook: renderCosmicEarthHook,
    clock_rhythm: renderClockRhythm,
    daylight_bird_hill: renderDaylightBirdHill,
    isometric_climate: renderIsometricClimate,
    ocean_bulge_cutaway: renderOceanBulgeCutaway,
    cosmic_finale: renderCosmicFinale,
  }};

  st.start((t) => {{
    const act = ACTS.find((a) => t >= a.start && t < a.end) || ACTS[ACTS.length - 1];
    const lt = clamp(t - act.start, 0, max(0.05, act.end - act.start));
    const dur = max(0.05, act.end - act.start);
    const fn = RENDERERS[act.visual] || renderCosmicEarthHook;
    fn(act, t, lt, dur);

    // Subtle crisp wipe flash at act cuts
    if (act.index > 0 && lt < 0.16) {{
      const flash = (1 - lt / 0.16) * 0.22;
      g.fillStyle = withAlpha("#F2FFFA", flash);
      g.fillRect(0, 0, st.W, st.H);
    }}

    const darkBg = act.visual !== "daylight_bird_hill" && act.visual !== "isometric_climate";
    drawKurzgesagtCaptions(t, darkBg);
  }});
</script>
</body>
</html>
"""


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip(), flags=re.IGNORECASE | re.MULTILINE)
    start = cleaned.find('{')
    end = cleaned.rfind('}')
    if start < 0 or end <= start:
        raise ValueError('No JSON object in planner reply')
    return json.loads(cleaned[start:end + 1])


def fallback_plan(
    topic: str,
    language: str = 'vi',
    aspect_ratio: str = '16:9',
    act_count: int = 5,
    *,
    style: str = 'kurzgesagt-cosmos',
    pacing: str = 'medium',
    transition: str = 'fade',
    palette: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic ReelMimic/Kurzgesagt-structured outline when AI chat planner is unavailable."""
    clean_topic = ' '.join(topic.split()).strip()[:100]
    safe_style = style if style in ANIMATION_STYLE_MAP else 'kurzgesagt-cosmos'
    safe_palette = sanitize_palette(palette, safe_style)
    visuals = ['cosmic_earth_hook', 'clock_rhythm', 'daylight_bird_hill', 'ocean_bulge_cutaway', 'cosmic_finale']
    if act_count == 6:
        visuals.insert(3, 'isometric_climate')
    elif act_count < 5:
        visuals = visuals[:act_count - 1] + ['cosmic_finale']

    if language == 'en':
        templates = [
            ('THE BIG QUESTION', 'ACT 1', '', f'What really happens when we explore {clean_topic}?', 'whoosh'),
            ('THE HIDDEN MECHANISM', '2X SCALE', 'Wait what?', f'Beneath the surface, {clean_topic} follows a surprising physical rhythm that shapes everything around us.', 'pop'),
            ('EVERYDAY IMPACT', 'REAL WORLD', 'Look up!', f'Even small shifts trigger dramatic chain reactions across nature, energy, and daily life.', 'chime'),
            ('THE EXTREME LIMIT', 'CRITICAL POINT', '', f'Push the system to its extreme and forces collide in ways our intuition never expects.', 'riser'),
            ('NEW PERSPECTIVE', 'IN A NUTSHELL', 'Mind blown!', f'Understanding {clean_topic} reveals just how fragile and astonishing our universe truly is.', 'chime'),
        ]
    else:
        templates = [
            (clean_topic.upper()[:48], 'KHÁM PHÁ', '', f'Điều gì thực sự xảy ra khi chúng ta nhìn sâu vào {clean_topic}?', 'whoosh'),
            ('CƠ CHẾ ẨN GIẤU', 'NHỊP VẬN HÀNH', 'Khoan đã!', f'Ẩn sau bề mặt quen thuộc, {clean_topic} vận hành theo những quy luật vật lý đầy bất ngờ.', 'pop'),
            ('TÁC ĐỘNG BẤT NGỜ', 'PHẢN ỨNG DÂY CHUYỀN', 'Nhìn kìa!', f'Chỉ một thay đổi nhỏ cũng đủ tạo ra chuỗi hiệu ứng lan tỏa khắp tự nhiên và đời sống hàng ngày.', 'chime'),
            ('KHI ĐẨY TỚI GIỚI HẠN', 'ĐIỂM BÙNG PHÁT', '', f'Khi đẩy mọi thứ tới cực hạn, các lực tự nhiên va chạm theo cách vượt xa trực giác thông thường.', 'riser'),
            ('GÓC NHÌN MỚI', 'TÓM LẠI', 'Thú vị thật!', f'Hiểu về {clean_topic} cho thấy thế giới quanh ta vừa mong manh vừa kỳ diệu đến nhường nào.', 'chime'),
        ]

    acts = []
    for i, vis in enumerate(visuals):
        tpl = templates[min(i, len(templates) - 1)]
        acts.append({
            'visual': vis,
            'title': tpl[0],
            'metric': tpl[1],
            'speech_bubble': tpl[2],
            'narration': tpl[3],
            'sfx': tpl[4],
        })
    return {
        'title': clean_topic,
        'style': safe_style,
        'pacing': pacing if pacing in PACINGS else 'medium',
        'transition': transition if transition in TRANSITIONS else 'fade',
        'palette': safe_palette,
        'language': language,
        'voice_id': 'en-male' if language == 'en' else 'vi-male',
        'aspect_ratio': aspect_ratio,
        'bgm': 'editorial_pulse',
        'source': 'template',
        'acts': acts,
    }


def parse_ai_plan(
    raw_text: str,
    topic: str,
    language: str,
    aspect_ratio: str,
    act_count: int,
    *,
    style: str = 'kurzgesagt-cosmos',
    pacing: str = 'medium',
    transition: str = 'fade',
    palette: list[str] | None = None,
) -> dict[str, Any]:
    """Validate and sanitize an LLM-generated ReelMimic/Kurzgesagt blueprint."""
    data = _extract_json_object(raw_text)
    raw_acts = data.get('acts')
    if not isinstance(raw_acts, list) or len(raw_acts) < 2:
        raise ValueError('Planner returned too few acts')
    sanitized_acts = []
    default_visuals = ['cosmic_earth_hook', 'clock_rhythm', 'daylight_bird_hill', 'isometric_climate', 'ocean_bulge_cutaway', 'cosmic_finale']
    for idx, item in enumerate(raw_acts[:8]):
        if not isinstance(item, dict):
            continue
        vis = str(item.get('visual') or '').strip()
        if vis not in VISUAL_TEMPLATES:
            vis = default_visuals[min(idx, len(default_visuals) - 1)]
        sfx = str(item.get('sfx') or 'whoosh').strip()
        if sfx not in SFX_CUES:
            sfx = 'whoosh'
        title = ' '.join(str(item.get('title') or f'ACT {idx + 1}').split())[:80]
        metric = ' '.join(str(item.get('metric') or '').split())[:40]
        bubble = ' '.join(str(item.get('speech_bubble') or '').split())[:48]
        narration = ' '.join(str(item.get('narration') or '').split())[:420]
        if len(narration) < 3:
            continue
        sanitized_acts.append(ExplainerActInput(
            visual=vis, title=title, metric=metric, speech_bubble=bubble, narration=narration, sfx=sfx,
        ).model_dump())
    if len(sanitized_acts) < 2:
        raise ValueError('Planner returned no usable acts')
    title = ' '.join(str(data.get('title') or topic).split())[:120] or topic[:120]
    safe_style = style if style in ANIMATION_STYLE_MAP else 'kurzgesagt-cosmos'
    return {
        'title': title,
        'style': safe_style,
        'pacing': pacing if pacing in PACINGS else 'medium',
        'transition': transition if transition in TRANSITIONS else 'fade',
        'palette': sanitize_palette(palette, safe_style),
        'language': language,
        'voice_id': 'en-male' if language == 'en' else 'vi-male',
        'aspect_ratio': aspect_ratio,
        'bgm': 'editorial_pulse',
        'source': 'ai',
        'acts': sanitized_acts,
    }


def render_explainer_video(
    spec_input: dict[str, Any],
    work_dir: Path,
    stage_cb=None,
    force_offline_tts: bool = False,
    run_qa: bool = True,
) -> dict[str, Any]:
    """End-to-end deterministic 2D animation pipeline (ReelMimic 7 styles + Kurzgesagt)."""
    style_id = str(spec_input.get('style') or 'kurzgesagt-cosmos')
    custom_palette = bool(spec_input.get('palette'))
    custom_transition = (spec_input.get('transition') or 'fade') != 'fade'
    root = find_explainer_root()
    use_external = bool(
        root
        and shutil.which('node')
        and style_id == 'kurzgesagt-cosmos'
        and not custom_palette
        and not custom_transition
    )
    if not use_external:
        if not builtin_renderer_ready():
            raise RuntimeError('Explainer / ReelMimic 2D engine unavailable on this server')
        return render_reelmimic_builtin(
            spec_input,
            work_dir,
            voices=VOICES,
            stage_cb=stage_cb,
            force_offline_tts=force_offline_tts,
        )

    def mark(stage: str) -> None:
        if stage_cb:
            stage_cb(stage)

    work_dir.mkdir(parents=True, exist_ok=True)
    mark('tts')
    audio_info = synthesize_acts_audio(
        root=root,
        acts=spec_input['acts'],
        voice_id=spec_input['voice_id'],
        work_dir=work_dir,
        force_offline=force_offline_tts,
    )

    mark('compile')
    scene_spec = {
        'title': spec_input['title'],
        'fps': int(spec_input.get('fps', 30)),
        'duration': audio_info['duration'],
        'bgm': spec_input.get('bgm', 'editorial_pulse'),
        'burn_captions': bool(spec_input.get('burn_captions', True)),
        'acts': audio_info['acts'],
        'captions': audio_info['captions'],
        'events': audio_info['events'],
    }
    html_path = work_dir / 'index.html'
    html_path.write_text(compile_kurzgesagt_html(scene_spec), encoding='utf-8')

    readcheck_passed = True
    if run_qa:
        mark('readcheck')
        qa_res = subprocess.run(
            ['node', str(root / 'core' / 'render' / 'readcheck.mjs'), str(html_path),
             '--aspects', spec_input['aspect_ratio'], '--samples', '6'],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if qa_res.returncode != 0:
            raise RuntimeError(f'Readcheck QA failed: {(qa_res.stdout or qa_res.stderr)[:400]}')
        readcheck_passed = True

    mark('audio_mix')
    py_bin = _python_audio_bin()
    mix_wav = work_dir / 'master.wav'
    subprocess.run(
        [
            py_bin,
            str(root / 'core' / 'audio' / 'mix_master.py'),
            '--duration', f"{audio_info['duration']:.3f}",
            '--bgm', spec_input.get('bgm', 'editorial_pulse'),
            '--voice', str(audio_info['voice_wav']),
            '--events-json', json.dumps(audio_info['events']),
            '--out', str(mix_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )

    mark('render')
    out_mp4 = work_dir / 'explainer.mp4'
    subprocess.run(
        [
            'node',
            str(root / 'core' / 'render' / 'render-video.mjs'),
            str(html_path),
            '--aspect', spec_input['aspect_ratio'],
            '--fps', str(int(spec_input.get('fps', 30))),
            '--duration', f"{audio_info['duration']:.3f}",
            '--audio', str(mix_wav),
            '--out', str(out_mp4),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=600,
    )
    if not out_mp4.is_file() or out_mp4.stat().st_size < 1024:
        raise RuntimeError('Rendered MP4 missing or empty')

    return {
        'mp4_path': out_mp4,
        'html_path': html_path,
        'duration': audio_info['duration'],
        'tts_engine': audio_info['engine'],
        'srt': audio_info['srt'],
        'readcheck_passed': readcheck_passed,
    }


class ExplainerService:
    """Tenant-isolated, idempotent background renderer for Kurzgesagt Explainer Studio."""

    def __init__(self, projects, store):
        self.db = projects
        self.store = store
        self.jobs = projects.data.setdefault('explainer_jobs', {})
        dirty = False
        for key, job in self.jobs.items():
            if job.get('status') in ('queued', 'processing'):
                staged = job.pop('staged', None)
                if staged:
                    self.store.delete_media(staged, owner_id=key.rsplit(':', 1)[0])
                job.update(status='interrupted', stage='interrupted', updated_at=int(time.time()))
                dirty = True
        if dirty:
            projects.save()

    def _public(self, job: dict[str, Any]) -> dict[str, Any]:
        return {k: copy.deepcopy(v) for k, v in job.items() if k not in ('staged', 'payload')}

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self.db.lock:
            items = [
                self._public(job)
                for key, job in self.jobs.items()
                if key.startswith(owner + ':')
            ]
            items.sort(key=lambda x: x.get('created_at', 0), reverse=True)
            return items

    def get(self, owner: str, rid: str) -> dict[str, Any]:
        with self.db.lock:
            job = self.jobs.get(f'{owner}:{rid}')
            if not job:
                raise HTTPException(404, 'Explainer receipt not found')
            return self._public(job)

    def submit(self, owner: str, payload: dict[str, Any], admit, reserve, renderer=render_explainer_video) -> dict[str, Any]:
        rid = str(payload['request_id'])
        key = f'{owner}:{rid}'
        fingerprint = {k: v for k, v in payload.items() if k != 'request_id'}
        with self.db.lock:
            if key in self.jobs:
                existing = self.jobs[key]
                if existing.get('payload') != fingerprint:
                    raise HTTPException(409, 'Receipt UUID already bound to a different explainer payload')
                return self._public(existing)
            if any(key in self.db.data.get(table, {}) for table in (
                'requests', 'reference_imports', 'image_imports', 'web_download_requests',
                'facebook_publications', 'vietsub_jobs',
            )):
                raise HTTPException(409, 'UUID already used for another action')
            if any(j.get('status') == 'processing' for j in self.jobs.values()):
                raise HTTPException(429, 'Explainer render worker busy')
            if not capability()['available'] and renderer is render_explainer_video:
                raise HTTPException(503, 'Explainer engine unavailable on this server')
            admit()
            authority = reserve()
            now = int(time.time())
            job = {
                'request_id': rid,
                'title': payload['title'],
                'style': payload['style'],
                'aspect_ratio': payload['aspect_ratio'],
                'voice_id': payload['voice_id'],
                'bgm': payload['bgm'],
                'act_count': len(payload['acts']),
                'status': 'processing',
                'stage': 'queued',
                'created_at': now,
                'updated_at': now,
                'payload': fingerprint,
            }
            self.jobs[key] = job
            try:
                self.db.save()
                threading.Thread(
                    target=self._run,
                    args=(owner, job, copy.deepcopy(fingerprint), authority, renderer),
                    daemon=True,
                ).start()
            except BaseException:
                self.jobs.pop(key, None)
                authority.release()
                self.db.save()
                raise
            return self._public(job)

    def _run(self, owner: str, job: dict[str, Any], payload: dict[str, Any], authority, renderer) -> None:
        mid = None

        def set_stage(stage: str) -> None:
            authority.check()
            with self.db.lock:
                job['stage'] = stage
                job['updated_at'] = int(time.time())
                self.db.save()

        try:
            authority.check()
            with tempfile.TemporaryDirectory(prefix='muse-explainer-') as folder:
                result = renderer(payload, Path(folder), stage_cb=set_stage)
                data = Path(result['mp4_path']).read_bytes()
            with self.db.lock:
                authority.check()
                name = f'explainer-{uuid.uuid4().hex}.mp4'
                job['staged'] = name
                self.db.save()
                self.store.write_media(name, data, owner)
                mid = name
                authority.check()
                job.pop('staged', None)
                job.update(
                    status='completed',
                    stage='completed',
                    media_id=name,
                    duration=result.get('duration'),
                    tts_engine=result.get('tts_engine'),
                    readcheck_passed=bool(result.get('readcheck_passed', True)),
                    srt=result.get('srt', ''),
                    updated_at=int(time.time()),
                )
                self.db.save()
        except Exception as exc:
            with self.db.lock:
                if mid:
                    self.store.delete_media(mid, owner_id=owner)
                for field in ('staged', 'media_id', 'srt'):
                    job.pop(field, None)
                job.update(
                    status='failed',
                    stage='failed',
                    error=str(exc)[:240] or 'Render failed',
                    updated_at=int(time.time()),
                )
                self.db.save()
        finally:
            authority.release()
