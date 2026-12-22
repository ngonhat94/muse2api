"""Actual Chromium regression: composer scoping and CDP file uploads. No Muse login."""
import argparse
import ast
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import requests

parser = argparse.ArgumentParser()
parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
parser.add_argument("--probe-only", action="store_true")
args = parser.parse_args()
root = args.root.resolve()
sys.path.insert(0, str(root))
from cdp import CDP

with tempfile.TemporaryDirectory(prefix="muse-upload-check-", dir=Path.home()) as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home)
    spec = importlib.util.spec_from_file_location("reference_engine_fixture", root / "engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    Engine = module.MuseEngine
    if not args.probe_only:
        signals = module._EditorSignals()
        signals.observe('Network.responseReceived', {'type': 'Fetch', 'response': {
            'url': 'https://other.invalid/private', 'status': 500}})
        assert signals.detail() == ' [signals:none]'
        signals.observe('Network.responseReceived', {'type': 'Fetch', 'response': {
            'url': 'https://muse.ai/api/session?private', 'status': 401}})
        signals.observe('Network.loadingFailed', {'type': 'Script', 'errorText': 'private'})
        signals.observe('Network.webSocketCreated', {'requestId': 'private', 'url': 'wss://ws.muse.ai/private'})
        signals.observe('Network.webSocketHandshakeResponseReceived', {'requestId': 'private', 'response': {'status': 403}})
        signals.observe('Network.webSocketClosed', {'requestId': 'private'})
        signals.observe('Runtime.exceptionThrown', {'exceptionDetails': {'exception': {
            'className': 'private', 'description': 'ChunkLoadError: private'}}})
        assert signals.detail() == ' [session:401] [net-script:other] [ws-http:403] [ws:closed] [js:chunk]'
    if hasattr(Engine, "_ATTACHED_COUNT_JS"):
        count_script = Engine._ATTACHED_COUNT_JS
    else:
        tree = ast.parse((root / "engine.py").read_text())
        count_script = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                            and isinstance(n.value, str) and "if (!composer) return 0" in n.value)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = open(Path(home) / "chromium.log", "wb")
    proc = subprocess.Popen([shutil.which("chromium") or shutil.which("google-chrome"),
                             "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                             "--remote-allow-origins=*", "--remote-debugging-port=" + str(port),
                             "--user-data-dir=" + str(Path(home) / "browser"), "about:blank"],
                            stdout=log, stderr=log, start_new_session=True)
    session = requests.Session()
    session.trust_env = False
    page = None
    try:
        for _ in range(150):
            try:
                tabs = session.get(f"http://127.0.0.1:{port}/json/list", timeout=1).json()
                tab = next(x for x in tabs if x.get("type") == "page")
                page = CDP(tab["webSocketDebuggerUrl"], timeout=15)
                break
            except (requests.RequestException, StopIteration):
                time.sleep(.1)
        assert page, "fixture Chromium did not start"
        page.send("Page.enable")
        page.send("Runtime.enable")
        page.send('Page.navigate', {'url': f'http://127.0.0.1:{port}/json/version'})
        for _ in range(100):
            if page.js('!!(window.isSecureContext && document.body && document.readyState === "complete")') is True:
                break
            time.sleep(.02)
        assert page.js('!!crypto.subtle') is True
        def fixture(legacy=False, history_only=False):
            history = '<div class="chat-user-bubble"><button aria-label="Remove attachment"></button><input type="file"><img src="old.png"></div>'
            buttons = "" if history_only else '<button aria-label="Remove attachment"></button>' * 2
            if legacy:
                composer = '<form>' + buttons + '<div><textarea></textarea><input type="file" multiple><div data-testid="hatch-composer-placeholder-overlay"></div></div></form>'
            else:
                composer = '<section>' + buttons + '<div><textarea></textarea><input id="uploader" type="file" multiple></div></section>'
            html = '<main>' + history + composer + '</main>'
            page.js("document.body.innerHTML=" + json.dumps(html))
        fixture()
        observed = page.js(count_script)
        print(json.dumps({"case": "new_no_overlay_no_form", "count": observed}), flush=True)
        assert observed == 2, "new composer attachments not recognized"
        if not args.probe_only:
            fixture(legacy=True)
            assert page.js(count_script) == 2
            fixture(history_only=True)
            assert page.js(count_script) == 0, "history attachments counted as new uploads"
            fixture()
            engine = Engine(SimpleNamespace(profile_dir=home))
            engine.page = page
            engine._apply_cookies(page, {'hatch_sess': 'old'})

            def session_values():
                jar = page.send('Network.getCookies', {'urls': ['https://muse.ai/']})
                return [item['value'] for item in jar['result']['cookies'] if item['name'] == 'hatch_sess']

            assert session_values() == ['old']
            page.send('Network.setCookie', {'domain': '.muse.ai', 'path': '/', 'secure': True,
                                            'httpOnly': True, 'name': 'hatch_sess', 'value': 'new'})
            assert session_values() == ['new']
            page.send('Network.clearBrowserCookies')
            upload = Path(home) / "fixture.txt"
            upload.write_text("fixture file visible to the browser")
            engine._set_input_files([str(upload)])
            assert page.js("document.querySelector('#uploader').files.length") == 1
            page.js("window.changes=0; document.querySelector('#uploader').onchange=()=>window.changes++")
            engine._set_input_files([str(upload)])
            assert page.js('window.changes') == 1, 'same-file retry must trigger change'
            # Read content through CDP to detect inaccessible host /tmp paths under Snap.
            response = page.send("Runtime.evaluate", {
                "expression": "document.querySelector('#uploader').files[0].text()",
                "awaitPromise": True, "returnByValue": True})
            assert response["result"]["result"]["value"] == upload.read_text(), response
            assert page.js("document.querySelector('.chat-user-bubble input').files.length") == 0
            page.js('''document.querySelector('section').innerHTML = `
                <textarea></textarea><button title="Remove image"></button>
                <div role="button" aria-label="Xóa tệp đính kèm"></div>
                <button aria-label="Remove image background" hidden></button>
            `; document.querySelectorAll('button,[role=button]').forEach(btn=>btn.onclick=()=>btn.remove())''')
            assert page.js(count_script) == 2
            engine._clear_attachments()
            assert page.js(count_script) == 0
            assert page.js("document.querySelectorAll('.chat-user-bubble button').length") == 1
            assert page.js("document.querySelectorAll('section button[hidden]').length") == 1
            page.js('''document.body.innerHTML = `
                <form hidden><textarea></textarea><input type="file"></form>
                <section><textarea></textarea><input type="file" accept="video/*">
                <input type="file" accept=".png, image/jpeg" id="photo"></section>`;
                window.received = 0;
                document.querySelector('#photo').onchange = () => window.received++;
                document.querySelector('section textarea').onpaste = event => {
                    event.preventDefault();
                    const file = event.clipboardData.files[0];
                    file.text().then(text => {
                        if (text === 'synthetic' && file.type === 'image/png') {
                            const button = document.createElement('button');
                            button.title = 'Remove attachment';
                            button.setAttribute('aria-label', 'Close');
                            event.target.parentNode.appendChild(button);
                        }
                    });
                }''')
            engine._normalize_image = lambda value: (base64.b64encode(b'synthetic'), 'image/png')
            clock = [0.0]
            def advance(seconds):
                clock[0] += seconds
                time.sleep(.005)
            with patch.object(module, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=advance)):
                upload_info = engine._attach_images(['fixture'])
                shutil.rmtree(upload_info['dir'])
                assert page.js('window.received') == 1 and page.js(count_script) == 1
                assert page.js('Array.from(document.querySelectorAll("input"), node=>node.files.length)') == [0, 0, 1]
                page.js('''document.querySelector('section button').remove();
                    document.querySelector('section').insertAdjacentHTML('beforeend', '<img src="data:image/png;base64,eA==">')''')
                upload_info = engine._attach_images(['fixture'])
                shutil.rmtree(upload_info['dir'])
                assert page.js('window.received') == 2 and page.js(count_script) == 1
                page.js('''document.querySelector('section button').remove();
                    document.querySelector('section img').remove();
                    document.querySelector('section textarea').onpaste = event => {
                        event.preventDefault();
                        event.target.parentNode.insertAdjacentHTML('beforeend',
                            '<button title="Remove attachment"></button>'.repeat(2));
                    }''')
                try:
                    engine._attach_images(['fixture'])
                except module.MuseGenerationError as exc:
                    assert '[ref:unstable/paste]' in str(exc), exc
                else:
                    raise AssertionError('duplicate attachments accepted')
                png = page.js('''window.product = document.createElement('canvas');
                    const brush = product.getContext('2d');
                    brush.fillStyle = 'white'; brush.fillRect(0,0,300,150);
                    brush.fillStyle = '#109088'; brush.fillRect(90,20,120,110);
                    brush.fillStyle = '#102050'; brush.fillRect(120,5,60,15);
                    product.toDataURL().split(',')[1]''')
                engine._normalize_image = lambda value: (png, 'image/png')
                page.js('''document.body.innerHTML = `<form id="editor"><textarea></textarea></form>`;
                    window.pastes = 0;
                    document.querySelector('textarea').onpaste = () => window.pastes++;
                    setTimeout(() => {
                        document.body.insertAdjacentHTML('beforeend', '<input hidden type="file" form="editor" accept=".png">');
                        document.querySelector('input').onchange = () => document.querySelector('form')
                            .insertAdjacentHTML('beforeend', '<button title="Remove attachment"></button>');
                    }, 15)''')
                upload_info = engine._attach_images(['fixture'])
                shutil.rmtree(upload_info['dir'])
                assert page.js('window.pastes') == 0
                page.js('''document.body.innerHTML = `<form hidden><input type="file"></form>
                    <section><textarea></textarea><input type="file" accept="video/*"></section>`;
                    document.querySelector('textarea').onpaste = event => {
                        window.pastes++;
                        const file = event.clipboardData.files[0];
                        const section = event.target.parentNode;
                        if (file.type === 'image/png') setTimeout(() => {
                            const img = new Image();
                            img.src = product.toDataURL('image/jpeg', 0.75);
                            section.append(img);
                        }, 20);
                    }''')
                upload_info = engine._attach_images(['fixture'])
                shutil.rmtree(upload_info['dir'])
                assert len(upload_info['hashes']) == 2 and page.js('window.pastes') == 1
                assert page.js('Array.from(document.querySelectorAll("input"), node=>node.files.length)') == [0, 0]
                page.js('''document.querySelector('img').remove();
                    document.querySelector('textarea').onpaste = () => window.pastes++''')
                try:
                    engine._attach_images(['fixture'])
                except module.MuseGenerationError as exc:
                    assert '[ref:no-preview/paste]' in str(exc), exc
                    assert page.js('window.pastes') == 2
                else:
                    raise AssertionError('unconfirmed paste accepted')
                for settles in (True, False):
                    page.js('''document.body.innerHTML = '<main><nav></nav><section><textarea></textarea></section></main>';
                        window.pastes = 0;
                        window.editor = document.querySelector('textarea');
                        editor.onpaste = event => {
                            event.preventDefault();
                            window.pastes++;
                            const image = new Image();
                            image.src = URL.createObjectURL(event.clipboardData.files[0]);
                            editor.parentNode.append(image, image.cloneNode());
                            document.querySelector('nav').append(image.cloneNode());
                            editor.remove();
                        }''')
                    started = clock[0]
                    def settle_paste(seconds):
                        advance(seconds)
                        if clock[0] >= started + 30:
                            page.js("if (!editor.isConnected) document.querySelector('section').prepend(editor)")
                        if settles and clock[0] >= started + 31:
                            page.js("document.querySelector('section img + img')?.remove()")
                    with patch.object(module.time, 'sleep', settle_paste):
                        try:
                            upload_info = engine._attach_images(['fixture'])
                        except module.MuseGenerationError as exc:
                            assert not settles and '[ref:multiple/paste]' in str(exc) and 'no-composer' not in str(exc), exc
                        else:
                            shutil.rmtree(upload_info['dir'])
                            assert settles and engine._upload_status() == 'verified'
                    assert page.js('window.pastes') == 1
                for transition in ('replace', 'lost', 'wrong', 'viewer', 'dialog', 'unrelated', 'hidden', 'late'):
                    page.js('''document.body.innerHTML = `<section><textarea></textarea><input type="file"></section>`;
                        window.uploads = 0;
                        document.querySelector('textarea').onpaste = () => window.uploads++;
                        document.querySelector('input').onchange = event => {
                            window.uploads++;
                            const img = new Image();
                            img.src = URL.createObjectURL(event.target.files[0]);
                            event.target.parentNode.append(img);
                        }''')
                    phase = [0]
                    def rerender(seconds):
                        if phase[0] == 0 and page.js('window.uploads && window.__museReferenceAttempt?.status') == 'verified':
                            if transition in ('viewer', 'dialog', 'unrelated'):
                                page.js('''{
                                    const section = document.querySelector('section');
                                    section.inert = true;
                                    const dialog = document.createElement('dialog');
                                    if (%s !== 'dialog') dialog.setAttribute('data-hatch-media-lightbox','');
                                    dialog.innerHTML = '<button type="button" aria-label="Close">Close</button>';
                                    const image = section.querySelector('img').cloneNode();
                                    if (%s === 'unrelated') image.src = product.toDataURL();
                                    dialog.append(image);
                                    document.body.append(dialog);
                                    window.closes = 0;
                                    dialog.querySelector('button').onclick = () => {
                                        window.closes++;
                                        dialog.remove();
                                        section.inert = false;
                                    };
                                    dialog.showModal();
                                }''' % (json.dumps(transition), json.dumps(transition)))
                                phase[0] = 2
                                return advance(seconds)
                            if transition in ('hidden', 'late'):
                                page.js("document.querySelector('textarea').hidden = true")
                                phase[0] = 2
                                return advance(seconds)
                            page.js("document.querySelector('img').remove()")
                            phase[0] = 1
                        elif phase[0] == 1 and transition != 'lost':
                            page.js('''{ const replacement = new Image();
                                replacement.src = %s.toDataURL('image/jpeg', 0.75);
                                document.querySelector('section').append(replacement); }''' % (
                                    'product' if transition == 'replace' else "document.createElement('canvas')"))
                            phase[0] = 2
                        elif transition == 'late' and clock[0] > started + 30:
                            page.js("document.querySelector('textarea').hidden = false")
                        advance(seconds)
                    started = clock[0]
                    with patch.object(module.time, 'sleep', rerender):
                        try:
                            upload_info = engine._attach_images(['fixture'])
                        except module.MuseGenerationError as exc:
                            assert transition in ('wrong', 'lost', 'dialog', 'unrelated', 'hidden') and '[ref:unstable/' in str(exc), (transition, exc)
                            if transition in ('dialog', 'unrelated'):
                                assert '[state:no-composer/blocked-dialog]' in str(exc) and page.js('window.closes') == 0, exc
                            if transition == 'hidden':
                                assert '[state:no-composer/hidden-textarea]' in str(exc), exc
                        else:
                            shutil.rmtree(upload_info['dir'])
                            assert (transition, len(upload_info['hashes'])) in [('replace', 2), ('viewer', 1), ('late', 1)], (
                                transition, phase, len(upload_info['hashes']), engine._upload_status())
                            if transition == 'viewer':
                                assert page.js('window.closes') == 1
                    assert page.js('window.uploads') == 1
                accepted = ('blob', 'data', 'busy', 'thumbnail', 'jpeg')
                for mode in (*accepted, 'mismatch', 'multiple', 'alert', 'unreadable'):
                    page.js('''document.body.innerHTML = '<section><textarea></textarea><input type="file"></section>';
                        document.querySelector('input').onchange = event => {
                            const section = event.target.parentNode;
                            const mode = %s;
                            const img = new Image();
                            img.src = URL.createObjectURL(event.target.files[0]);
                            if (mode === 'data') img.src = product.toDataURL();
                            if (mode === 'jpeg') img.src = product.toDataURL('image/jpeg', 0.75);
                            if (mode === 'thumbnail' || mode === 'mismatch') {
                                const canvas = document.createElement('canvas');
                                canvas.width = 120; canvas.height = 60;
                                const context = canvas.getContext('2d');
                                context.drawImage(product, 0, 0, 120, 60);
                                if (mode === 'mismatch') {
                                    context.fillStyle = 'orange'; context.fillRect(36,8,48,44);
                                }
                                img.src = canvas.toDataURL('image/jpeg', 0.8);
                                event.target.value = '';
                            }
                            if (mode === 'unreadable') img.src = 'data:image/png;base64,eA==';
                            if (mode === 'multiple') section.append(img.cloneNode());
                            if (mode === 'busy') {
                                section.insertAdjacentHTML('beforeend', '<progress></progress><button title="Remove attachment"></button>');
                                setTimeout(() => section.querySelector('progress').remove(), 60);
                            }
                            if (mode === 'alert') section.insertAdjacentHTML('beforeend', '<div role="alert">failed</div>');
                            section.append(img);
                        }''' % json.dumps(mode))
                    try:
                        upload_info = engine._attach_images(['fixture'])
                    except module.MuseGenerationError as exc:
                        assert mode not in accepted and f'[ref:{mode}/wait]' in str(exc), (mode, exc)
                    else:
                        shutil.rmtree(upload_info['dir'])
                        assert mode in accepted and engine._composer_unsent(), mode
                        assert len(upload_info['hashes']) == (2 if mode in ('thumbnail', 'jpeg') else 1)
                engine._NEW_THREAD_URL = f'http://127.0.0.1:{port}/json/version'
                original_ready = engine._wait_ws_ready
                def wait_for_navigation(browser):
                    for _ in range(100):
                        if browser.js('!!document.body && document.readyState === "complete" && !window.__testOldDocument') is True:
                            return
                        time.sleep(.01)
                    raise AssertionError('navigation did not complete')

                def mount_fresh_editor(browser, timeout):
                    wait_for_navigation(browser)
                    browser.js('''document.body.innerHTML = '<section><textarea></textarea></section>';
                        window.pastes = 0;
                        document.querySelector('textarea').onpaste = event => {
                            event.preventDefault();
                            window.pastes++;
                            const image = new Image();
                            image.src = URL.createObjectURL(event.clipboardData.files[0]);
                            event.target.parentNode.append(image);
                            if (%s) event.target.remove();
                        }''' % json.dumps(repeated))
                    result = original_ready(browser, timeout)
                    browser.js('document.querySelector("textarea").disabled = true')
                    return result

                for state, markup in [('blocked-dialog', '<div role="dialog">Blocked</div>'),
                                      ('login', '<input type="password">'),
                                      ('alert-login', '<div role="alert">Session expired</div>'),
                                      ('alert-limit', '<div role="alert">Too many requests</div>'),
                                      ('alert-blocked', '<div role="alert">Blocked</div>'),
                                      ('alert-blocked', '<div role="alert">Verify your identity</div>'),
                                      ('alert-with-editor', '<section><textarea></textarea><div role="alert" aria-label="Unavailable"></div></section>'),
                                      ('thread-active', '<div class="hatch-chat-groupable-bubble"></div>')]:
                    page.js('document.body.innerHTML = ' + json.dumps(markup))
                    try:
                        engine._attach_images(['fixture'], recovery_deadline=clock[0] + 120)
                    except module.MuseGenerationError as exc:
                        assert f'[state:{state}]' in str(exc), exc
                    else:
                        raise AssertionError(f'{state} accepted')

                page.js('''delete window.__museReferenceAttempt;
                    document.body.innerHTML = '<div role="alert">Loading</div>';
                    history.replaceState(null,"","/json/version/")''')
                mounted_at = clock[0] + 3
                def delayed_editor(seconds):
                    advance(seconds)
                    if clock[0] >= mounted_at and not page.js('!!document.querySelector("textarea")'):
                        page.js('''document.body.innerHTML = '<section><textarea></textarea><input type="file"><div role="alert"> </div><div role="alert" id="__next-route-announcer__">New thread</div></section>';
                            document.querySelector('input').onchange = event => {
                                const image = new Image();
                                image.src = URL.createObjectURL(event.target.files[0]);
                                event.target.parentNode.append(image);
                            }''')
                with patch.object(engine, 'ensure_page'), patch.object(engine, 'reset_thread'), \
                     patch.object(engine, '_generate_attached', return_value={'ok': True}) as submit:
                    with patch.object(module.time, 'sleep', delayed_editor):
                        assert engine.generate({}, 'synthetic', timeout=30) == {'ok': True}
                    assert clock[0] >= mounted_at and engine._reference_page_state() == 'ready'
                    submit.assert_called_once()
                    page.js('document.body.innerHTML = \'<input type="password">\'')
                    try:
                        engine.generate({}, 'synthetic', timeout=30)
                    except module.MuseGenerationError as exc:
                        assert '[ref:before-send] [state:login]' in str(exc), exc
                    else:
                        raise AssertionError('sent on login page')
                    submit.assert_called_once()
                    page.js('window.__testOldDocument = true; document.body.innerHTML = ""')
                    def mount_after_reload(browser, timeout):
                        wait_for_navigation(browser)
                        browser.js('document.body.innerHTML = "<section><textarea></textarea></section>"')
                        return True
                    with patch.object(engine, '_wait_ws_ready', side_effect=mount_after_reload) as reload_ready:
                        assert engine.generate({}, 'synthetic', timeout=30) == {'ok': True}
                        reload_ready.assert_called_once()
                        assert submit.call_count == 2
                engine.cfg.media_dir = home
                page.send('Emulation.setFocusEmulationEnabled', {'enabled': True})
                with patch.object(engine, 'ensure_page'), patch.object(engine, 'reset_thread'), \
                     patch.object(engine, '_wait_attachment', side_effect=RuntimeError('after-send')):
                    for blocked in (False, True):
                        page.js('''window.sent = []; window.remount = false;
                            document.body.innerHTML = '<section><textarea></textarea><button>Send</button></section>';
                            document.querySelector('button').onclick = () => window.sent.push(document.querySelector('textarea').value);
                            document.querySelector('textarea').focus = function() {
                                HTMLTextAreaElement.prototype.focus.call(this);
                                this.remove(); window.remount = 3;
                            }''')
                        def remount(seconds):
                            advance(seconds)
                            if page.js('window.remount && --window.remount === 0'):
                                page.js('''window.remount = false;
                                    document.querySelector('section').insertAdjacentHTML('afterbegin',
                                        '<textarea></textarea>%s')''' % ('<input type="password">' if blocked else ''))
                        with patch.object(module.time, 'sleep', remount):
                            try:
                                engine.generate({}, 'synthetic', timeout=30)
                            except module.MuseGenerationError as exc:
                                assert blocked and '[state:login]' in str(exc), exc
                                assert page.js('document.querySelector("textarea").value') == ''
                            except RuntimeError as exc:
                                assert not blocked and str(exc) == 'after-send', exc
                            else:
                                raise AssertionError('unexpected generation result')
                        assert page.js('window.remount') == 0
                        assert page.js('window.sent') == ([] if blocked else ['synthetic'])
                page.send('Emulation.setFocusEmulationEnabled', {'enabled': False})
                page.js('document.body.innerHTML = \'<div role="alert">Loading</div>\'')
                mounted_at = clock[0] + 3
                with patch.object(module.time, 'sleep', delayed_editor), \
                     patch.object(engine, '_normalize_image', return_value=(png, 'image/png')):
                    upload_info = engine._attach_images(['fixture'], recovery_deadline=clock[0] + 120)
                    shutil.rmtree(upload_info['dir'])
                    assert page.js('document.querySelector("input").files.length') == 1

                page.js('document.querySelector("textarea")?.remove(); document.body.insertAdjacentHTML("beforeend", \'<div role="alert">Unavailable</div>\')')
                assert engine._reference_page_state() == 'alert-in-use'
                assert '[composer:file]' in engine._reference_alert_detail()
                assert not engine._restore_reference_page(clock[0] + 120, None, before_upload=True)
                page.js('history.replaceState(null,"","/json/version"); window.__testOldDocument = true; delete window.__museReferenceAttempt; document.body.innerHTML = \'<div role="alert">Unavailable</div>\'')
                with patch.object(page, 'send', wraps=page.send) as commands, \
                     patch.object(engine, '_wait_ws_ready', return_value=False), \
                     patch.object(engine, '_upload_reference_files') as upload:
                    def keep_alert(browser, timeout):
                        wait_for_navigation(browser)
                        browser.js('console.error(new TypeError("private-fixture"))')
                        browser.js('document.body.innerHTML = \'<div role="alert">Unavailable</div>\'')
                    engine._wait_ws_ready.side_effect = keep_alert
                    try:
                        engine._attach_images(['fixture'], recovery_deadline=clock[0] + 120)
                    except module.MuseGenerationError as exc:
                        assert '[ref:restore] [state:alert-no-editor]' in str(exc), exc
                        assert '[retry:skipped] [phase:before-upload]' in str(exc), exc
                        assert '[js:TypeError]' in str(exc) and 'private-fixture' not in str(exc), exc
                        assert page._observer is None
                    else:
                        raise AssertionError('persistent alert accepted')
                    assert sum(call.args[0] in ('Page.navigate', 'Page.reload') for call in commands.call_args_list) == 1
                    commands.assert_any_call('Page.reload', {'ignoreCache': True})
                    page.js('window.__testOldDocument = true; window.__museReferenceAttempt = {}; document.body.innerHTML = ""')
                    try:
                        engine._restore_reference_page(clock[0] + 120, None)
                    except module.MuseGenerationError as exc:
                        assert '[retry:skipped] [phase:after-upload]' in str(exc), exc
                        assert page._observer is None
                    else:
                        raise AssertionError('post-upload alert accepted')
                    upload.assert_not_called()

                boundary = ('<main data-hatch-shell-hydration-state="hydrated">'
                            '<div role="alert" class="flex items-center justify-center">'
                            '<h2>We couldn’t load this thread</h2>{}</div></main>')
                retry = '<button>Try again</button>'
                for content in [retry, retry + '<a href="#">Log out</a>', '<a href="#">Retry</a>',
                                '<button aria-label="Submit">Retry</button>', '<form>' + retry + '</form>',
                                'Image generation failed' + retry, '<progress></progress>' + retry,
                                'Verify identity' + retry, '<button disabled>Retry</button>']:
                    page.js('window.clicks = 0; document.body.innerHTML = ' + json.dumps(boundary.format(content)) +
                            '; document.querySelector("div").onclick = event => {event.preventDefault(); window.clicks++}')
                    assert engine._reference_page_state() != 'reconnecting'
                    assert engine._reference_page_state(fresh=True) != 'reconnecting'
                    assert page.js('window.clicks') == 0
                    if content != retry:
                        assert engine._reference_page_state(fresh=True, reconnect=True) != 'reconnecting', content
                        assert page.js('window.clicks') == 0
                        continue
                    try:
                        engine._wait_reference_page(clock[0] + 60, None, 'restore', reconnect=True)
                    except module.MuseGenerationError as exc:
                        assert '[surface:boundary] [action:retry]' in str(exc) and 'thread' not in str(exc), exc
                        assert '[retry:clicked]' in str(exc), exc
                    else:
                        raise AssertionError('persistent retry accepted')
                    assert page.js('window.clicks') == 1
                    page.js('''window.clicks = 0; document.querySelector('button').onclick = () => {
                        document.body.innerHTML = '<section><textarea></textarea></section>';
                    }''')
                    assert engine._wait_reference_page(clock[0] + 60, None, 'restore', reconnect=True)
                    assert page.js('window.clicks') == 1

                for message, label, expected in [('Connection lost', 'Resend', 'alert-network'),
                                                 ('Disconnected while sending', 'Reconnect', 'alert-network'),
                                                 ('Session expired', 'Reconnect', 'alert-login'),
                                                 ('Service unavailable', 'Reconnect', 'alert-service'),
                                                 ('Unavailable', 'Retry', 'alert-action'),
                                                 ('Failed to connect', 'Reconnect', 'reconnecting')]:
                    markup = f'<div role="alert">{message}<button>{label}</button></div>'
                    page.js('window.clicks = 0; document.body.innerHTML = ' + json.dumps(markup) +
                            '; document.querySelector("button").onclick = () => window.clicks++')
                    assert engine._reference_page_state() != 'reconnecting'
                    assert page.js('window.clicks') == 0
                    assert engine._reference_page_state(fresh=True, reconnect=True) == expected
                    assert page.js('window.clicks') == int(expected == 'reconnecting')

                page.js('window.clicks = 0')
                started = clock[0]
                def slow_start(seconds):
                    advance(seconds)
                    if clock[0] - started > 15:
                        page.js('document.body.innerHTML = "<section><textarea></textarea></section>"')
                    elif clock[0] - started > 2:
                        page.js('document.body.innerHTML = \'<div role="alert">Starting workspace</div>\'')
                with patch.object(module.time, 'sleep', slow_start):
                    assert engine._wait_reference_page(started + 60, None, 'restore', reconnect=True)
                assert page.js('window.clicks') == 1

                for extra in ['<input>', '<progress></progress>', '<img src="data:image/png,">',
                              'Quota exceeded', 'Upload failed', '<form></form>', 'Verify identity']:
                    page.js('window.__museReferenceAttempt = {detached:true}; document.body.innerHTML = ' +
                            json.dumps(boundary.format(extra + retry)))
                    assert not engine._restore_reference_page(clock[0] + 120, None), extra
                    assert engine._reference_alert_detail() == ' [surface:boundary] [action:retry] [composer:detached]'

                for missing, repeated in (('Unavailable', False), ('Failed to fetch', False), ('', False), (None, False), (None, True), ('boundary', False)):
                    page.js('window.__testOldDocument = true; delete window.__museReferenceAttempt')
                    page.js('''document.body.innerHTML = '<section><textarea></textarea><input type="file"></section>';
                        document.querySelector('input').onchange = event => {
                            const image = new Image();
                            image.src = URL.createObjectURL(event.target.files[0]);
                            event.target.parentNode.append(image);
                        }''')
                    if missing is not None and missing != 'boundary':
                        page.js('document.body.innerHTML = ' + json.dumps(f'<div role="alert">{missing}</div>'))
                    def lose_editor(seconds):
                        page.js('if (document.querySelector("textarea:disabled")) document.querySelector("textarea").disabled = false')
                        if missing == 'boundary':
                            page.js('if (document.querySelector("input")?.files.length && window.__museReferenceAttempt?.status === "verified") document.body.innerHTML = ' + json.dumps(boundary.format(retry)))
                        else:
                            page.js('''if (document.querySelector('input')?.files.length && window.__museReferenceAttempt?.status === 'verified') document.querySelector('textarea')?.remove()''')
                        advance(seconds)
                    with patch.object(engine, '_wait_ws_ready', side_effect=mount_fresh_editor) as ready, \
                         patch.object(module.time, 'sleep', lose_editor), \
                         patch.object(engine, '_normalize_image', return_value=(png, 'image/png')) as normalize:
                        try:
                            upload_info = engine._attach_images(['fixture'], recovery_deadline=clock[0] + 120)
                        except module._LostReferenceComposer as exc:
                            assert repeated and '[restore:retried]' in str(exc), exc
                        else:
                            shutil.rmtree(upload_info['dir'])
                            assert not repeated and page.js('window.__museReferenceAttempt.status') == 'verified'
                        assert ready.call_count == normalize.call_count == page.js('window.pastes') == 1
                        if repeated:
                            assert not engine._restore_reference_page(clock[0], None)
                            assert not engine._restore_reference_page(clock[0] + 120, SimpleNamespace(is_set=lambda: True))
                            page.js('document.body.insertAdjacentHTML("beforeend", \'<div role="alert">Blocked</div>\')')
                            assert not engine._restore_reference_page(clock[0] + 120, None)
                            assert ready.call_count == 1
                assert not list(Path(home).glob('muse2api-refs-*'))
            print("PASS: old/new layouts, history exclusion, correct input and actual file bytes", flush=True)
    finally:
        if page:
            try:
                page.send("Browser.close")
            except Exception:
                pass  # Browser may close the CDP socket before acknowledging.
            page.close()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(.2)
        log.close()
