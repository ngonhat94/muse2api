"""Offline regression for cookies rotated by non-assigned /api/session responses."""
import json
import os
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["MUSE2API_HOME"] = tempfile.mkdtemp(prefix="m2a-rotation-")
import app  # noqa: E402
import engine as engine_mod  # noqa: E402

OLD, NEW = "sess-old", "sess-new"


def response(status_json, set_cookies=None, code=200):
    r = requests.Response()
    r.status_code = code
    r._content = json.dumps(status_json).encode()
    r.headers["Content-Type"] = "application/json"
    for name, value in (set_cookies or {}).items():
        r.cookies.set(name, value, domain=".muse.ai", path="/",
                      expires=int(time.time()) + 30 * 86400)
    return r


def fake_session_server(rotate_to=NEW, status="unavailable"):
    """Rotate once: the first request carrying OLD gets NEW back."""
    seen = []

    def get(url, headers=None, **kw):
        cookie = headers.get("Cookie", "")
        seen.append("hatch_sess=" + (NEW if f"hatch_sess={NEW}" in cookie else OLD))
        if f"hatch_sess={OLD}" in cookie:
            return response({"status": status, "vm_resolution_issue": {"kind": "retryable"}},
                            {"hatch_sess": rotate_to, "hatch_gw": "gw-new"})
        return response({"status": status, "vm_resolution_issue": {"kind": "retryable"}})

    return get, seen


# Engine: the specialized error carries merged, rotated cookies.
get, _ = fake_session_server()
with patch("requests.get", side_effect=get):
    try:
        engine_mod.MuseEngine.renew_session_http(
            {"hatch_sess": OLD, "datr": "d"}, {}, wake_vm=False)
    except engine_mod.MuseSessionUnavailable as exc:
        assert exc.rotated
        assert exc.cookies["hatch_sess"] == NEW and exc.cookies["hatch_gw"] == "gw-new"
        assert exc.cookies["datr"] == "d" and exc.cookies_exp.get("hatch_sess")
        assert isinstance(exc, engine_mod.MuseGenerationError)
    else:
        raise AssertionError("unavailable session should raise MuseSessionUnavailable")
print("PASS engine keeps rotated cookies on an unavailable session")

# App renewal persists rotation and records the renewal timestamp.
acc = app.store.add_account({"hatch_sess": OLD, "datr": "d"}, label="rot", cookies_exp={})
aid = acc["id"]
app.store.mark(aid, False, "stale")
get, seen = fake_session_server()
with patch("requests.get", side_effect=get):
    app._renew_and_persist(aid, wake_vm=False)
    stored = app.store.get_account(aid)
    assert stored["cookies"]["hatch_sess"] == NEW and stored["cookies"]["datr"] == "d"
    assert app.engine._last_http_renew.get(aid), "renew timestamp not recorded"
    app._renew_and_persist(aid, wake_vm=False, force=True)
assert seen == ["hatch_sess=" + OLD, "hatch_sess=" + NEW], seen
print("PASS app persists rotation and the next renewal uses the new cookie")

# Keepalive probe persists rotation without confirming the session.
acc2 = app.store.add_account({"hatch_sess": OLD}, label="rot2", cookies_exp={})
get, _ = fake_session_server()
with patch("requests.get", side_effect=get):
    result = app._probe_account_sync(acc2["id"])
assert result.get("cookies_rotated") is True, result
assert app.store.get_account(acc2["id"])["cookies"]["hatch_sess"] == NEW
print("PASS keepalive persists rotation")

# ensure_page applies the rotated cookie and reports it through the sink.
eng = app.MuseEngine(SimpleNamespace(profile_dir=os.environ["MUSE2API_HOME"], login_wait=1))
reported, applied = [], []
eng.cookie_sink = lambda account_id, cookies, expires: reported.append(
    (account_id, cookies["hatch_sess"]))
page = SimpleNamespace(js=lambda script: "ready" if "readyState" in script else False,
                       send=lambda *args, **kwargs: {}, close=lambda: None)
get, _ = fake_session_server()
with patch("requests.get", side_effect=get), \
        patch.object(eng, "_open_page", return_value=page), \
        patch.object(eng, "_apply_cookies",
                     side_effect=lambda page_, cookies, expires: applied.append(cookies["hatch_sess"])), \
        patch.object(eng, "_wait_ws_ready", return_value=True), patch("time.sleep"):
    eng.ensure_page({"hatch_sess": OLD}, {}, account_id="acc-x")
assert applied == [NEW], applied
assert reported == [("acc-x", NEW)], reported
print("PASS ensure_page uses and reports the rotated cookie")

# A non-assigned response with no changed cookie stays a non-auth failure.
acc3 = app.store.add_account({"hatch_sess": NEW}, label="steady", cookies_exp={})
get, _ = fake_session_server()
with patch("requests.get", side_effect=get):
    app._renew_and_persist(acc3["id"], wake_vm=False, force=True)
after = app.store.get_account(acc3["id"])
assert after["cookies"]["hatch_sess"] == NEW and after.get("ok") is not False
print("PASS steady session untouched")


def editor_fixture(status=401, path='hatch/fixture', before=True):
    editor = app.MuseEngine(SimpleNamespace(profile_dir=os.environ['MUSE2API_HOME'], site_url='https://muse.ai/'))
    editor.current_acc_id = 'acc-test'
    editor._ensure_local().proxy_config = {'fixture': True}
    editor.page = Mock()
    editor.page.js.return_value = editor._NEW_THREAD_URL if before else True

    def observe(observer):
        observer('Network.responseReceived', {'type': 'Fetch', 'response': {
            'url': f'https://muse.ai/api/{path}?private', 'status': status}})
        return nullcontext()

    editor.page.observe_events.side_effect = observe
    editor.cookie_sink = Mock()
    editor._reference_page_state = Mock(return_value='alert-page-error' if before else 'missing-textarea')
    editor._wait_ws_ready = Mock(return_value=False)
    editor._wait_reference_page = Mock(side_effect=[engine_mod.MuseGenerationError('fixture'), True])
    editor.read_cookies = Mock(return_value={'hatch_sess': {'value': OLD, 'expires': -1}})
    editor._apply_cookies = Mock()
    editor.renew_session_http = Mock(return_value={'ok': True, 'cookies': {'hatch_sess': NEW}, 'cookies_exp': {}})
    return editor


editor = editor_fixture()
assert editor._restore_reference_page(time.monotonic() + 120, None, before_upload=True)
editor.renew_session_http.assert_called_once_with({'hatch_sess': OLD}, {}, wake_vm=True, proxy={'fixture': True},
                                                 allow_one_tap=True)
editor.cookie_sink.assert_called_once_with('acc-test', {'hatch_sess': NEW}, {})
editor._apply_cookies.assert_called_once_with(editor.page, {'hatch_sess': NEW}, {})
assert [entry.args[0] for entry in editor.page.send.call_args_list] == ['Page.reload', 'Page.reload']
assert not editor._wait_reference_page.call_args.kwargs.get('reconnect')

for status, before, attempts in [(401, True, 1), (403, True, 0), (401, False, 0)]:
    editor = editor_fixture(status, before=before)
    editor._wait_reference_page.side_effect = engine_mod.MuseGenerationError('fixture')
    try:
        editor._restore_reference_page(time.monotonic() + 120, None, before_upload=before)
        raise AssertionError('unavailable editor accepted')
    except engine_mod.MuseGenerationError as exc:
        assert 'private' not in str(exc)
        if attempts:
            assert '[renew:assigned]' in str(exc) and '[scope:hatch]' in str(exc)
    assert editor.renew_session_http.call_count == attempts

editor = editor_fixture(path='session')
editor.renew_session_http.side_effect = engine_mod.MuseAuthError('expired')
try:
    editor._restore_reference_page(time.monotonic() + 120, None, before_upload=True)
    raise AssertionError('expired session accepted')
except engine_mod.MuseAuthError:
    editor.renew_session_http.assert_called_once()
    editor._apply_cookies.assert_not_called()
print('PASS pre-upload 401 recovery and guards')

def media_fixture(*statuses, denied_at=None):
    editor = editor_fixture()
    emit = editor.page.observe_events.side_effect
    stages = iter(['prepare', 'probe', 'reload', 'verify', 'send'] if len(statuses) > 1
                  else ['prepare', 'probe', 'send'])
    editor.page.observe_events.side_effect = lambda observer: emit(observer) if next(stages) == denied_at else nullcontext()
    editor.ensure_page = Mock()
    editor.reset_thread = Mock()
    editor._scroll_bottom = Mock()
    editor._clear_attachments = Mock()
    editor._reference_page_state.return_value = 'ready'
    editor._wait_reference_page = Mock(return_value=True)
    editor.browser_workspace_status = Mock(side_effect=statuses)
    editor._generate_attached = Mock(return_value={'ok': True})
    return editor

for initial, denied_at in [('401', None), ('unavailable', None), ('assigned', 'prepare')]:
    editor = media_fixture(initial, 'assigned', denied_at=denied_at)
    assert editor.generate({'hatch_sess': OLD}, 'fixture', account_id='acc-test')['ok']
    editor.renew_session_http.assert_called_once()
    assert editor.browser_workspace_status.call_count == 2
    editor._generate_attached.assert_called_once()

for account, timeout, statuses in [('other', 120, []), ('acc-test', 1, []), ('acc-test', 120, ['401', '401']),
                                   ('acc-test', 120, ['wrong-route'])]:
    editor = media_fixture(*statuses)
    try:
        editor.generate({'hatch_sess': OLD}, 'fixture', account_id=account, timeout=timeout)
        raise AssertionError('unsafe workspace accepted')
    except engine_mod.MuseGenerationError as exc:
        assert '[ref:preflight]' in str(exc)
    editor._generate_attached.assert_not_called()
    assert editor.renew_session_http.call_count == int(len(statuses) == 2)

for denied_at in ('reload', 'cancel'):
    editor = media_fixture('401', 'assigned', denied_at=denied_at)
    stop = Mock()
    stop.is_set.side_effect = [False, denied_at == 'cancel']
    if denied_at == 'reload':
        stop = None
    try:
        editor.generate({'hatch_sess': OLD}, 'fixture', account_id='acc-test', stop_event=stop)
        raise AssertionError('unsafe submission')
    except engine_mod.MuseGenerationError as exc:
        assert '[ref:preflight]' in str(exc)
    editor._generate_attached.assert_not_called()
    assert editor.renew_session_http.call_count == int(denied_at == 'reload')

editor = media_fixture('assigned', denied_at='send')
editor._generate_attached.side_effect = engine_mod.MuseDeliveryUncertain('[delivery:unconfirmed] [media:idle]')
try:
    editor.generate({'hatch_sess': OLD}, 'fixture', account_id='acc-test')
    raise AssertionError('uncertain delivery accepted')
except engine_mod.MuseDeliveryUncertain as exc:
    assert '[scope:hatch]' in str(exc) and 'private' not in str(exc)
editor._generate_attached.assert_called_once()
editor.renew_session_http.assert_not_called()
assert editor._last_http_renew['acc-test'] == engine_mod.RENEW_REQUIRED
app.engine._last_http_renew[aid] = engine_mod.RENEW_REQUIRED
app.store.mark(aid, True, '')
with patch.object(app.engine, 'renew_session_http', return_value={'ok': True}) as renew:
    app._renew_and_persist(aid)
    app._renew_and_persist(aid)
    renew.assert_called_once()
print('PASS prompt-only workspace preflight and no replay after Hatch 401')


def workspace_fixture():
    editor = editor_fixture()
    editor._ensure_local().proxy_config = None
    editor.renew_session_http = engine_mod.MuseEngine.renew_session_http
    return editor


editor = workspace_fixture()
pending = response({'status': 'unavailable', 'vm_resolution_issue': {'kind': 'retryable'}}, {'hatch_sess': NEW})
with patch('requests.get', side_effect=[pending, response({'status': 'assigned'})]) as get, \
        patch('time.sleep') as sleep:
    assert editor._restore_reference_page(time.monotonic() + 120, None, before_upload=True)
    sleep.assert_called_once_with(3)
    assert get.call_args.kwargs['headers']['Cookie'] == 'hatch_sess=' + NEW
    assert editor._apply_cookies.call_args.args[1]['hatch_sess'] == NEW

for assigned in ('assigned', 'unavailable', {'error': 'private'}):
    editor = editor_fixture()
    fresh = Mock()
    fresh.observe_events.return_value = nullcontext()
    fresh.js.return_value = assigned
    editor._open_page = Mock(return_value=fresh)
    editor._wait_reference_page.side_effect = [engine_mod.MuseGenerationError('fixture'), True, True]
    editor.renew_session_http.side_effect = engine_mod.MuseSessionUnavailable(
        'pending', {'hatch_sess': NEW}, {}, True, retryable=True)
    editor.read_cookies.side_effect = [{'hatch_sess': {'value': OLD}}, {'hatch_sess': {'value': 'newer'}}]
    with patch('time.sleep'):
        try:
            assert editor._restore_reference_page(time.monotonic() + 120, None, before_upload=True)
            assert assigned == 'assigned' and editor._wait_reference_page.call_count == 3
        except engine_mod.MuseSessionUnavailable as exc:
            expected = 'invalid' if isinstance(assigned, dict) else 'unavailable'
            assert assigned != 'assigned' and f'[session:browser-{expected}]' in str(exc)
            with patch.object(app.store, 'touch_keepalive') as touch, patch.object(app.engine, 'close_current_page'):
                assert app._record_generation_failure({'id': 'acc-test'}, exc, owner_id='fixture') is exc
                touch.assert_called_once_with('acc-test', None, str(exc), owner_id='fixture')
    editor._open_page.assert_called_once_with(proxy={'fixture': True})
    editor._apply_cookies.assert_called_once_with(fresh, {'hatch_sess': NEW}, {})
    fresh.send.assert_called_once_with('Page.navigate', {'url': editor._NEW_THREAD_URL})
    assert editor.current_acc_id == 'acc-test' and editor.renew_session_http.call_count == 3
    assert editor.cookie_sink.call_args.args == ('acc-test', {'hatch_sess': 'newer'}, {})

for initial, probe, final, expected in [
        ('alert-page-error', 'assigned', 'ready', None),
        ('alert-page-error', 'assigned', 'alert-page-error', 'assigned'),
        ('alert-page-error', '401', 'ready', '401'),
        ('alert-page-error', 'unavailable', 'ready', 'unavailable'),
        ('alert-page-error', 'unavailable-final', 'ready', 'unavailable-final'),
        ('alert-login', 'assigned', 'ready', 'not-run'),
        ('thread-active', 'assigned', 'ready', 'not-run'),
        ('alert-limit', 'assigned', 'ready', 'not-run')]:
    editor = editor_fixture()
    del editor._wait_reference_page
    fresh = Mock()
    fresh.observe_events.return_value = nullcontext()
    fresh.js.side_effect = lambda script, **kwargs: probe if kwargs.get('await_promise') else editor._NEW_THREAD_URL
    editor._open_page = Mock(return_value=fresh)
    editor._reference_page_state.side_effect = lambda **kwargs: initial if fresh.send.call_count == 1 else final
    with patch('time.sleep'), patch('time.monotonic', side_effect=iter(range(200))):
        try:
            assert editor._reopen_reference_editor('acc-test', {}, {'hatch_sess': OLD}, {}, 120, None)
            assert expected is None
        except engine_mod.MuseSessionUnavailable as exc:
            assert expected and f'[session:browser-{expected}]' in str(exc), exc
    probes = 3 if probe == 'unavailable' else int(expected != 'not-run')
    assert sum(bool(entry.kwargs.get('await_promise')) for entry in fresh.js.call_args_list) == probes
    assert fresh.send.call_count == (2 if initial == 'alert-page-error' and probe == 'assigned' else 1)

editor = editor_fixture()
fresh = Mock()
fresh.observe_events.side_effect = editor.page.observe_events.side_effect
fresh.js.return_value = editor._NEW_THREAD_URL
editor._open_page = Mock(return_value=fresh)
editor._wait_reference_page.side_effect = [False, True]
editor.browser_workspace_status = Mock(side_effect=['unavailable', 'assigned'])
with patch('time.sleep') as sleep:
    assert editor._reopen_reference_editor('acc-test', {}, {'hatch_sess': OLD}, {}, time.monotonic() + 90, None)
    sleep.assert_called_once_with(3)
assert [entry.args[0] for entry in fresh.send.call_args_list] == ['Page.navigate', 'Page.reload']

def deny_after_reload(*args, **kwargs):
    fresh.observe_events.side_effect(fresh.observe_events.call_args.args[0])
    return True

editor._wait_reference_page.side_effect = deny_after_reload
editor.browser_workspace_status = Mock(return_value='assigned')
try:
    editor._reopen_reference_editor('acc-test', {}, {'hatch_sess': OLD}, {}, time.monotonic() + 90, None)
    raise AssertionError('accepted Hatch 401 after reload')
except engine_mod.MuseSessionUnavailable as exc:
    assert '[scope:hatch]' in str(exc) and '[session:browser-assigned]' in str(exc)

for payload, budget, count in [({'status': 'unavailable'}, 20, 3),
                               ({'status': 'unavailable'}, 10, 1),
                               ({'status': 'unavailable', 'vm_resolution_issue': {'kind': 'blocked'}}, 120, 1),
                               ({'status': 'unassigned'}, 120, 1)]:
    editor = workspace_fixture()
    with patch('requests.get', return_value=response(payload)) as get, patch('time.sleep'):
        try:
            editor._restore_reference_page(time.monotonic() + budget, None, before_upload=True)
            raise AssertionError('unassigned workspace accepted')
        except engine_mod.MuseSessionUnavailable as exc:
            assert '[session:not-assigned]' in str(exc)
        assert get.call_count == count
        editor._apply_cookies.assert_not_called()

editor = workspace_fixture()
stop = Mock()
stop.is_set.return_value = False
stop.wait.return_value = True
with patch('requests.get', return_value=pending) as get:
    assert not editor._renew_reference_editor(time.monotonic() + 120, stop)
    get.assert_called_once()
    assert editor.cookie_sink.call_args.args[1]['hatch_sess'] == NEW
    editor._apply_cookies.assert_not_called()
print('PASS workspace assignment, rotation, retry limits, deadline and cancellation')
print("ALL SESSION COOKIE ROTATION TESTS PASSED")
