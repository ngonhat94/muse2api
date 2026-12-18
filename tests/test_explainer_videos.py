"""Isolated unit & API regression tests for Kurzgesagt Explainer Studio."""
import atexit
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

_TEST_HOME = tempfile.mkdtemp(prefix='muse-explainer-test-')
atexit.register(lambda: shutil.rmtree(_TEST_HOME, ignore_errors=True))
os.environ['MUSE2API_HOME'] = _TEST_HOME
os.environ['MUSE2API_KEY'] = 'sk-test-explainer-admin-key-0123456789'
os.environ['MUSE2API_COOKIE_KEY'] = Fernet.generate_key().decode()
os.environ['MUSE2API_COOKIE_KEY_FILE'] = ''
os.environ['MUSE2API_LEDGER_INITIALIZE'] = '1'

import app
from explainer_videos import (
    PRESETS,
    compile_kurzgesagt_html,
    fallback_plan,
    parse_ai_plan,
)


def _sample_payload(rid: str | None = None) -> dict:
    preset = PRESETS[0]
    return {
        'request_id': rid or str(uuid.uuid4()),
        'title': preset['title'],
        'style': 'kurzgesagt-cosmos',
        'aspect_ratio': '16:9',
        'voice_id': 'vi-male',
        'bgm': 'editorial_pulse',
        'burn_captions': True,
        'fps': 30,
        'acts': preset['acts'],
    }


class ExplainerVideosTest(unittest.TestCase):
    def test_html_compiler_is_deterministic_and_safe(self):
        preset = PRESETS[0]
        spec = {
            'title': 'Test </script><script>alert(1)</script>',
            'fps': 30,
            'duration': 20.0,
            'bgm': 'editorial_pulse',
            'burn_captions': True,
            'acts': [dict(a, start=i * 4.0, end=(i + 1) * 4.0, index=i) for i, a in enumerate(preset['acts'])],
            'captions': [{'start': 0.5, 'end': 2.5, 'text': 'Hello cosmos'}],
            'events': [{'t': 0.2, 'sfx': 'whoosh', 'gain': 0.5}],
        }
        html_src = compile_kurzgesagt_html(spec)
        self.assertNotIn('Math.random(', html_src)
        self.assertNotIn('Date.now(', html_src)
        self.assertNotIn('</script><script>alert(1)', html_src)
        self.assertIn('ExplainerStage', html_src)
        self.assertIn('drawKurzgesagtBird', html_src)

    def test_planner_parse_and_fallback(self):
        fb = fallback_plan('Hố đen vũ trụ', language='vi', aspect_ratio='9:16', act_count=5)
        self.assertEqual(fb['source'], 'template')
        self.assertEqual(len(fb['acts']), 5)
        self.assertEqual(fb['aspect_ratio'], '9:16')

        raw = (
            '```json\n'
            '{"title":"Black Holes","acts":['
            '{"visual":"cosmic_earth_hook","title":"HOOK","metric":"10M SUNS","speech_bubble":"","narration":"What lives inside a black hole?","sfx":"whoosh"},'
            '{"visual":"invalid_visual","title":"END","metric":"FIN","speech_bubble":"Whoa!","narration":"Not even light escapes.","sfx":"bad_sfx"}'
            ']}\n```'
        )
        parsed = parse_ai_plan(raw, 'Black Holes', 'en', '16:9', 2)
        self.assertEqual(parsed['source'], 'ai')
        self.assertEqual(len(parsed['acts']), 2)
        self.assertEqual(parsed['acts'][1]['visual'], 'clock_rhythm')
        self.assertEqual(parsed['acts'][1]['sfx'], 'whoosh')

    def test_api_tenant_isolation_idempotency_and_delivery(self):
        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        u1 = client.post('/admin/users', headers=admin, json={'label': 'Explainer U1'}).json()
        u2 = client.post('/admin/users', headers=admin, json={'label': 'Explainer U2'}).json()
        h1 = {'Authorization': 'Bearer ' + u1['api_key']}
        h2 = {'Authorization': 'Bearer ' + u2['api_key']}

        # Auth required
        self.assertEqual(client.get('/v1/explainer-videos/capability').status_code, 401)
        cap = client.get('/v1/explainer-videos/capability', headers=h1)
        self.assertEqual(cap.status_code, 200)
        self.assertEqual(cap.json()['style'], 'kurzgesagt-cosmos')
        self.assertGreaterEqual(len(cap.json()['presets']), 3)

        # Plan falls back cleanly when chat upstream fails
        with patch.object(app, 'chat_completions', side_effect=RuntimeError('offline')):
            plan_res = client.post(
                '/v1/explainer-videos/plan',
                headers=h1,
                json={'topic': 'Sao neutron nặng cỡ nào?', 'language': 'vi', 'aspect_ratio': '16:9', 'act_count': 5},
            )
        self.assertEqual(plan_res.status_code, 200)
        self.assertEqual(plan_res.json()['source'], 'template')
        self.assertEqual(len(plan_res.json()['acts']), 5)

        # Synthetic fast MP4 renderer to test tenant storage & idempotency
        with tempfile.TemporaryDirectory() as folder:
            sample_mp4 = Path(folder) / 'tiny.mp4'
            subprocess.run(
                ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:d=1', '-threads', '1', str(sample_mp4)],
                check=True,
            )
            mp4_bytes = sample_mp4.read_bytes()

        def fake_renderer(payload, work_dir, stage_cb=None):
            if stage_cb:
                stage_cb('tts')
                stage_cb('render')
            out = work_dir / 'explainer.mp4'
            out.write_bytes(mp4_bytes)
            return {
                'mp4_path': out,
                'duration': 1.0,
                'tts_engine': 'offline-fallback',
                'readcheck_passed': True,
                'srt': '1\n00:00:00,000 --> 00:00:01,000\nDemo\n',
            }

        rid = str(uuid.uuid4())
        body = _sample_payload(rid)
        orig_submit = app.EXPLAINERS.submit
        with patch.object(app.EXPLAINERS, 'submit', side_effect=lambda o, p, a, r: orig_submit(o, p, a, r, renderer=fake_renderer)):
            r1 = client.post('/v1/explainer-videos', headers=h1, json=body)
            self.assertEqual(r1.status_code, 202, r1.text)
            # Same UUID + same payload is idempotent
            r1_dup = client.post('/v1/explainer-videos', headers=h1, json=body)
            self.assertEqual(r1_dup.status_code, 202)
            # Same UUID + different payload -> 409
            conflict_body = dict(body, title='Different title')
            self.assertEqual(client.post('/v1/explainer-videos', headers=h1, json=conflict_body).status_code, 409)

        # Wait for worker thread completion
        job = None
        for _ in range(40):
            res = client.get(f'/v1/explainer-videos/{rid}', headers=h1)
            self.assertEqual(res.status_code, 200)
            job = res.json()
            if job['status'] in ('completed', 'failed'):
                break
            time.sleep(0.05)

        self.assertIsNotNone(job)
        self.assertEqual(job['status'], 'completed', job)
        self.assertTrue(job['media_id'].startswith('explainer-'))
        self.assertTrue(job['url'])
        self.assertEqual(app.store.media_owner(job['media_id']), u1['user']['id'])

        # Tenant isolation: U2 cannot view U1's receipt or list it
        self.assertEqual(client.get(f'/v1/explainer-videos/{rid}', headers=h2).status_code, 404)
        self.assertEqual(client.get('/v1/explainer-videos', headers=h2).json()['jobs'], [])
        self.assertEqual(len(client.get('/v1/explainer-videos', headers=h1).json()['jobs']), 1)

        # Cleanup created media
        app.store.delete_media(job['media_id'], owner_id=u1['user']['id'])
        removed = client.get(f'/v1/explainer-videos/{rid}', headers=h1).json()
        self.assertEqual(removed['status'], 'removed')

    def test_reelmimic_7_styles_html_and_reference_analyze_endpoint(self):
        from reelmimic_engine import ANIMATION_STYLES, compile_reelmimic_html

        self.assertEqual(len(ANIMATION_STYLES), 7)
        for st in ANIMATION_STYLES:
            html_out = compile_reelmimic_html({
                'title': f'Demo {st["id"]} </script>',
                'style': st['id'],
                'aspect_ratio': '9:16',
                'palette': st['palette'],
                'transition': st['default_transition'],
                'duration': 8.0,
                'burn_captions': True,
                'acts': [
                    {'visual': 'cosmic_earth_hook', 'title': 'ACT 1', 'metric': '2X', 'speech_bubble': 'Hi!', 'narration': 'Hello world', 'start': 0.0, 'end': 4.0, 'index': 0},
                    {'visual': 'daylight_bird_hill', 'title': 'ACT 2', 'metric': 'END', 'speech_bubble': '', 'narration': 'Bye world', 'start': 4.0, 'end': 8.0, 'index': 1},
                ],
                'captions': [{'start': 0.2, 'end': 3.5, 'text': 'Xin chào thế giới 2D'}],
            })
            self.assertNotIn('Math.random(', html_out)
            self.assertNotIn('Date.now(', html_out)
            self.assertNotIn('</script><', html_out)
            self.assertIn('window.__renderFrame', html_out)

        client = TestClient(app.app)
        admin = {'Authorization': 'Bearer ' + app.CFG.api_key}
        u1 = client.post('/admin/users', headers=admin, json={'label': 'ReelMimic U1'}).json()
        h1 = {'Authorization': 'Bearer ' + u1['api_key']}

        # Auth required on analyze-reference
        self.assertEqual(
            client.post('/v1/explainer-videos/analyze-reference', json={'url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'}).status_code,
            401,
        )
        fake_bp = {
            'source': 'video-analysis',
            'reference_url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            'title': 'Sample Watercolor Anime MV',
            'duration': 32.0,
            'detected_shots': 5,
            'recommended_acts': 5,
            'avg_shot_sec': 4.2,
            'pacing': 'medium',
            'bpm': 104,
            'aspect_ratio': '16:9',
            'palette': ['#FAF4E8', '#E9D8C0', '#4A7C8C', '#D97B66', '#2D3A45'],
            'suggested_style': 'watercolor-story',
            'transition': 'fade',
        }
        with patch.object(app, 'analyze_explainer_reference', return_value=fake_bp):
            res = client.post(
                '/v1/explainer-videos/analyze-reference',
                headers=h1,
                json={'url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'},
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['suggested_style'], 'watercolor-story')
        self.assertEqual(len(res.json()['palette']), 5)


if __name__ == '__main__':
    unittest.main()
