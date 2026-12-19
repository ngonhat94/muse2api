"""Isolated end-to-end subprocess & API tests for unmodified Antigravity CLI (`agy`) integration."""
import atexit
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

_TEST_HOME = tempfile.mkdtemp(prefix='muse-agy-test-')
atexit.register(lambda: shutil.rmtree(_TEST_HOME, ignore_errors=True))
os.environ.setdefault('MUSE2API_HOME', _TEST_HOME)
os.environ.setdefault('MUSE2API_KEY', 'sk-test-agy-admin-key-0123456789')
os.environ.setdefault('MUSE2API_COOKIE_KEY', Fernet.generate_key().decode())
os.environ.setdefault('MUSE2API_COOKIE_KEY_FILE', '')
os.environ.setdefault('MUSE2API_LEDGER_INITIALIZE', '1')

import app as muse_app
from agy_cli import AgyCliManager

_FAKE_AGY_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

state_file = Path(os.environ['HOME']) / '.fake_signed_in'
args = sys.argv[1:]

if args == ['--version']:
    print('1.6.1-test')
    sys.exit(0)

if args[:2] == ['login', '--status']:
    if state_file.is_file():
        print('Signed in as owner@example.com')
        sys.exit(0)
    print('Error: not signed in', file=sys.stderr)
    sys.exit(1)

if args[:2] == ['login', '--no-browser']:
    print('Open this URL in a browser to sign in with Google:', flush=True)
    print('  https://accounts.google.com/o/oauth2/auth?client_id=test&state=abc123', flush=True)
    print('Paste the authorization code (or full callback URL) and press Enter:', flush=True)
    code = sys.stdin.readline().strip()
    if code == 'valid-auth-code':
        state_file.write_text('ok', encoding='utf-8')
        print('Login succeeded!', flush=True)
        sys.exit(0)
    print('Invalid code', file=sys.stderr)
    sys.exit(1)

if args[:1] == ['logout']:
    if state_file.is_file():
        state_file.unlink()
    sys.exit(0)

if '-p' in args:
    if not state_file.is_file():
        print('authentication required', file=sys.stderr)
        sys.exit(1)
    idx = args.index('-p')
    prompt = args[idx + 1] if idx + 1 < len(args) else ''
    if 'pain_points' in prompt:
        resp_text = json.dumps({
            'summary': 'Nghiên cứu từ Gemini 4 Neon: khách chuộng xoài ít đường, dẻo tự nhiên.',
            'pain_points': ['Ngại ngọt gắt', 'Ngại xoài hôi dầu'],
            'hooks': ['Đừng mua xoài sấy trước khi xem clip 15 giây này!', 'Test xoài sấy 95% xoài thật'],
            'dialogue': 'Ai mê xoài sấy dẻo mà sợ ngọt gắt thì thử ngay Xoài Sấy Mẹ Rô nha!',
            'visual_direction': 'Cận cảnh xé miếng xoài dưới ánh nắng cửa sổ',
        }, ensure_ascii=False)
    elif 'kết nối thành công' in prompt:
        resp_text = 'Antigravity CLI kết nối thành công!'
    else:
        resp_text = json.dumps({
            'hook': 'Xoài sấy dẻo Mẹ Rô',
            'dialogue': 'Xoài sấy Mẹ Rô 95% xoài tươi dẻo thơm tự nhiên, đặt ngay giỏ hàng nha!',
        }, ensure_ascii=False)
    print(json.dumps({'status': 'SUCCESS', 'response': resp_text}, ensure_ascii=False))
    sys.exit(0)

sys.exit(2)
"""


class AgyCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix='muse-agy-case-')
        self.addCleanup(lambda: shutil.rmtree(self._tmp, ignore_errors=True))
        fake_bin = Path(self._tmp) / 'fake-agy'
        fake_bin.write_text(_FAKE_AGY_SCRIPT, encoding='utf-8')
        fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

        self.mgr = AgyCliManager(Path(self._tmp) / 'data', binary=str(fake_bin))
        self._orig_mgr = muse_app.AGY_CLI
        muse_app.AGY_CLI = self.mgr
        self.addCleanup(lambda: setattr(muse_app, 'AGY_CLI', self._orig_mgr))
        self.client = TestClient(muse_app.app)
        self.headers = {'Authorization': f'Bearer {muse_app.CFG.api_key}'}

    def test_login_flow_test_research_and_logout(self):
        st = self.client.get('/admin/agy-config', headers=self.headers)
        self.assertEqual(st.status_code, 200)
        self.assertTrue(st.json()['installed'])
        self.assertFalse(st.json()['signed_in'])

        start = self.client.post('/admin/agy-config/login/start', headers=self.headers)
        self.assertEqual(start.status_code, 200)
        sid = start.json()['session_id']
        self.assertIn('https://accounts.google.com/o/oauth2/auth', start.json()['auth_url'])

        done = self.client.post(
            '/admin/agy-config/login/complete',
            headers=self.headers,
            json={'session_id': sid, 'code': 'valid-auth-code'},
        )
        self.assertEqual(done.status_code, 200)
        self.assertTrue(done.json()['signed_in'])
        self.assertTrue(done.json()['enabled'])

        cfg = self.client.post(
            '/admin/agy-config',
            headers=self.headers,
            json={'enabled': True, 'model': 'gemini-4-neon', 'effort': 'high'},
        )
        self.assertEqual(cfg.status_code, 200)
        self.assertEqual(cfg.json()['model'], 'gemini-4-neon')
        self.assertEqual(cfg.json()['effort'], 'high')

        tst = self.client.post('/admin/agy-config/test', headers=self.headers, json={})
        self.assertEqual(tst.status_code, 200)
        self.assertTrue(tst.json()['ok'])
        self.assertEqual(tst.json()['model'], 'gemini-4-neon')

        research = self.client.post(
            '/v1/research/script',
            headers=self.headers,
            json={'topic': 'Xoài sấy dẻo Mẹ Rô', 'duration': 15, 'language': 'vi'},
        )
        self.assertEqual(research.status_code, 200)
        body = research.json()
        self.assertEqual(body['source'], 'agy')
        self.assertEqual(body['model'], 'agy:gemini-4-neon')
        self.assertEqual(len(body['hooks']), 2)

        plan = self.client.post(
            '/v1/affiliate/ugc/plan',
            headers=self.headers,
            json={'product_name': 'Xoài sấy dẻo Mẹ Rô', 'duration': 15, 'language': 'vi'},
        )
        self.assertEqual(plan.status_code, 200)
        self.assertEqual(plan.json()['source'], 'ai')
        self.assertIn('Mẹ Rô', plan.json()['dialogue'])

        out = self.client.post('/admin/agy-config/logout', headers=self.headers)
        self.assertEqual(out.status_code, 200)
        self.assertFalse(out.json()['signed_in'])
        self.assertFalse(out.json()['enabled'])


if __name__ == '__main__':
    unittest.main()
