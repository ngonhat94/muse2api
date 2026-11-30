"""Offline Page publishing including remote ambiguity and render completion."""

import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from urllib.parse import urlparse, parse_qs

from fastapi import HTTPException
from fastapi.testclient import TestClient
import app
from facebook_pages import Facebook, Meta
from protection import AccountCipher


class FakeMeta(Meta):
    def __init__(self):
        self.app = "12"
        self.secret = "fixture"
        self.redirect = "https://dev.invalid/public/facebook/callback"
        self.sent = []
        self.lost = False

    def pages(self, code):
        assert code == "synthetic"
        return [dict(id="123", name="Page dev", token="offline-page-token")], "synthetic-user"

    def upload(self, page, token, handle, body, remember, check):
        check()
        assert token == "offline-page-token"
        self.sent.append(handle.read())
        remember("456")
        if self.lost:
            raise RuntimeError("Uncertain finish")

    def published(self, vid, token):
        return "https://www.facebook.com/watch/?v=" + vid


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app)
        self.admin = {"Authorization": "Bearer " + app.CFG.api_key}
        user = self.client.post("/admin/users", headers=self.admin, json={"label": "Facebook dev"}).json()
        self.owner = user["user"]["id"]
        self.auth = {"Authorization": "Bearer " + user["api_key"]}
        db = app.VIDEO_PROJECTS
        self.p = db.create(self.owner, dict(title="Bình minh", idea="Bình minh trên sông."))
        self.path = "/v1/video-projects/" + self.p["id"] + "/facebook"
        self.fake = FakeMeta()
        self.fb = Facebook(db, app.store, app.OutstandingJob, AccountCipher(), self.fake)
        swap = patch.object(app, "FACEBOOK", self.fb)
        swap.start()
        self.addCleanup(swap.stop)
        login = self.client.post("/v1/facebook/connect", headers=self.auth).json()["url"]
        state = parse_qs(urlparse(login).query)["state"][0]
        ticket = self.client.get(
            "/public/facebook/callback", params=dict(code="synthetic", state=state)
        ).text.splitlines()[-1]
        self.assertEqual(
            self.client.post("/v1/facebook/pair", headers=self.admin, json=dict(ticket=ticket)).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/v1/facebook/pair", headers=self.auth, json=dict(ticket=ticket)).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/v1/facebook/pair", headers=self.auth, json=dict(ticket=ticket)).status_code,
            400,
        )
        self.body = dict(
            request_id=str(uuid.uuid4()),
            page="123",
            source="next",
            title="Bình minh",
            description="Trên sông #BìnhMinh",
        )

    def test_page_check_is_read_only(self):
        path = "/v1/facebook/pages/123/check"
        valid = dict(
            app_id="12",
            profile_id="123",
            is_valid=True,
            scopes=["pages_show_list", "pages_read_engagement", "pages_manage_posts"],
        )
        admin_state = app.VIDEO_PROJECTS.path.read_bytes()
        self.assertEqual(self.client.get(path, headers=self.admin).status_code, 404)
        self.assertEqual(self.client.get(path).status_code, 401)
        for debug, tasks, expected in [
            (valid, ["CREATE_CONTENT"], "ready"),
            (valid, [], "missing_permission"),
            (dict(valid, is_valid=False), [], "expired"),
            (
                dict(valid, granular_scopes=[dict(scope="pages_manage_posts", target_ids=["987"])]),
                [],
                "missing_permission",
            ),
            (dict(valid, app_id="34"), [], "unverified"),
        ]:
            with patch.object(
                self.fake,
                "call",
                side_effect=[{"data": debug}, {"data": [dict(id="123", name="Trang thử", tasks=tasks)]}],
            ) as calls:
                res = self.client.get(path, headers=self.auth)
                self.assertEqual(res.json()["status"], expected)
                self.assertGreater(res.json()["checked_at"], 0)
                self.assertNotIn("synthetic-user", res.text)
                self.assertTrue(all(c.args[0] == "GET" for c in calls.call_args_list))
        self.assertEqual(app.VIDEO_PROJECTS.path.read_bytes(), admin_state)
        self.assertNotIn(b"synthetic-user", admin_state)
        self.assertEqual(self.fake.sent, [])
        self.fb.links[self.owner].pop("user_grant")
        with patch.object(self.fake, "call", return_value={"data": valid}):
            self.assertEqual(self.client.get(path, headers=self.auth).json()["status"], "reconnect")
        with patch.object(self.fake, "call", side_effect=HTTPException(502)):
            self.assertEqual(self.client.get(path, headers=self.auth).json()["status"], "unverified")

    def test_auto_render_and_reconcile(self):
        self.assertEqual(self.client.get(self.path, headers=self.admin).status_code, 404)
        self.assertEqual(self.client.post(self.path, json=self.body).status_code, 401)
        first = self.client.post(self.path, json=self.body, headers=self.auth)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertNotIn("offline-page-token", first.text)
        self.assertNotIn("offline-page-token", app.VIDEO_PROJECTS.path.read_text())
        self.assertEqual(
            self.client.post(
                self.path, json=dict(self.body, title="Different"), headers=self.auth
            ).status_code,
            409,
        )
        db = app.VIDEO_PROJECTS
        p = db.owned(self.owner, self.p["id"])
        name = uuid.uuid4().hex + ".mp4"
        app.store.write_media(name, b"synthetic-mp4", self.owner)
        p.update(
            script_approved=True,
            script="Kịch bản",
            scenes=[
                dict(
                    order=0,
                    approved=True,
                    duration=3,
                    selected_attempt_id="take",
                    attempts=[dict(id="take", status="completed", media_id=name)],
                )
            ],
        )
        db.render(
            self.owner,
            p["id"],
            dict(request_id=str(uuid.uuid4()), revision=p["revision"]),
            lambda *_: name,
            lambda _: True,
        )
        for thread in db.threads:
            thread.join(3)
        self.fake.lost = True
        self.fb.tick()
        self.assertEqual(self.fake.sent, [b"synthetic-mp4"])
        self.assertEqual(
            self.client.post(self.path, json=self.body, headers=self.auth).json()["jobs"][0]["status"],
            "uncertain",
        )
        with patch("facebook_pages.time.time", return_value=time.time() + 61):
            self.fb.tick()
        self.assertEqual(self.fake.sent, [b"synthetic-mp4"])
        self.assertEqual(
            self.client.get(self.path, headers=self.auth).json()["jobs"][0]["status"], "published"
        )

    def test_schedule_cancel_and_foreign_source(self):
        self.assertEqual(
            self.client.post(
                self.path, json=dict(self.body, source="foreign.mp4"), headers=self.auth
            ).status_code,
            409,
        )
        response = self.client.post(
            self.path, json=dict(self.body, when=int(time.time()) + 3600), headers=self.auth
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            self.client.delete(self.path + "/" + self.body["request_id"], headers=self.auth).status_code, 200
        )
        self.fb.tick()
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(self.client.delete("/v1/facebook/connect", headers=self.auth).status_code, 200)
        self.assertEqual(self.client.get(self.path, headers=self.auth).json()["pages"], [])

    def test_scheduled_vietsub_waits_for_time_and_keeps_exact_bytes(self):
        db = app.VIDEO_PROJECTS
        pid = self.p["id"]
        name = uuid.uuid4().hex + ".mp4"
        sub = uuid.uuid4().hex + ".mp4"
        app.store.write_media(name, b"original", self.owner)
        app.store.write_media(sub, b"subtitled", self.owner)
        db.owned(self.owner, pid)["render"] = dict(id=pid, status="completed", outdated=False)
        db.data.setdefault("render_media", {})[pid] = name
        db.data.setdefault("vietsub_jobs", {})[self.owner + ":" + str(uuid.uuid4())] = dict(
            status="completed",
            media_id=name,
            output=sub,
            srt="1\n00:00:00,000 --> 00:00:01,000\nKhám phá thiên nhiên.",
        )
        view = self.client.get(self.path, headers=self.auth).json()
        self.assertIn("Khám phá thiên nhiên", view["sources"][-1]["copy"]["description"])
        when = int(time.time()) + 60
        body = dict(self.body, source=sub, when=when)
        self.assertEqual(self.client.post(self.path, json=body, headers=self.auth).status_code, 202)
        self.fb.tick()
        self.assertFalse(self.fake.sent)
        with patch("facebook_pages.time.time", return_value=when + 1):
            self.fb.tick()
            self.fb.tick()
        self.assertEqual(self.fake.sent, [b"subtitled"])
        self.assertEqual(
            self.client.post(
                self.path, json=dict(body, when=0, request_id=str(uuid.uuid4())), headers=self.auth
            ).status_code,
            409,
        )

    def test_meta_transfer_exact_ranges(self):
        meta = Meta()
        with tempfile.TemporaryFile() as f:
            f.write(b"abcdef")
            f.seek(0)
            with patch.object(
                meta,
                "call",
                side_effect=[
                    dict(video_id="123", upload_session_id="s", start_offset="0", end_offset="3"),
                    dict(start_offset="3", end_offset="6"),
                    dict(start_offset="6", end_offset="6"),
                    dict(success=True),
                ],
            ) as call:
                remember = Mock()
                meta.upload("123", "dummy", f, self.body, remember, lambda: None)
                remember.assert_called_once_with("123")
                self.assertEqual(
                    [
                        c.kwargs["files"]["video_file_chunk"][1]
                        for c in call.call_args_list
                        if "files" in c.kwargs
                    ],
                    [b"abc", b"def"],
                )
                self.assertEqual(call.call_args_list[-1].kwargs["data"]["upload_phase"], "finish")


if __name__ == "__main__":
    unittest.main()
