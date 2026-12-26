"""Run one backend script with synthetic HOME and forbidden external IO.

Usage: python tests/run_backend_offline.py tests/test_tenant_review_blockers.py
Session-health exercises real engine parsing against mocked requests/pages only.
"""
import os,sys,tempfile,socket,runpy,subprocess
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"tests"))
with tempfile.TemporaryDirectory(dir=os.environ.get('MUSE2API_TEST_TMP', tempfile.gettempdir()),prefix='offline-blockers-') as home:
 os.environ.update(MUSE2API_LEDGER_INITIALIZE='1',MUSE2API_HOME=home,MUSE2API_PROFILE_ROOT=home+'/profile',MUSE2API_KEY='synthetic-admin',TMPDIR=home,MUSE2API_TEST_TMP=home,PYTHONDONTWRITEBYTECODE='1')
 def deny(*a,**k): raise AssertionError('EXTERNAL IO FORBIDDEN')
 with ExitStack() as stack:
  for name in ('connect','connect_ex','bind'): stack.enter_context(patch.object(socket.socket,name,deny))
  stack.enter_context(patch.object(socket,'getaddrinfo',deny))
  from cryptography.fernet import Fernet
  os.environ['MUSE2API_COOKIE_KEY'] = Fernet.generate_key().decode()
  os.environ.pop('MUSE2API_COOKIE_KEY_FILE', None)
  import engine
  target=sys.argv[1] if len(sys.argv)>1 else 'tests/test_tenant_review_blockers.py'
  methods = ('start','generate','chat_stream','renew_session_http','refresh','quota','ensure_page')
  if target.endswith('test_chat_snapshots.py'):
   methods = tuple(name for name in methods if name != 'chat_stream')
  if target.endswith(('test_session_health.py', 'test_account_proxy.py',
                      'test_session_cookie_rotation.py', 'test_onetap_renewal.py')):
   methods = ('start','generate','chat_stream','refresh','quota')
  if target.endswith('test_session_cookie_rotation.py'):
   methods = ('start','chat_stream','refresh','quota','_open_page','_send')
  for name in methods:
   stack.enter_context(patch.object(engine.MuseEngine,name,deny))
  import requests
  stack.enter_context(patch.object(requests.sessions.Session,'request',deny))
  if target.endswith('test_pot_broker.py'):
   # yt-dlp defines a Popen subclass at import; keep execution blocked below.
   import yt_dlp
  import shutil
  real_popen = subprocess.Popen
  def guarded_popen(args, *a, **kw):
   if isinstance(args, list) and args and args[0] == sys.executable and target.endswith('test_tenant_review_blockers.py'):
    return real_popen(args, *a, **kw)
   if target.endswith(('test_web_downloads.py', 'test_video_projects.py', 'test_video_project_contract.py', 'test_reference_videos.py', 'test_narration.py', 'test_shorts.py', 'test_vietsub.py')) and isinstance(args, list) and args and args[0] in ('ffmpeg', 'ffprobe'):
    return real_popen(args, *a, **kw)
   if target.endswith('test_image_inline_budget.py') and isinstance(args, list) and args[0] in ('ffmpeg', shutil.which('ffmpeg')):
    return real_popen(args, *a, **kw)
   return deny()
  stack.enter_context(patch.object(subprocess,'Popen',guarded_popen))
  sys.argv=[target]+sys.argv[2:]
  runpy.run_path(str(ROOT/target),run_name='__main__')
