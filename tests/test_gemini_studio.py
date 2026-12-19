"""Isolated unit & API regression tests for Gemini Studio config, research, and routing."""
import atexit
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

_TEST_HOME = tempfile.mkdtemp(prefix='muse-gemini-test-')
atexit.register(lambda: shutil.rmtree(_TEST_HOME, ignore_errors=True))
os.environ.setdefault('MUSE2API_HOME', _TEST_HOME)
os.environ.setdefault('MUSE2API_KEY', 'sk-test-gemini-admin-key-0123456789')
os.environ.setdefault('MUSE2API_COOKIE_KEY', Fernet.generate_key().decode())
os.environ.setdefault('MUSE2API_COOKIE_KEY_FILE', '')
os.environ.setdefault('MUSE2API_LEDGER_INITIALIZE', '1')

import app as muse_app
from gemini_studio import GeminiStudioStore


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._payload


class GeminiStudioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix='muse-gemini-case-')
        self.addCleanup(lambda: shutil.rmtree(self._tmp, ignore_errors=True))
        self.store = GeminiStudioStore(Path(self._tmp) / 'gemini-config.json')
        self._orig_store = muse_app.GEMINI_STUDIO
        muse_app.GEMINI_STUDIO = self.store
        self.addCleanup(lambda: setattr(muse_app, 'GEMINI_STUDIO', self._orig_store))
        self.client = TestClient(muse_app.app)
        self.headers = {'Authorization': f'Bearer {muse_app.CFG.api_key}'}

    def test_admin_config_and_key_masking(self):
        with patch.dict(os.environ, {'GEMINI_API_KEY': '', 'GOOGLE_API_KEY': ''}, clear=False):
            r = self.client.get('/admin/gemini-config', headers=self.headers)
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()['has_api_key'])

            save = self.client.post(
                '/admin/gemini-config',
                headers=self.headers,
                json={
                    'enabled': True,
                    'api_key': 'AIzaSyTestSecretKey1234567890',
                    'model': 'gemini-4-neon',
                    'use_google_search': True,
                    'route_chat': True,
                },
            )
            self.assertEqual(save.status_code, 200)
            saved = save.json()
            self.assertTrue(saved['enabled'])
            self.assertTrue(saved['has_api_key'])
            self.assertEqual(saved['masked_key'], 'AIzaSy...7890')
            self.assertNotIn('AIzaSyTestSecretKey1234567890', save.text)
            self.assertEqual(saved['model'], 'gemini-4-neon')
            cfg_file = Path(self._tmp) / 'gemini-config.json'
            self.assertEqual(os.stat(cfg_file).st_mode & 0o777, 0o600)

            cleared = self.client.post(
                '/admin/gemini-config',
                headers=self.headers,
                json={'enabled': False, 'clear_api_key': True, 'model': 'gemini-2.5-flash'},
            )
            self.assertEqual(cleared.status_code, 200)
            self.assertFalse(cleared.json()['has_api_key'])

    def test_research_script_ugc_plan_and_chat_routing(self):
        self.client.post(
            '/admin/gemini-config',
            headers=self.headers,
            json={
                'enabled': True,
                'api_key': 'AIzaSyResearchTestKey9999',
                'model': 'gemini-2.5-pro',
                'use_google_search': True,
                'route_chat': True,
            },
        )
        captured = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured.append({'url': url, 'headers': headers, 'json': json})
            text_blob = str(json)
            if 'kết nối thành công' in text_blob:
                return _FakeResp(
                    200,
                    {'candidates': [{'content': {'parts': [{'text': 'Kết nối Gemini thành công!'}]}}]},
                )
            if 'pain_points' in text_blob:
                return _FakeResp(
                    200,
                    {
                        'candidates': [
                            {
                                'content': {
                                    'parts': [
                                        {
                                            'text': (
                                                '{"summary":"Khách hàng thích xoài sấy ít đường, dẻo tự nhiên.",'
                                                '"pain_points":["Sợ xoài bị hôi dầu","Sợ quá ngọt gắt cổ"],'
                                                '"hooks":["Ai hay ăn vặt mà sợ ngọt gắt thì dừng lại 3 giây nha!","Test thử xoài sấy Mẹ Rô"],'
                                                '"dialogue":"Ai mê xoài sấy dẻo mà sợ ngọt gắt thì thử ngay xoài sấy nhà Mẹ Rô nha!",'
                                                '"visual_direction":"Quay cận tay xé miếng xoài dưới ánh sáng tự nhiên"}'
                                            )
                                        }
                                    ]
                                },
                                'groundingMetadata': {
                                    'groundingChunks': [
                                        {'web': {'title': 'Review Xoài sấy dẻo', 'uri': 'https://example.com/review'}}
                                    ]
                                },
                            }
                        ]
                    },
                )
            return _FakeResp(
                200,
                {
                    'candidates': [
                        {
                            'content': {
                                'parts': [
                                    {
                                        'text': '{"hook":"Xoài sấy Mẹ Rô","dialogue":"Xoài sấy dẻo Mẹ Rô ăn là ghiền!"}'
                                    }
                                ]
                            }
                        }
                    ]
                },
            )

        with patch('gemini_studio.requests.post', side_effect=fake_post):
            t = self.client.post('/admin/gemini-config/test', headers=self.headers, json={})
            self.assertEqual(t.status_code, 200)
            self.assertTrue(t.json()['ok'])
            self.assertEqual(t.json()['model'], 'gemini-2.5-pro')

            res = self.client.post(
                '/v1/research/script',
                headers=self.headers,
                json={
                    'topic': 'Xoài sấy dẻo Shop Mẹ Rô',
                    'product_description': '95% xoài tươi, 5% đường',
                    'duration': 15,
                    'language': 'vi',
                },
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data['source'], 'gemini')
            self.assertTrue(data['used_search'])
            self.assertEqual(len(data['hooks']), 2)
            self.assertEqual(data['sources'][0]['url'], 'https://example.com/review')
            self.assertEqual(captured[-1]['headers']['x-goog-api-key'], 'AIzaSyResearchTestKey9999')
            self.assertEqual(captured[-1]['json']['tools'], [{'google_search': {}}])

            plan = self.client.post(
                '/v1/affiliate/ugc/plan',
                headers=self.headers,
                json={'product_name': 'Xoài sấy dẻo Mẹ Rô', 'duration': 15, 'language': 'vi'},
            )
            self.assertEqual(plan.status_code, 200)
            self.assertEqual(plan.json()['source'], 'ai')
            self.assertIn('Mẹ Rô', plan.json()['dialogue'])

            chat = self.client.post(
                '/v1/chat/completions',
                headers=self.headers,
                json={'messages': [{'role': 'user', 'content': 'Xin chào'}], 'stream': False},
            )
            self.assertEqual(chat.status_code, 200)
            self.assertEqual(chat.json()['model'], 'gemini-2.5-pro')

    def test_research_script_never_returns_401_on_upstream_muse_cookie_expiry(self):
        # When Gemini & agy are not active, fallback MuseAuthError (HTTP 401) must be
        # mapped to 502 so muse_app SessionClient does not force-logout the user.
        async def _fake_chat_401(*args, **kwargs):
            raise muse_app.HTTPException(401, '会话认证失败 (/api/session HTTP 401)')

        with patch.object(muse_app.AGY_CLI, 'is_ready', return_value=False), patch.object(
            muse_app, 'chat_completions', side_effect=_fake_chat_401
        ):
            res = self.client.post(
                '/v1/research/script',
                headers=self.headers,
                json={'topic': 'Xoài sấy dẻo', 'duration': 15, 'language': 'vi'},
            )
            self.assertEqual(res.status_code, 502)
            self.assertIn('Cookie tài khoản Muse', res.text)


if __name__ == '__main__':
    unittest.main()
