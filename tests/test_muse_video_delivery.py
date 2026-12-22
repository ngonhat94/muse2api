"""Offline regressions for MUSE page readiness and video delivery waits."""
import ast
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("muse_engine_candidate", ROOT / "engine.py")
engine_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine_module)

tree = ast.parse((ROOT / "engine.py").read_text(encoding="utf-8"))
method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_wait_ws_ready")
expression = next(n.args[0].value for n in ast.walk(method)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "js")

for name, connecting, hydrated, disabled, expected in (
        ("empty_connected", False, True, False, "ready"),
        ("connecting", True, True, False, "connecting"),
        ("hydrating", False, False, False, "hydrating"),
        ("disabled_input", False, True, True, "input-disabled")):
    script = """const c=%s;const ta={disabled:c.disabled};const document={readyState:'complete',body:{innerText:c.connecting?'Connecting...':''},querySelector:s=>s==='textarea'?ta:s==='[data-hatch-shell-hydration-state]'?{getAttribute:()=>c.hydrated?'hydrated':'server'}:null};console.log(%s);""" % (
        json.dumps(dict(connecting=connecting, hydrated=hydrated, disabled=disabled)), expression)
    result = subprocess.check_output(["node", "-e", script], text=True).strip()
    assert result == expected, (name, result, expected)

with tempfile.TemporaryDirectory() as profile:
    engine = engine_module.MuseEngine(SimpleNamespace(profile_dir=profile, login_wait=2))
    clock = [0.0]
    engine_module.time = SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n))
    engine.page = SimpleNamespace(js=lambda _: json.dumps({
        "cnt": 0, "txt": "", "stop": True, "tail": "Still sending"}))
    engine.attachments = lambda: []
    try:
        engine._wait_attachment("", 60, "video")
    except engine_module.MuseGenerationError as exc:
        assert "未成功送达" in str(exc)
        assert clock[0] < 32, clock[0]
    else:
        raise AssertionError("undelivered video request waited for the full timeout")

print("PASS: composer readiness and undelivered video fast-fail")

engine._ensure_local().no_resubmit = True
engine.page = SimpleNamespace(js=lambda _: json.dumps({'cnt': 0, 'stop': True}))
engine._composer_unsent = lambda: 'preview'
engine._scroll_bottom = lambda: None
clock[0] = 0.0
engine.attachments = lambda: [{'src': 'synthetic', 'w': 100, 'h': 100}] if clock[0] > 45 else []
with patch.object(engine, '_click_send') as click:
    assert engine._wait_attachment('', 60, 'image')['src'] == 'synthetic'
    click.assert_not_called()
print('PASS: lingering preview does not abort or resubmit a pending image')


class FakeClock:
    def __init__(self):
        self.now = 0.0
    def time(self):
        return self.now
    monotonic = time
    def sleep(self, seconds):
        self.now += seconds


def wait_case(states, timeout=600, expect="video", hard_deadline=None, ready_at=None, cancel_at=None):
    clock = FakeClock()
    calls = {"n": 0}
    def js(_script):
        index = min(calls["n"], len(states) - 1)
        calls["n"] += 1
        state = dict(states[index])
        state.setdefault("cnt", 0)
        state.setdefault("txt", "")
        state.setdefault("stop", False)
        state.setdefault("tail", "")
        state.setdefault("path", "/thread/new")
        return json.dumps(state)
    page = SimpleNamespace(js=js)
    e = engine_module.MuseEngine(SimpleNamespace(profile_dir=tempfile.gettempdir()))
    e.page = page
    e.attachments = lambda: ([{'src': 'result', 'w': 10, 'h': 10}, {'src': 'old', 'w': 10, 'h': 10}]
                             if ready_at and clock.now >= ready_at else [])
    e._scroll_bottom = lambda: None
    with patch.object(engine_module, "time", clock):
        stop = SimpleNamespace(is_set=lambda: cancel_at is not None and clock.now >= cancel_at)
        return e._wait_attachment('old', timeout, expect, hard_deadline=hard_deadline, stop_event=stop)

for state in ({'stop': True}, {'pending': True, 'cnt': 1, 'txt': 'rendering'}):
    assert wait_case([state], 10, 'image', 25, 21)['src'] == 'result'
    assert wait_case([state], 10, 'image', 25, 26) is None
    assert wait_case([state], 10, 'image', None, 11) is None
assert wait_case([{}], 10, 'image', 25, 11) is None
try:
    wait_case([{'stop': True}], 10, 'image', 25, 21, 14)
except engine_module.MuseGenerationError as exc:
    assert '断开' in str(exc)
else:
    raise AssertionError('cancel ignored during extended wait')


refusal = "视频没生成成功：你这个账号所在的国家/地区目前不支持视频生成，这是持续限制。"
try:
    wait_case([
        {"stop": True, "tail": "正在处理", "path": "/thread/new"},
        {"stop": False, "tail": refusal, "path": "/thread/new"},
    ])
except engine_module.MuseModelRefusalError as exc:
    assert refusal in str(exc), str(exc)
else:
    raise AssertionError("explicit region refusal was not returned promptly")

# Generic page chrome containing region/video words is not sufficient evidence.
assert engine_module.MuseEngine._media_refusal_text(
    "Settings\\nRegion: US\\nVideo", "video") == ""

# A completed submission that remains idle on /thread/new stops before 600s,
# but only after the Stop lifecycle and a long quiet period.
try:
    wait_case([
        {"stop": True, "tail": "", "path": "/thread/new"},
        {"stop": False, "tail": "", "path": "/thread/new"},
    ])
except engine_module.MuseGenerationError as exc:
    assert "未建立视频任务线程" in str(exc), str(exc)
else:
    raise AssertionError("idle /thread/new task waited for full timeout")

# No observed submission lifecycle must not trigger the early no-thread error.
assert wait_case([{"stop": False, "tail": "", "path": "/thread/new"}], timeout=20) is None
print("PASS: explicit refusal propagated; idle no-thread stopped; normal wait preserved")
