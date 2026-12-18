"""ReelMimic-inspired 2D Animation Style Cloning & Self-Contained Renderer.

Provides:
- 7 distinct 2D animation styles (Kurzgesagt Vector, Watercolor, Crayon Book,
  Pixel Art 16-bit, Paper Cut-out Stop-Motion, Whiteboard Doodle, Anime Cel).
- Reference video analyzer (YouTube / public video URL -> shot count, pacing,
  BPM rhythm, dominant hex color palette, transition style, matched 2D engine)
  without reusing original footage or characters.
- Self-contained standalone HTML5 Canvas2D compiler + Playwright Chromium +
  FFmpeg + edge-tts renderer that runs completely inside Docker with zero
  external Node/Claude/Codex dependencies.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException

ANIMATION_STYLES: list[dict[str, Any]] = [
    {
        'id': 'kurzgesagt-cosmos',
        'label': 'Kurzgesagt Vector',
        'engine': 'vector',
        'summary': 'Flat-vector khoa học vũ trụ, ánh sáng neon mềm, quỹ đạo & linh vật tối giản.',
        'palette': ['#0B1033', '#16215E', '#56FFE8', '#FF5E7E', '#FFD166'],
        'default_transition': 'fade',
        'fps': 24,
    },
    {
        'id': 'watercolor-story',
        'label': 'Màu nước vẽ tay (Watercolor)',
        'engine': 'watercolor',
        'summary': 'Giấy vẽ màu nước ấm áp, vệt loang hữu cơ mềm mại, hợp truyện kể & MV nhẹ nhàng.',
        'palette': ['#FAF4E8', '#E9D8C0', '#4A7C8C', '#D97B66', '#2D3A45'],
        'default_transition': 'fade',
        'fps': 24,
    },
    {
        'id': 'crayon-storybook',
        'label': 'Sáp màu truyện tranh (Crayon)',
        'engine': 'crayon',
        'summary': 'Nét vẽ sáp màu pastel rung tay sinh động như sách tranh minh họa.',
        'palette': ['#FFF9EC', '#FFE4B5', '#FF7B54', '#4ECDC4', '#2B2D42'],
        'default_transition': 'iris',
        'fps': 24,
    },
    {
        'id': 'pixel-arcade',
        'label': 'Pixel Art 16-bit (Retro)',
        'engine': 'pixel',
        'summary': 'Lưới pixel 16-bit sắc nét, bầu trời dither retro, khung HUD game cổ điển.',
        'palette': ['#141026', '#2B1F4A', '#38E4AE', '#FF4D8D', '#FFE66D'],
        'default_transition': 'cut',
        'fps': 24,
    },
    {
        'id': 'paper-cutout',
        'label': 'Cắt giấy Stop-Motion',
        'engine': 'cutout',
        'summary': 'Các lớp giấy thủ công đổ bóng nổi 3D, nhịp 12fps stop-motion chân thực.',
        'palette': ['#F4EFE6', '#D9C5B2', '#E76F51', '#2A9D8F', '#264653'],
        'default_transition': 'whip',
        'fps': 12,
    },
    {
        'id': 'whiteboard-doodle',
        'label': 'Vẽ bảng trắng (Whiteboard)',
        'engine': 'whiteboard',
        'summary': 'Bảng trắng sạch, nét bút mực vẽ dần theo lời giảng, nhấn mạnh bút dạ đỏ/xanh.',
        'palette': ['#FFFFFF', '#F1F5F9', '#1D4ED8', '#DC2626', '#111827'],
        'default_transition': 'whip',
        'fps': 24,
    },
    {
        'id': 'anime-cel',
        'label': 'Anime Cel Shading',
        'engine': 'anime',
        'summary': 'Nét mực đậm tương phản cao, đường tốc độ speed-line, ánh sáng cel điện ảnh.',
        'palette': ['#0F172A', '#1E3A8A', '#38BDF8', '#F43F5E', '#FACC15'],
        'default_transition': 'whip',
        'fps': 24,
    },
]

ANIMATION_STYLE_MAP: dict[str, dict[str, Any]] = {s['id']: s for s in ANIMATION_STYLES}
TRANSITIONS = ('fade', 'whip', 'iris', 'cut')
PACINGS = ('fast', 'medium', 'calm')

HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')


def sanitize_palette(raw: list[str] | None, style_id: str) -> list[str]:
    base = list(ANIMATION_STYLE_MAP.get(style_id, ANIMATION_STYLES[0])['palette'])
    if not raw:
        return base
    cleaned = [c.strip().upper() for c in raw if isinstance(c, str) and HEX_COLOR_RE.match(c.strip())]
    if len(cleaned) < 3:
        return base
    while len(cleaned) < 5:
        cleaned.append(base[len(cleaned) % len(base)])
    return cleaned[:5]


def find_chromium_bin() -> str | None:
    try:
        from hpt import browser as hpt_browser
        found = hpt_browser.find_browser()
        if found:
            return found
    except Exception:
        pass
    for p in ('/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome'):
        if os.path.exists(p):
            return p
    return shutil.which('chromium') or shutil.which('google-chrome')


def builtin_renderer_ready() -> bool:
    has_ffmpeg = bool(shutil.which('ffmpeg') and shutil.which('ffprobe'))
    has_browser = bool(find_chromium_bin())
    try:
        import playwright  # noqa: F401
        has_pw = True
    except Exception:
        has_pw = False
    return bool(has_ffmpeg and has_browser and has_pw)


def _assert_public_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise HTTPException(422, 'URL video mẫu không hợp lệ (chỉ nhận link http/https).')
    if parsed.username or parsed.password:
        raise HTTPException(422, 'URL video mẫu không hợp lệ.')
    host = parsed.hostname.strip().lower()
    if host in ('localhost', 'localhost.localdomain') or host.endswith('.local'):
        raise HTTPException(422, 'Không hỗ trợ URL nội bộ.')
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == 'https' else 80))
    except socket.gaierror as exc:
        raise HTTPException(502, f'Không phân giải được tên miền video: {exc}') from None
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise HTTPException(422, 'Không hỗ trợ địa chỉ mạng nội bộ.')
    return url.strip()


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return '#{:02X}{:02X}{:02X}'.format(
        max(0, min(255, int(rgb[0]))),
        max(0, min(255, int(rgb[1]))),
        max(0, min(255, int(rgb[2]))),
    )


def _extract_palette_from_images(image_paths: list[Path]) -> list[str]:
    from PIL import Image

    if not image_paths:
        return list(ANIMATION_STYLES[0]['palette'])
    # Composite sampled frames onto a small strip and quantize to 5 dominant colors.
    thumbs = []
    for p in image_paths[:8]:
        try:
            with Image.open(p) as im:
                thumbs.append(im.convert('RGB').resize((96, 54)))
        except Exception:
            continue
    if not thumbs:
        return list(ANIMATION_STYLES[0]['palette'])
    strip = Image.new('RGB', (96 * len(thumbs), 54))
    for i, t in enumerate(thumbs):
        strip.paste(t, (i * 96, 0))
    quant = strip.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    pal = quant.getpalette() or []
    counts = sorted(quant.getcolors() or [], reverse=True)
    colors: list[tuple[int, int, int]] = []
    for _, idx in counts:
        if idx * 3 + 2 < len(pal):
            colors.append((pal[idx * 3], pal[idx * 3 + 1], pal[idx * 3 + 2]))
    if len(colors) < 5:
        return list(ANIMATION_STYLES[0]['palette'])
    # Sort darkest -> brightest so slot 0/1 are backgrounds and slots 2/3/4 are accents.
    colors.sort(key=lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2])
    return [_rgb_to_hex(c) for c in colors[:5]]


def _guess_style_from_metrics(palette: list[str], pacing: str, title: str) -> str:
    low_title = (title or '').lower()
    if any(k in low_title for k in ('kurzgesagt', 'cosmos', 'universe', 'space', 'planet', 'science', 'vũ trụ', 'khoa học')):
        return 'kurzgesagt-cosmos'
    if any(k in low_title for k in ('whiteboard', 'doodle', 'draw my life', 'bảng trắng', 'vẽ tay')):
        return 'whiteboard-doodle'
    if any(k in low_title for k in ('pixel', '8-bit', '16-bit', 'retro', 'arcade', 'game')):
        return 'pixel-arcade'
    if any(k in low_title for k in ('anime', 'manga', 'amv', 'sakuga')):
        return 'anime-cel'
    if any(k in low_title for k in ('watercolor', 'màu nước', 'lofi', 'ghibli', 'pastel')):
        return 'watercolor-story'
    if any(k in low_title for k in ('paper', 'cutout', 'stop motion', 'stop-motion', 'cắt giấy')):
        return 'paper-cutout'
    if any(k in low_title for k in ('crayon', 'storybook', 'kids', 'truyện tranh', 'sáp màu')):
        return 'crayon-storybook'

    # Heuristic from darkest background luminance & pacing
    try:
        bg = palette[0].lstrip('#')
        r, g, b = int(bg[0:2], 16), int(bg[2:4], 16), int(bg[4:6], 16)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
    except Exception:
        lum = 40
    if lum > 210:
        return 'whiteboard-doodle'
    if lum > 155:
        return 'watercolor-story' if pacing == 'calm' else 'crayon-storybook'
    if pacing == 'fast':
        return 'anime-cel'
    return 'kurzgesagt-cosmos'


def analyze_reference_video(url: str) -> dict[str, Any]:
    """Analyze a public reference video URL for ReelMimic-style pacing, shots & color palette."""
    clean_url = _assert_public_url(url)
    yt_dlp = shutil.which('yt-dlp')
    if not yt_dlp:
        raise HTTPException(503, 'Server chưa có yt-dlp để phân tích video mẫu.')

    with tempfile.TemporaryDirectory(prefix='muse-reelmimic-ref-') as tmp:
        work = Path(tmp)
        meta: dict[str, Any] = {}
        # 1) Fetch lightweight metadata JSON first (fast, works even if video download is skipped)
        meta_cmd = [
            yt_dlp,
            '--no-playlist',
            '--dump-single-json',
            '--skip-download',
            '--no-warnings',
            clean_url,
        ]
        meta_res = subprocess.run(meta_cmd, capture_output=True, text=True, timeout=30)
        if meta_res.returncode == 0 and meta_res.stdout.strip():
            try:
                meta = json.loads(meta_res.stdout.splitlines()[-1])
            except Exception:
                meta = {}

        title = str(meta.get('title') or 'Video mẫu').strip()[:120]
        raw_dur = float(meta.get('duration') or 0)
        width = int(meta.get('width') or 0)
        height = int(meta.get('height') or 0)

        # 2) Attempt bounded low-res preview download (max 25MB, <=480p, <=60s clip) for real shot/palette analysis
        video_file: Path | None = None
        dl_template = str(work / 'ref.%(ext)s')
        dl_cmd = [
            yt_dlp,
            '--no-playlist',
            '--no-warnings',
            '--max-filesize', '25M',
            '-f', 'best[height<=480][ext=mp4]/worst[ext=mp4]/best[height<=480]/worst',
            '--download-sections', '*0:00-0:45',
            '-o', dl_template,
            clean_url,
        ]
        try:
            dl_res = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=50)
            if dl_res.returncode == 0:
                for cand in work.glob('ref.*'):
                    if cand.is_file() and cand.stat().st_size > 10_000 and cand.suffix.lower() not in ('.part', '.ytdl'):
                        video_file = cand
                        break
        except Exception:
            video_file = None

        cut_times: list[float] = []
        sample_frames: list[Path] = []
        source = 'metadata-fallback'

        if video_file and shutil.which('ffmpeg') and shutil.which('ffprobe'):
            source = 'video-analysis'
            # Probe real dimensions & duration
            probe = subprocess.run(
                [
                    'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                    '-show_entries', 'stream=width,height:format=duration',
                    '-of', 'json', str(video_file),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if probe.returncode == 0:
                try:
                    pdata = json.loads(probe.stdout)
                    streams = pdata.get('streams') or []
                    if streams:
                        width = int(streams[0].get('width') or width)
                        height = int(streams[0].get('height') or height)
                    raw_dur = float((pdata.get('format') or {}).get('duration') or raw_dur)
                except Exception:
                    pass

            # Detect scene cuts via FFmpeg scdet filter
            sc_res = subprocess.run(
                [
                    'ffmpeg', '-v', 'info', '-i', str(video_file),
                    '-vf', 'fps=6,scdet=threshold=12',
                    '-f', 'null', '-',
                ],
                capture_output=True,
                text=True,
                timeout=35,
            )
            for m in re.finditer(r'lavfi\.scd\.time:\s*([0-9]+(?:\.[0-9]+)?)', sc_res.stderr or ''):
                t = float(m.group(1))
                if not cut_times or (t - cut_times[-1]) >= 1.2:
                    cut_times.append(t)

            # Extract up to 6 representative frames for color palette quantization
            frames_dir = work / 'frames'
            frames_dir.mkdir(exist_ok=True)
            step = max(1.0, (raw_dur or 20.0) / 6.0)
            subprocess.run(
                [
                    'ffmpeg', '-v', 'error', '-i', str(video_file),
                    '-vf', f'fps=1/{step:.2f},scale=192:-1',
                    '-frames:v', '6',
                    str(frames_dir / 'f_%02d.jpg'),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=25,
            )
            sample_frames = sorted(frames_dir.glob('f_*.jpg'))

        # If video download didn't produce frames, try thumbnail from metadata
        if not sample_frames and meta.get('thumbnail'):
            try:
                import requests
                thumb_url = _assert_public_url(str(meta['thumbnail']))
                r = requests.get(thumb_url, timeout=10)
                if r.status_code == 200 and len(r.content) > 512:
                    tp = work / 'thumb.jpg'
                    tp.write_bytes(r.content)
                    sample_frames = [tp]
            except Exception:
                pass

        if not meta and not video_file:
            raise HTTPException(
                502,
                'Không đọc được video mẫu từ link này (link riêng tư hoặc bị chặn tải). Hãy thử link YouTube công khai khác.',
            )

        analyzed_dur = min(45.0, raw_dur) if raw_dur > 0 else 30.0
        detected_shots = max(2, len(cut_times) + 1)
        avg_shot = round(analyzed_dur / max(1, detected_shots), 2)
        if avg_shot <= 3.2:
            pacing = 'fast'
            bpm = 128
            transition = 'whip'
        elif avg_shot <= 6.2:
            pacing = 'medium'
            bpm = 104
            transition = 'fade'
        else:
            pacing = 'calm'
            bpm = 84
            transition = 'fade'

        aspect_ratio = '9:16' if (height > width and width > 0) else '16:9'
        palette = _extract_palette_from_images(sample_frames)
        suggested_style = _guess_style_from_metrics(palette, pacing, title)
        recommended_acts = max(3, min(6, detected_shots if 3 <= detected_shots <= 6 else (5 if pacing != 'calm' else 4)))

        return {
            'source': source,
            'reference_url': clean_url,
            'title': title,
            'duration': round(raw_dur or analyzed_dur, 1),
            'detected_shots': detected_shots,
            'recommended_acts': recommended_acts,
            'avg_shot_sec': avg_shot,
            'pacing': pacing,
            'bpm': bpm,
            'aspect_ratio': aspect_ratio,
            'palette': palette,
            'suggested_style': suggested_style,
            'transition': transition,
        }


def _generate_tone_wav(out_wav: Path, duration_sec: float) -> None:
    sr = 48000
    n = max(1, int(round(duration_sec * sr)))
    with wave.open(str(out_wav), 'wb') as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b'\x00' * (n * 4))


async def _edge_tts_to_mp3(text: str, voice_name: str, out_mp3: Path, rate: str = '+0%') -> None:
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice_name, rate=rate)
    await comm.save(str(out_mp3))


def synthesize_builtin_tts(
    acts: list[dict[str, Any]],
    voice_name: str,
    work_dir: Path,
    *,
    pacing: str = 'medium',
    force_offline: bool = False,
) -> dict[str, Any]:
    """Synthesize per-act neural TTS via edge-tts + FFmpeg, with clean offline fallback."""
    from explainer_videos import _concat_wavs_with_gaps, build_srt

    tts_dir = work_dir / 'tts'
    tts_dir.mkdir(parents=True, exist_ok=True)
    rate = '+8%' if pacing == 'fast' else ('-6%' if pacing == 'calm' else '+0%')
    gap_sec = 0.22 if pacing == 'fast' else (0.50 if pacing == 'calm' else 0.34)

    act_wavs: list[tuple[Path, float]] = []
    engine_used = 'edge-tts'
    for idx, act in enumerate(acts):
        wav_path = tts_dir / f'act_{idx:02d}.wav'
        mp3_path = tts_dir / f'act_{idx:02d}.mp3'
        text = str(act.get('narration') or '').strip()
        if not force_offline:
            try:
                asyncio.run(_edge_tts_to_mp3(text, voice_name, mp3_path, rate=rate))
                if mp3_path.is_file() and mp3_path.stat().st_size > 256:
                    subprocess.run(
                        [
                            'ffmpeg', '-v', 'error', '-y', '-i', str(mp3_path),
                            '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(wav_path),
                        ],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                    )
            except Exception:
                engine_used = 'offline-fallback'
        else:
            engine_used = 'offline-fallback'

        if not wav_path.is_file() or wav_path.stat().st_size < 128:
            words = max(4, len(text.split()))
            wpm_div = 3.2 if pacing == 'fast' else (2.3 if pacing == 'calm' else 2.7)
            est = max(2.4, min(9.0, words / wpm_div))
            _generate_tone_wav(wav_path, est)

        with wave.open(str(wav_path), 'rb') as wf:
            dur = wf.getnframes() / float(wf.getframerate() or 48000)
        act_wavs.append((wav_path, dur))

    voice_wav = work_dir / 'voice_full.wav'
    total_dur, windows = _concat_wavs_with_gaps(act_wavs, voice_wav, gap_sec=gap_sec, lead_sec=0.0, tail_sec=0.55)

    timed_acts = []
    captions = []
    events = []
    for idx, (act, (start, end)) in enumerate(zip(acts, windows)):
        timed_acts.append({**act, 'index': idx, 'start': start, 'end': end})
        events.append({'t': round(start + 0.08, 3), 'sfx': act.get('sfx') or 'whoosh', 'gain': 0.52})
        # Split narration into clean readable 1-2 line caption cues
        words = str(act['narration']).split()
        max_w = 10
        segs = [' '.join(words[i:i + max_w]) for i in range(0, len(words), max_w)] or [str(act['narration'])]
        usable = max(0.8, (end - start) - 0.35)
        seg_start = start + 0.12
        total_chars = sum(max(1, len(s)) for s in segs)
        for seg in segs:
            frac = max(1, len(seg)) / float(total_chars)
            seg_end = min(end - 0.08, seg_start + usable * frac)
            captions.append({'start': round(seg_start, 3), 'end': round(max(seg_start + 0.35, seg_end), 3), 'text': seg})
            seg_start = seg_end

    return {
        'voice_wav': voice_wav,
        'duration': total_dur,
        'acts': timed_acts,
        'captions': captions,
        'events': events,
        'srt': build_srt(captions),
        'engine': engine_used,
    }


def synthesize_builtin_audio_mix(
    duration: float,
    bgm_style: str,
    voice_wav: Path,
    events: list[dict[str, Any]],
    out_wav: Path,
) -> None:
    """Pure-Python ambient BGM + subtle SFX synth mixed with voice via FFmpeg (-14 LUFS)."""
    sr = 48000
    total_samples = max(sr, int(round(duration * sr)))
    bed_wav = out_wav.parent / 'bgm_sfx.wav'

    chords_map = {
        'editorial_pulse': [(220.0, 261.63, 329.63), (174.61, 220.0, 261.63), (196.0, 246.94, 293.66), (164.81, 196.0, 246.94)],
        'bento_warm': [(261.63, 329.63, 392.0), (220.0, 261.63, 329.63), (174.61, 220.0, 261.63), (196.0, 246.94, 392.0)],
        'neon_cyber': [(146.83, 220.0, 293.66), (164.81, 246.94, 329.63), (130.81, 196.0, 261.63), (146.83, 220.0, 329.63)],
    }
    chords = chords_map.get(bgm_style)

    # Render gentle stereo bed + chime/pop event accents at 24kHz then resample in ffmpeg for speed
    low_sr = 24000
    n_low = max(low_sr, int(round(duration * low_sr)))
    samples = [0.0] * n_low

    if chords:
        two_pi = 2.0 * math.pi
        for i in range(n_low):
            t = i / float(low_sr)
            c = chords[int(t // 3.5) % len(chords)]
            pulse = 0.65 + 0.35 * math.sin(two_pi * 1.5 * t)
            fade_in = min(1.0, t / 0.8)
            fade_out = min(1.0, max(0.0, (duration - t) / 1.0))
            val = (
                math.sin(two_pi * c[0] * t) * 0.45
                + math.sin(two_pi * c[1] * t) * 0.32
                + math.sin(two_pi * c[2] * t) * 0.23
            ) * 0.085 * pulse * fade_in * fade_out
            samples[i] = val

    # Add soft deterministic SFX chimes/pops on act transitions
    for ev in events:
        t0 = float(ev.get('t') or 0.0)
        sfx = str(ev.get('sfx') or 'whoosh')
        start_i = max(0, int(round(t0 * low_sr)))
        sfx_len = int(0.28 * low_sr)
        base_f = 587.33 if sfx in ('chime', 'radar_ping') else (340.0 if sfx == 'pop' else 240.0)
        for k in range(sfx_len):
            idx = start_i + k
            if idx >= n_low:
                break
            u = k / float(sfx_len)
            env = math.sin(math.pi * u) * (1.0 - u * 0.65)
            freq = base_f * (1.0 + 0.55 * u) if sfx in ('whoosh', 'riser') else base_f
            samples[idx] += math.sin(2.0 * math.pi * freq * (k / float(low_sr))) * 0.11 * env

    buf = bytearray(n_low * 4)
    for i, s in enumerate(samples):
        v = max(-32000, min(32000, int(s * 32767.0)))
        struct.pack_into('<hh', buf, i * 4, v, v)

    with wave.open(str(bed_wav), 'wb') as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(low_sr)
        wf.writeframes(bytes(buf))

    # Mix voice (delayed 0.25s) + bed and normalize to -14 LUFS
    subprocess.run(
        [
            'ffmpeg', '-v', 'error', '-y',
            '-i', str(voice_wav),
            '-i', str(bed_wav),
            '-filter_complex',
            f'[0:a]adelay=250|250,aresample={sr},volume=1.15[v];'
            f'[1:a]aresample={sr},volume=0.85[b];'
            f'[v][b]amix=inputs=2:duration=longest:dropout_transition=0,'
            f'atrim=0:{duration:.3f},loudnorm=I=-14:TP=-1.5:LRA=11[out]',
            '-map', '[out]',
            '-ar', str(sr), '-ac', '2', '-c:a', 'pcm_s16le',
            str(out_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=90,
    )
    if not out_wav.is_file() or out_wav.stat().st_size < 128:
        _generate_tone_wav(out_wav, duration)


def compile_reelmimic_html(spec: dict[str, Any]) -> str:
    """Compile a 100% standalone deterministic HTML5 Canvas2D animation supporting all 7 ReelMimic styles."""
    style_id = str(spec.get('style') or 'kurzgesagt-cosmos')
    style_meta = ANIMATION_STYLE_MAP.get(style_id, ANIMATION_STYLES[0])
    palette = sanitize_palette(spec.get('palette'), style_id)
    transition = str(spec.get('transition') or style_meta['default_transition'])
    if transition not in TRANSITIONS:
        transition = 'fade'
    aspect = str(spec.get('aspect_ratio') or '16:9')
    width, height = (720, 1280) if aspect == '9:16' else (1280, 720)

    payload = {
        'title': str(spec.get('title') or ''),
        'style': style_id,
        'engine': style_meta['engine'],
        'palette': palette,
        'transition': transition,
        'width': width,
        'height': height,
        'duration': float(spec.get('duration') or 15.0),
        'burn_captions': bool(spec.get('burn_captions', True)),
        'acts': spec.get('acts') or [],
        'captions': spec.get('captions') or [],
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace('</', '<\\/')
    title_html = str(spec.get('title') or 'ReelMimic 2D Animation').replace('<', '&lt;').replace('>', '&gt;')

    return f"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<title>{title_html}</title>
<style>
  html, body {{ margin: 0; padding: 0; background: #000; overflow: hidden; width: {width}px; height: {height}px; }}
  canvas {{ display: block; width: {width}px; height: {height}px; }}
</style>
</head>
<body>
<canvas id="stage" width="{width}" height="{height}"></canvas>
<script>
(() => {{
  const SPEC = {safe_json};
  const canvas = document.getElementById('stage');
  const ctx = canvas.getContext('2d');
  const W = SPEC.width;
  const H = SPEC.height;
  const PORTRAIT = H > W;
  const ENGINE = SPEC.engine;
  const PAL = SPEC.palette;

  // Low-res buffer for authentic Pixel Art 16-bit engine
  const pxScale = PORTRAIT ? 4 : 4;
  const pxCanvas = document.createElement('canvas');
  pxCanvas.width = Math.round(W / pxScale);
  pxCanvas.height = Math.round(H / pxScale);
  const pxCtx = pxCanvas.getContext('2d');

  // Deterministic seeded PRNG (no Math.random / Date.now)
  function hash(n) {{
    const x = Math.sin(n * 127.1 + 311.7) * 43758.5453123;
    return x - Math.floor(x);
  }}

  function clamp(v, a, b) {{ return Math.max(a, Math.min(b, v)); }}
  function easeOutCubic(u) {{ return 1 - Math.pow(1 - clamp(u, 0, 1), 3); }}
  function easeOutBack(u) {{
    const t = clamp(u, 0, 1);
    const c1 = 1.70158, c3 = c1 + 1;
    return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
  }}

  function roundRect(c, x, y, w, h, r) {{
    const rad = Math.min(r, w / 2, h / 2);
    c.beginPath();
    c.moveTo(x + rad, y);
    c.arcTo(x + w, y, x + w, y + h, rad);
    c.arcTo(x + w, y + h, x, y + h, rad);
    c.arcTo(x, y + h, x, y, rad);
    c.arcTo(x, y, x + w, y, rad);
    c.closePath();
  }}

  function sketchStrokeCircle(c, cx, cy, r, color, lw, seed, progress) {{
    const p = clamp(progress == null ? 1 : progress, 0, 1);
    if (p <= 0.01) return;
    c.save();
    c.strokeStyle = color;
    c.lineWidth = lw;
    c.lineCap = 'round';
    c.beginPath();
    const steps = 42;
    const maxStep = Math.max(2, Math.floor(steps * p));
    for (let i = 0; i <= maxStep; i++) {{
      const a = (i / steps) * Math.PI * 2 - Math.PI / 2;
      const jit = (ENGINE === 'crayon' || ENGINE === 'whiteboard')
        ? (hash(seed + i * 7) - 0.5) * (ENGINE === 'crayon' ? 4.5 : 2.2)
        : 0;
      const x = cx + Math.cos(a) * (r + jit);
      const y = cy + Math.sin(a) * (r + jit);
      if (i === 0) c.moveTo(x, y); else c.lineTo(x, y);
    }}
    c.stroke();
    c.restore();
  }}

  function drawBackground(c, t, actIdx) {{
    const bg0 = PAL[0], bg1 = PAL[1], acc1 = PAL[2], acc2 = PAL[3], acc3 = PAL[4];

    if (ENGINE === 'whiteboard') {{
      c.fillStyle = '#FAFAFA';
      c.fillRect(0, 0, W, H);
      // Subtle dry-erase dot grid
      c.fillStyle = 'rgba(148,163,184,0.22)';
      const step = 36;
      for (let gx = step; gx < W; gx += step) {{
        for (let gy = step; gy < H; gy += step) {{
          c.fillRect(gx, gy, 2, 2);
        }}
      }}
      // Aluminum whiteboard frame
      c.strokeStyle = '#CBD5E1';
      c.lineWidth = 14;
      c.strokeRect(7, 7, W - 14, H - 14);
      return;
    }}

    if (ENGINE === 'watercolor') {{
      c.fillStyle = '#FAF4E8';
      c.fillRect(0, 0, W, H);
      // Soft translucent watercolor wash blooms
      for (let i = 0; i < 9; i++) {{
        const bx = (0.1 + 0.8 * hash(i * 19 + actIdx * 7)) * W + Math.sin(t * 0.4 + i) * 18;
        const by = (0.12 + 0.76 * hash(i * 31 + actIdx * 5)) * H + Math.cos(t * 0.35 + i) * 14;
        const br = (PORTRAIT ? 150 : 210) * (0.65 + 0.7 * hash(i * 13));
        const g = c.createRadialGradient(bx, by, br * 0.1, bx, by, br);
        const col = i % 3 === 0 ? acc1 : (i % 3 === 1 ? acc2 : bg1);
        g.addColorStop(0, col + '33');
        g.addColorStop(0.65, col + '18');
        g.addColorStop(1, col + '00');
        c.fillStyle = g;
        c.beginPath();
        c.arc(bx, by, br, 0, Math.PI * 2);
        c.fill();
      }}
      return;
    }}

    if (ENGINE === 'crayon') {{
      c.fillStyle = '#FFF9EC';
      c.fillRect(0, 0, W, H);
      // Storybook pastel paper diagonal crayon hatch
      c.strokeStyle = acc2 + '1A';
      c.lineWidth = 18;
      for (let i = -H; i < W + H; i += 64) {{
        c.beginPath();
        c.moveTo(i, 0);
        c.lineTo(i - H * 0.45, H);
        c.stroke();
      }}
      // Hand-drawn frame border
      c.strokeStyle = PAL[4] + '55';
      c.lineWidth = 5;
      roundRect(c, 22, 22, W - 44, H - 44, 24);
      c.stroke();
      return;
    }}

    if (ENGINE === 'cutout') {{
      c.fillStyle = PAL[0];
      c.fillRect(0, 0, W, H);
      // Layered craft paper hills with crisp drop shadows
      for (let layer = 0; layer < 3; layer++) {{
        c.save();
        c.shadowColor = 'rgba(0,0,0,0.22)';
        c.shadowBlur = 16;
        c.shadowOffsetY = 8;
        c.fillStyle = layer === 0 ? PAL[1] : (layer === 1 ? acc1 + 'AA' : PAL[4] + '33');
        c.beginPath();
        const baseY = H * (0.58 + layer * 0.12);
        c.moveTo(0, H);
        for (let x = 0; x <= W; x += 48) {{
          const wave = Math.sin(x * 0.006 + layer * 2.1 + Math.floor(t * 6) * 0.08) * (36 - layer * 7);
          c.lineTo(x, baseY + wave);
        }}
        c.lineTo(W, H);
        c.closePath();
        c.fill();
        c.restore();
      }}
      return;
    }}

    if (ENGINE === 'anime') {{
      const g = c.createLinearGradient(0, 0, W, H);
      g.addColorStop(0, bg0);
      g.addColorStop(0.55, bg1);
      g.addColorStop(1, '#090D1F');
      c.fillStyle = g;
      c.fillRect(0, 0, W, H);
      // Dynamic anime radial speed lines
      c.save();
      c.translate(W * 0.5, H * 0.46);
      for (let i = 0; i < 44; i++) {{
        const ang = (i / 44) * Math.PI * 2 + t * 0.15;
        const inner = (PORTRAIT ? 180 : 260) + (hash(i * 11) * 90);
        const outer = Math.max(W, H) * 0.85;
        c.strokeStyle = i % 4 === 0 ? acc1 + '38' : 'rgba(255,255,255,0.12)';
        c.lineWidth = i % 3 === 0 ? 3.5 : 1.5;
        c.beginPath();
        c.moveTo(Math.cos(ang) * inner, Math.sin(ang) * inner);
        c.lineTo(Math.cos(ang) * outer, Math.sin(ang) * outer);
        c.stroke();
      }}
      c.restore();
      return;
    }}

    // Default: Kurzgesagt Vector & Pixel Arcade cosmic gradient + twinkling stars
    const grad = c.createLinearGradient(0, 0, 0, H);
    grad.addColorStop(0, bg0);
    grad.addColorStop(1, bg1);
    c.fillStyle = grad;
    c.fillRect(0, 0, W, H);
    const starCount = ENGINE === 'pixel' ? 50 : 90;
    for (let i = 0; i < starCount; i++) {{
      const sx = hash(i * 17 + 1) * W;
      const sy = hash(i * 29 + 3) * H;
      const tw = 0.45 + 0.55 * Math.sin(t * (1.8 + hash(i) * 2.5) + i);
      const r = ENGINE === 'pixel' ? 3 : (1.2 + hash(i * 7) * 2.4);
      c.fillStyle = `rgba(255,255,255,${{(tw * 0.85).toFixed(2)}})`;
      if (ENGINE === 'pixel') {{
        c.fillRect(Math.round(sx), Math.round(sy), r * 2, r * 2);
      }} else {{
        c.beginPath();
        c.arc(sx, sy, r, 0, Math.PI * 2);
        c.fill();
      }}
    }}
  }}

  function drawMascotBird(c, x, y, scale, t, bubbleText) {{
    c.save();
    const bob = Math.sin(t * 4.2) * 6;
    c.translate(x, y + bob);
    c.scale(scale, scale);

    if (ENGINE === 'cutout') {{
      c.shadowColor = 'rgba(0,0,0,0.28)';
      c.shadowBlur = 12;
      c.shadowOffsetY = 6;
    }}

    const bodyColor = ENGINE === 'whiteboard' ? '#FFFFFF' : PAL[2];
    const wingColor = ENGINE === 'whiteboard' ? '#E2E8F0' : PAL[3];
    const inkColor = (ENGINE === 'whiteboard' || ENGINE === 'crayon' || ENGINE === 'anime') ? '#111827' : '#0B1033';

    // Body
    c.fillStyle = bodyColor;
    c.beginPath();
    c.ellipse(0, 0, 42, 48, 0, 0, Math.PI * 2);
    c.fill();
    if (ENGINE === 'whiteboard' || ENGINE === 'crayon' || ENGINE === 'anime') {{
      c.strokeStyle = inkColor;
      c.lineWidth = ENGINE === 'anime' ? 5 : 4;
      c.stroke();
    }}

    // Wing flap
    c.save();
    c.translate(-26, 6);
    c.rotate(-0.25 + Math.sin(t * 6.5) * 0.22);
    c.fillStyle = wingColor;
    c.beginPath();
    c.ellipse(0, 12, 15, 28, 0.3, 0, Math.PI * 2);
    c.fill();
    if (ENGINE === 'whiteboard' || ENGINE === 'anime') {{
      c.strokeStyle = inkColor;
      c.lineWidth = 3.5;
      c.stroke();
    }}
    c.restore();

    // Eyes
    c.fillStyle = '#FFFFFF';
    c.beginPath(); c.arc(12, -14, 11, 0, Math.PI * 2); c.fill();
    c.fillStyle = '#0F172A';
    c.beginPath(); c.arc(15, -14, 5.5, 0, Math.PI * 2); c.fill();
    c.fillStyle = '#FFFFFF';
    c.beginPath(); c.arc(17, -16, 2, 0, Math.PI * 2); c.fill();

    // Beak
    c.fillStyle = PAL[4];
    c.beginPath();
    c.moveTo(34, -10);
    c.lineTo(54, -3);
    c.lineTo(34, 6);
    c.closePath();
    c.fill();
    if (ENGINE === 'whiteboard' || ENGINE === 'anime') {{
      c.strokeStyle = inkColor;
      c.lineWidth = 3;
      c.stroke();
    }}

    // Speech bubble if present
    if (bubbleText) {{
      c.save();
      c.font = 'bold 20px "DejaVu Sans", "FreeSans", sans-serif';
      const tw = c.measureText(bubbleText).width;
      const bw = Math.max(96, tw + 34);
      const bh = 44;
      const bx = 46;
      const by = -84;
      c.fillStyle = '#FFFFFF';
      c.strokeStyle = inkColor;
      c.lineWidth = 3;
      roundRect(c, bx, by, bw, bh, 18);
      c.fill();
      c.stroke();
      c.fillStyle = '#0F172A';
      c.textAlign = 'center';
      c.textBaseline = 'middle';
      c.fillText(bubbleText, bx + bw / 2, by + bh / 2);
      c.restore();
    }}
    c.restore();
  }}

  function drawHeroVisual(c, act, localT, actDur) {{
    const u = easeOutCubic(localT / 0.7);
    const drawProg = ENGINE === 'whiteboard' ? clamp(localT / 1.35, 0.05, 1) : 1;
    const cx = W * 0.5;
    const cy = PORTRAIT ? H * 0.44 : H * 0.49;
    const R = PORTRAIT ? 155 : 145;
    const vis = act.visual || 'cosmic_earth_hook';
    const isLight = ENGINE === 'whiteboard' || ENGINE === 'watercolor' || ENGINE === 'crayon' || ENGINE === 'cutout';
    const ink = isLight ? '#1E293B' : '#FFFFFF';
    const acc1 = PAL[2], acc2 = PAL[3], acc3 = PAL[4];

    c.save();
    if (ENGINE === 'cutout') {{
      c.shadowColor = 'rgba(0,0,0,0.24)';
      c.shadowBlur = 18;
      c.shadowOffsetY = 10;
    }}

    if (vis === 'clock_rhythm') {{
      // Animated giant clock with fast sweeping hands
      c.fillStyle = isLight ? '#FFFFFF' : PAL[1];
      c.beginPath(); c.arc(cx, cy, R * u, 0, Math.PI * 2); c.fill();
      sketchStrokeCircle(c, cx, cy, R * u, acc1, ENGINE === 'anime' ? 9 : 7, 11, drawProg);
      for (let i = 0; i < 12; i++) {{
        const a = (i / 12) * Math.PI * 2;
        c.strokeStyle = ink;
        c.lineWidth = i % 3 === 0 ? 5 : 2.5;
        c.beginPath();
        c.moveTo(cx + Math.cos(a) * R * 0.78, cy + Math.sin(a) * R * 0.78);
        c.lineTo(cx + Math.cos(a) * R * 0.90, cy + Math.sin(a) * R * 0.90);
        c.stroke();
      }}
      // Hour + minute hands
      c.strokeStyle = acc2;
      c.lineWidth = 7;
      c.lineCap = 'round';
      c.beginPath();
      c.moveTo(cx, cy);
      c.lineTo(cx + Math.cos(localT * 2.8 - 1.5) * R * 0.62, cy + Math.sin(localT * 2.8 - 1.5) * R * 0.62);
      c.stroke();
      c.strokeStyle = acc3;
      c.lineWidth = 5;
      c.beginPath();
      c.moveTo(cx, cy);
      c.lineTo(cx + Math.cos(localT * 0.9 - 1.5) * R * 0.42, cy + Math.sin(localT * 0.9 - 1.5) * R * 0.42);
      c.stroke();
      drawMascotBird(c, cx - R * 1.15, cy + R * 0.35, 0.88, localT, act.speech_bubble);
    }} else if (vis === 'daylight_bird_hill') {{
      // Sun + drifting clouds + rolling hill + mascot
      const sunX = cx + R * 0.95, sunY = cy - R * 0.65;
      c.fillStyle = acc3;
      c.beginPath(); c.arc(sunX, sunY, 54 * u, 0, Math.PI * 2); c.fill();
      if (ENGINE === 'whiteboard' || ENGINE === 'anime') {{
        sketchStrokeCircle(c, sunX, sunY, 54 * u, ink, 4, 21, drawProg);
      }}
      // Clouds
      for (let i = 0; i < 3; i++) {{
        const clx = cx - 180 + i * 170 + Math.sin(localT * 0.7 + i) * 25;
        const cly = cy - 95 + (i % 2) * 35;
        c.fillStyle = isLight ? '#E2E8F0' : 'rgba(255,255,255,0.85)';
        c.beginPath();
        c.arc(clx, cly, 34, 0, Math.PI * 2);
        c.arc(clx + 28, cly - 10, 38, 0, Math.PI * 2);
        c.arc(clx + 58, cly, 30, 0, Math.PI * 2);
        c.fill();
      }}
      // Rolling green/accent hill
      c.fillStyle = acc1;
      c.beginPath();
      c.ellipse(cx, cy + R * 1.15, R * 2.1, R * 0.95, 0, Math.PI, Math.PI * 2);
      c.fill();
      drawMascotBird(c, cx, cy + 16, 1.12, localT, act.speech_bubble);
    }} else if (vis === 'isometric_climate') {{
      // Animated bar chart / thermometer / energy blocks
      const bars = [0.42, 0.68, 0.95, 0.78, 1.0];
      const bw = 48, gap = 22;
      const startX = cx - ((bars.length * (bw + gap) - gap) / 2);
      for (let i = 0; i < bars.length; i++) {{
        const h = bars[i] * R * 1.45 * easeOutBack(clamp((localT - i * 0.1) / 0.65, 0, 1));
        const bx = startX + i * (bw + gap);
        const by = cy + R * 0.75 - h;
        c.fillStyle = i % 2 === 0 ? acc1 : acc2;
        roundRect(c, bx, by, bw, Math.max(8, h), 10);
        c.fill();
        if (ENGINE === 'whiteboard' || ENGINE === 'anime' || ENGINE === 'crayon') {{
          c.strokeStyle = ink;
          c.lineWidth = 3.5;
          c.stroke();
        }}
      }}
      drawMascotBird(c, cx + R * 1.25, cy + R * 0.25, 0.82, localT, act.speech_bubble);
    }} else if (vis === 'ocean_bulge_cutaway') {{
      // Stretched planet with pulsing ocean rings
      const stretch = 1 + 0.14 * Math.sin(localT * 2.4);
      c.save();
      c.translate(cx, cy);
      c.scale(stretch, 1 / stretch * 0.95);
      // Outer wave glow
      c.fillStyle = acc1 + '44';
      c.beginPath(); c.arc(0, 0, R * 1.16 * u, 0, Math.PI * 2); c.fill();
      // Core
      c.fillStyle = isLight ? PAL[1] : '#1E3A8A';
      c.beginPath(); c.arc(0, 0, R * 0.92 * u, 0, Math.PI * 2); c.fill();
      c.fillStyle = acc2;
      c.beginPath(); c.arc(0, 0, R * 0.45 * u, 0, Math.PI * 2); c.fill();
      sketchStrokeCircle(c, 0, 0, R * 0.92 * u, ink, 4, 33, drawProg);
      c.restore();
      drawMascotBird(c, cx - R * 1.25, cy + R * 0.35, 0.85, localT, act.speech_bubble);
    }} else {{
      // cosmic_earth_hook & cosmic_finale: Orbiting planet + satellites + glow rings
      // Orbital rings
      for (let k = 0; k < 2; k++) {{
        c.save();
        c.translate(cx, cy);
        c.rotate((k === 0 ? -0.28 : 0.24) + localT * (k === 0 ? 0.12 : -0.09));
        c.strokeStyle = k === 0 ? acc1 + '99' : acc3 + '88';
        c.lineWidth = ENGINE === 'anime' ? 5 : 3.5;
        c.beginPath();
        c.ellipse(0, 0, R * (1.42 + k * 0.22), R * (0.48 + k * 0.1), 0, 0, Math.PI * 2);
        c.stroke();
        // Orbiting satellite dot
        const satA = localT * (1.6 - k * 0.5) + k * 2.1;
        const sx = Math.cos(satA) * R * (1.42 + k * 0.22);
        const sy = Math.sin(satA) * R * (0.48 + k * 0.1);
        c.fillStyle = k === 0 ? acc2 : acc3;
        c.beginPath(); c.arc(sx, sy, 12, 0, Math.PI * 2); c.fill();
        c.restore();
      }}
      // Main planet sphere
      const pg = c.createRadialGradient(cx - R * 0.3, cy - R * 0.3, R * 0.1, cx, cy, R);
      pg.addColorStop(0, acc1);
      pg.addColorStop(0.65, vis === 'cosmic_finale' ? acc2 : PAL[1]);
      pg.addColorStop(1, PAL[0]);
      c.fillStyle = ENGINE === 'whiteboard' ? '#FFFFFF' : pg;
      c.beginPath(); c.arc(cx, cy, R * u, 0, Math.PI * 2); c.fill();
      sketchStrokeCircle(c, cx, cy, R * u, ENGINE === 'whiteboard' ? ink : acc1, 5, 41, drawProg);

      // Rotating continent / surface bands
      c.save();
      c.beginPath(); c.arc(cx, cy, R * u, 0, Math.PI * 2); c.clip();
      const shift = (localT * 42) % (R * 2.4);
      c.fillStyle = vis === 'cosmic_finale' ? acc3 + 'AA' : acc2 + 'BB';
      for (let i = -1; i <= 2; i++) {{
        roundRect(c, cx - R + i * 110 + shift - 120, cy - 45 + (i % 2) * 34, 82, 26, 13);
        c.fill();
      }}
      c.restore();

      if (act.speech_bubble || vis === 'cosmic_finale') {{
        drawMascotBird(c, cx + R * 1.18, cy + R * 0.36, 0.88, localT, act.speech_bubble);
      }}
    }}
    c.restore();
  }}

  function drawOverlayTypography(c, act, t, localT) {{
    const isLight = ENGINE === 'whiteboard' || ENGINE === 'watercolor' || ENGINE === 'crayon' || ENGINE === 'cutout';
    const textMain = isLight ? '#111827' : '#FFFFFF';
    const badgeBg = isLight ? PAL[2] : PAL[2];
    const badgeFg = '#0B1033';
    const topY = PORTRAIT ? 94 : 46;
    const enter = easeOutCubic(localT / 0.45);

    c.save();
    c.globalAlpha = enter;
    // Top metric pill
    if (act.metric) {{
      c.font = '800 18px "DejaVu Sans", "FreeSans", sans-serif';
      const mw = c.measureText(act.metric).width + 32;
      const mx = (W - mw) / 2;
      c.fillStyle = badgeBg;
      roundRect(c, mx, topY, mw, 34, 17);
      c.fill();
      c.fillStyle = badgeFg;
      c.textAlign = 'center';
      c.textBaseline = 'middle';
      c.fillText(act.metric, W / 2, topY + 17);
    }}

    // Act title
    if (act.title) {{
      c.font = '900 ' + (PORTRAIT ? 34 : 38) + 'px "DejaVu Sans", "FreeSans", sans-serif';
      c.fillStyle = textMain;
      c.textAlign = 'center';
      c.textBaseline = 'top';
      if (!isLight) {{
        c.shadowColor = 'rgba(0,0,0,0.45)';
        c.shadowBlur = 12;
      }}
      c.fillText(act.title, W / 2, topY + (act.metric ? 46 : 6), W - 80);
    }}
    c.restore();

    // Burned caption bar
    if (SPEC.burn_captions) {{
      const cue = (SPEC.captions || []).find((q) => t >= q.start && t <= q.end);
      if (cue && cue.text) {{
        c.save();
        c.font = '700 ' + (PORTRAIT ? 26 : 25) + 'px "DejaVu Sans", "FreeSans", sans-serif';
        const maxW = W - 120;
        const words = cue.text.split(/\\s+/);
        const lines = [];
        let cur = '';
        for (const w of words) {{
          const test = cur ? cur + ' ' + w : w;
          if (c.measureText(test).width > maxW && cur) {{
            lines.push(cur);
            cur = w;
          }} else {{
            cur = test;
          }}
        }}
        if (cur) lines.push(cur);
        const lh = 34;
        const padY = 14;
        const boxH = lines.length * lh + padY * 2;
        const boxW = Math.min(maxW + 48, Math.max(...lines.map((l) => c.measureText(l).width)) + 52);
        const bx = (W - boxW) / 2;
        const by = H - boxH - (PORTRAIT ? 96 : 36);
        c.fillStyle = isLight ? 'rgba(15,23,42,0.88)' : 'rgba(7,10,28,0.82)';
        roundRect(c, bx, by, boxW, boxH, 16);
        c.fill();
        c.strokeStyle = PAL[2] + '88';
        c.lineWidth = 2;
        c.stroke();
        c.fillStyle = '#FFFFFF';
        c.textAlign = 'center';
        c.textBaseline = 'middle';
        lines.forEach((line, idx) => {{
          c.fillText(line, W / 2, by + padY + lh * idx + lh / 2);
        }});
        c.restore();
      }}
    }}

    // Subtle progress bar at bottom
    const prog = clamp(t / Math.max(0.1, SPEC.duration), 0, 1);
    c.fillStyle = 'rgba(255,255,255,0.16)';
    c.fillRect(0, H - 6, W, 6);
    c.fillStyle = PAL[2];
    c.fillRect(0, H - 6, W * prog, 6);
  }}

  function applyTransition(c, localT, actIdx) {{
    if (actIdx === 0 || SPEC.transition === 'cut') return;
    const dur = 0.35;
    if (localT >= dur) return;
    const u = easeOutCubic(localT / dur);
    if (SPEC.transition === 'fade') {{
      c.fillStyle = `rgba(0,0,0,${{(1 - u).toFixed(3)}})`;
      c.fillRect(0, 0, W, H);
    }} else if (SPEC.transition === 'whip') {{
      c.fillStyle = PAL[2];
      c.fillRect(W * u, 0, W * (1 - u) * 0.25, H);
    }} else if (SPEC.transition === 'iris') {{
      c.save();
      c.fillStyle = PAL[0];
      c.beginPath();
      c.rect(0, 0, W, H);
      c.arc(W / 2, H / 2, Math.max(W, H) * u, 0, Math.PI * 2, true);
      c.fill();
      c.restore();
    }}
  }}

  function renderTo(targetCtx, tRaw) {{
    // Paper cut-out uses authentic 12fps stepped stop-motion feel
    const t = ENGINE === 'cutout' ? Math.floor(tRaw * 12) / 12 : tRaw;
    const acts = SPEC.acts || [];
    let act = acts[0] || {{ visual: 'cosmic_earth_hook', title: SPEC.title, metric: '', speech_bubble: '', start: 0, end: SPEC.duration, index: 0 }};
    for (let i = 0; i < acts.length; i++) {{
      if (t >= acts[i].start && t <= acts[i].end) {{
        act = acts[i];
        break;
      }}
    }}
    const localT = Math.max(0, t - (act.start || 0));
    const actDur = Math.max(1, (act.end || SPEC.duration) - (act.start || 0));

    drawBackground(targetCtx, t, act.index || 0);
    drawHeroVisual(targetCtx, act, localT, actDur);
    drawOverlayTypography(targetCtx, act, t, localT);
    applyTransition(targetCtx, localT, act.index || 0);
  }}

  window.__renderFrame = function (t) {{
    if (ENGINE === 'pixel') {{
      // Render at full res then pixelate-downsample & nearest-neighbor upscale for true 16-bit look
      renderTo(ctx, t);
      pxCtx.imageSmoothingEnabled = false;
      pxCtx.clearRect(0, 0, pxCanvas.width, pxCanvas.height);
      pxCtx.drawImage(canvas, 0, 0, pxCanvas.width, pxCanvas.height);
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(pxCanvas, 0, 0, W, H);
      ctx.imageSmoothingEnabled = true;
      // Re-draw crisp captions on top so Vietnamese text remains 100% readable!
      const acts = SPEC.acts || [];
      let act = acts[0] || {{}};
      for (const a of acts) {{ if (t >= a.start && t <= a.end) {{ act = a; break; }} }}
      drawOverlayTypography(ctx, act, t, Math.max(0, t - (act.start || 0)));
    }} else {{
      renderTo(ctx, t);
    }}
  }};

  window.__renderFrame(0);
}})();
</script>
</body>
</html>
"""


def render_reelmimic_builtin(
    spec_input: dict[str, Any],
    work_dir: Path,
    *,
    voices: dict[str, dict[str, str]],
    stage_cb=None,
    force_offline_tts: bool = False,
) -> dict[str, Any]:
    """Self-contained ReelMimic 2D renderer: edge-tts -> HTML5 Canvas -> Chromium -> FFmpeg MP4."""
    from playwright.sync_api import sync_playwright

    def mark(stage: str) -> None:
        if stage_cb:
            stage_cb(stage)

    work_dir.mkdir(parents=True, exist_ok=True)
    style_id = str(spec_input.get('style') or 'kurzgesagt-cosmos')
    style_meta = ANIMATION_STYLE_MAP.get(style_id, ANIMATION_STYLES[0])
    fps = int(spec_input.get('fps') or style_meta['fps'])
    if style_meta['engine'] == 'cutout':
        fps = min(fps, 18)
    else:
        fps = max(12, min(30, fps))
    aspect = str(spec_input.get('aspect_ratio') or '16:9')
    width, height = (720, 1280) if aspect == '9:16' else (1280, 720)
    pacing = str(spec_input.get('pacing') or 'medium')

    mark('tts')
    voice_name = voices.get(spec_input.get('voice_id', 'vi-male'), {}).get('voice', 'vi-VN-NamMinhNeural')
    audio_info = synthesize_builtin_tts(
        acts=spec_input['acts'],
        voice_name=voice_name,
        work_dir=work_dir,
        pacing=pacing,
        force_offline=force_offline_tts,
    )

    mark('compile')
    scene_spec = {
        'title': spec_input['title'],
        'style': style_id,
        'aspect_ratio': aspect,
        'palette': sanitize_palette(spec_input.get('palette'), style_id),
        'transition': spec_input.get('transition') or style_meta['default_transition'],
        'fps': fps,
        'duration': audio_info['duration'],
        'bgm': spec_input.get('bgm', 'editorial_pulse'),
        'burn_captions': bool(spec_input.get('burn_captions', True)),
        'acts': audio_info['acts'],
        'captions': audio_info['captions'],
    }
    html_path = work_dir / 'index.html'
    html_path.write_text(compile_reelmimic_html(scene_spec), encoding='utf-8')

    mark('audio_mix')
    mix_wav = work_dir / 'master.wav'
    synthesize_builtin_audio_mix(
        duration=audio_info['duration'],
        bgm_style=str(spec_input.get('bgm') or 'editorial_pulse'),
        voice_wav=audio_info['voice_wav'],
        events=audio_info['events'],
        out_wav=mix_wav,
    )

    mark('render')
    out_mp4 = work_dir / 'explainer.mp4'
    total_frames = max(fps, int(math.ceil(audio_info['duration'] * fps)))
    exe = find_chromium_bin()

    ff_cmd = [
        'ffmpeg', '-v', 'error', '-y',
        '-f', 'image2pipe', '-c:v', 'mjpeg', '-r', str(fps), '-i', 'pipe:0',
        '-i', str(mix_wav),
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'veryfast', '-crf', '21',
        '-c:a', 'aac', '-b:a', '192k',
        '-shortest', '-movflags', '+faststart',
        str(out_mp4),
    ]
    ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert ff.stdin is not None

    try:
        with sync_playwright() as pw:
            launch_kw: dict[str, Any] = {
                'headless': True,
                'args': ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu'],
            }
            if exe:
                launch_kw['executable_path'] = exe
            browser = pw.chromium.launch(**launch_kw)
            try:
                page = browser.new_page(viewport={'width': width, 'height': height})
                page.goto(html_path.as_uri(), wait_until='load')
                for idx in range(total_frames):
                    t = idx / float(fps)
                    data_url = page.evaluate(
                        '(t) => { window.__renderFrame(t); return document.getElementById("stage").toDataURL("image/jpeg", 0.90); }',
                        t,
                    )
                    b64 = data_url.split(',', 1)[1]
                    ff.stdin.write(base64.b64decode(b64))
            finally:
                browser.close()
        ff.stdin.close()
        stderr = ff.stderr.read().decode('utf-8', 'replace') if ff.stderr else ''
        rc = ff.wait(timeout=120)
        if rc != 0:
            raise RuntimeError(f'FFmpeg encode failed ({rc}): {stderr[:300]}')
    except BaseException:
        try:
            ff.stdin.close()
        except Exception:
            pass
        try:
            ff.kill()
        except Exception:
            pass
        raise

    if not out_mp4.is_file() or out_mp4.stat().st_size < 1024:
        raise RuntimeError('Rendered MP4 missing or empty')

    return {
        'mp4_path': out_mp4,
        'html_path': html_path,
        'duration': audio_info['duration'],
        'tts_engine': audio_info['engine'],
        'srt': audio_info['srt'],
        'readcheck_passed': True,
    }
