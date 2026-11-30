"""Facebook Page OAuth and owner-bound, one-shot project publication."""

import hashlib
import os
import re
import secrets
import threading
import time
import uuid
from urllib.parse import urlencode, urlsplit

import requests
from fastapi import HTTPException
from pydantic import BaseModel, Field

VERSION = "v27.0"
GRAPH = f"https://graph.facebook.com/{VERSION}"
VIDEO = f"https://graph-video.facebook.com/{VERSION}"
SCOPE = "pages_show_list,pages_read_engagement,pages_manage_posts"
DIGITS = re.compile(r"[0-9]{1,40}\Z")
ACTIVE = {"waiting", "scheduled", "uploading", "checking", "uncertain"}


class Publish(BaseModel):
    model_config = {"extra": "forbid"}
    request_id: uuid.UUID
    page: str = Field(pattern=r"^[0-9]{1,40}$")
    source: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)
    when: int = Field(default=0, ge=0)


class MetaReadError(HTTPException):
    def __init__(self, code=None):
        super().__init__(502, "Facebook did not confirm the request")
        self.graph_code = code


class Meta:
    def __init__(self):
        self.app = os.getenv("MUSE_META_APP_ID", "")
        self.secret = os.getenv("MUSE_META_APP_SECRET", "")
        self.redirect = os.getenv("MUSE_META_REDIRECT_URI", "")

    def available(self):
        url = urlsplit(self.redirect)
        return bool(
            DIGITS.fullmatch(self.app)
            and self.secret
            and url.scheme == "https"
            and url.hostname
            and not url.username
            and not url.query
            and not url.fragment
            and url.path.endswith("/public/facebook/callback")
        )

    def login(self, state):
        query = urlencode(
            dict(
                client_id=self.app, redirect_uri=self.redirect, state=state, response_type="code", scope=SCOPE
            )
        )
        return f"https://www.facebook.com/{VERSION}/dialog/oauth?{query}"

    @staticmethod
    def call(method, url, token=None, **kwargs):
        headers = {"Authorization": "Bearer " + token} if token else {}
        try:
            response = requests.request(
                method, url, headers=headers, timeout=(5, 60), allow_redirects=False, **kwargs
            )
            data = response.json()
            if response.status_code != 200 or (isinstance(data, dict) and "error" in data):
                error = data.get("error") if isinstance(data, dict) else None
                raise MetaReadError(error.get("code") if isinstance(error, dict) else None)
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, requests.RequestException):
            raise HTTPException(502, "Facebook did not confirm the request") from None

    def pages(self, code):
        fields = dict(client_id=self.app, client_secret=self.secret)
        access = self.call(
            "GET", GRAPH + "/oauth/access_token", params=dict(fields, code=code, redirect_uri=self.redirect)
        )["access_token"]
        access = self.call(
            "GET",
            GRAPH + "/oauth/access_token",
            params=dict(fields, grant_type="fb_exchange_token", fb_exchange_token=access),
        )["access_token"]
        pages = []
        for page in self.accounts(access, "id,name,tasks,access_token"):
            if (
                "CREATE_CONTENT" in page.get("tasks", [])
                and DIGITS.fullmatch(page["id"])
                and page.get("access_token")
            ):
                pages.append(dict(id=page["id"], name=page["name"], token=page["access_token"]))
        return pages, access

    def accounts(self, access, fields):
        params = dict(fields=fields, limit=100)
        for _ in range(10):
            result = self.call("GET", GRAPH + "/me/accounts", access, params=params)
            yield from result["data"]
            paging = result.get("paging", {})
            if not paging.get("next"):
                return
            params["after"] = paging["cursors"]["after"]
        raise HTTPException(422, "Too many Facebook Pages")

    def check_page(self, page, user_access):
        pid = page["id"]
        try:
            debug = self.call(
                "GET",
                GRAPH + "/debug_token",
                self.app + "|" + self.secret,
                params={"input_token": page["token"]},
            ).get("data", {})
            if debug.get("is_valid") is False or any(
                0 < int(debug.get(k) or 0) <= time.time() for k in ("expires_at", "data_access_expires_at")
            ):
                return "expired", page["name"]
            if (
                debug.get("is_valid") is not True
                or str(debug.get("app_id")) != self.app
                or not isinstance(debug.get("scopes"), list)
            ):
                return "unverified", page["name"]
            identity = debug.get("profile_id")
            if identity is None:
                identity = self.call("GET", GRAPH + "/me", page["token"], params={"fields": "id"}).get("id")
            if str(identity) != pid:
                return "unverified", page["name"]
            required = set(SCOPE.split(","))
            if not required.issubset(debug["scopes"]) or any(
                grant.get("scope") in required
                and "target_ids" in grant
                and pid not in {str(x) for x in grant["target_ids"]}
                for grant in debug.get("granular_scopes", [])
            ):
                return "missing_permission", page["name"]
        except (HTTPException, AttributeError, ValueError, TypeError):
            return "unverified", page["name"]
        if not user_access:
            return "reconnect", page["name"]
        try:
            for row in self.accounts(user_access, "id,name,tasks"):
                if row["id"] == pid:
                    if not isinstance(row.get("tasks"), list):
                        return "unverified", page["name"]
                    return ("ready" if "CREATE_CONTENT" in row["tasks"] else "missing_permission"), row[
                        "name"
                    ]
            return "missing_permission", page["name"]
        except MetaReadError as err:
            if err.graph_code == 190:
                return "expired", page["name"]
            if err.graph_code in (10, 200):
                return "missing_permission", page["name"]
        except (HTTPException, KeyError, TypeError):
            pass
        return "unverified", page["name"]

    def upload(self, page, token, handle, body, record_id, check):
        size = os.fstat(handle.fileno()).st_size
        if not 0 < size <= 512 * 1024**2:
            raise ValueError("Unsupported MP4 size")
        url = f"{VIDEO}/{page}/videos"
        check()
        result = self.call("POST", url, token, data=dict(upload_phase="start", file_size=size))
        video_id = str(result["video_id"])
        if not DIGITS.fullmatch(video_id):
            raise ValueError("Invalid remote ID")
        record_id(video_id)
        session = result["upload_session_id"]
        cursor = 0
        while cursor < size:
            start, end = int(result["start_offset"]), int(result["end_offset"])
            if start != cursor or not start < end <= min(size, start + 64 * 1024**2):
                raise ValueError("Invalid upload offsets")
            chunk = handle.read(end - start)
            if len(chunk) != end - start:
                raise ValueError("Source changed")
            check()
            result = self.call(
                "POST",
                url,
                token,
                data=dict(upload_phase="transfer", upload_session_id=session, start_offset=start),
                files={"video_file_chunk": ("chunk", chunk, "application/octet-stream")},
            )
            cursor = end
        check()
        result = self.call(
            "POST",
            url,
            token,
            data=dict(
                upload_phase="finish",
                upload_session_id=session,
                published="true",
                title=body["title"],
                description=body["description"],
            ),
        )
        if result.get("success") is not True:
            raise ValueError("Unconfirmed finish")

    def published(self, video, token):
        data = self.call("GET", f"{GRAPH}/{video}", token, params=dict(fields="status,permalink_url"))
        phase = data.get("status", {}).get("publishing_phase", {})
        if phase.get("status") == "complete" and phase.get("publish_status") == "published":
            return f"https://www.facebook.com/watch/?v={video}"
        return None


def copy_for(project, captions=""):
    title = project["title"].strip()[:200]
    spoken = " ".join(s.get("narration", "") for s in project["scenes"])
    text = captions or spoken or project["script"] or project["idea"]
    text = " ".join(text.split())[:900].rsplit(" ", 1)[0] if len(text) > 900 else " ".join(text.split())
    words = re.findall(r"[^\W_]+", title, re.UNICODE)
    tag = "".join(w.capitalize() for w in words[:5])
    tags = [tag] if tag else []
    subject = f"{title} {text}".casefold()
    for phrase, hashtag in [
        ("du lịch", "DuLịch"),
        ("ẩm thực", "ẨmThực"),
        ("thiên nhiên", "ThiênNhiên"),
        ("động vật", "ĐộngVật"),
        ("khám phá", "KhámPhá"),
        ("lịch sử", "LịchSử"),
    ]:
        if phrase in subject and hashtag not in tags:
            tags.append(hashtag)
    hashtags = " ".join("#" + word for word in tags[:3])
    return dict(title=title, description="\n\n".join(x for x in (text or title, hashtags) if x))


class Facebook:
    def __init__(self, db, store, reserve, cipher, meta=None):
        self.db, self.store, self.reserve, self.cipher = db, store, reserve, cipher
        self.meta = meta or Meta()
        self.links = db.data.setdefault("facebook_accounts", {})
        self.jobs = db.data.setdefault("facebook_publications", {})
        self.pending = {}
        self.runner = threading.Lock()
        for job in self.jobs.values():
            if job["status"] == "uploading":
                job["status"] = "uncertain"
                db.save()

    def begin(self, owner, version):
        if not self.meta.available():
            raise HTTPException(503, "Facebook app is not configured")
        with self.db.lock:
            now = time.monotonic()
            self.pending = {
                k: v for k, v in self.pending.items() if v["expires"] > now and v["owner"] != owner
            }
            if len(self.pending) >= 128:
                raise HTTPException(429, "Too many connections in progress")
            state = secrets.token_urlsafe(32)
            self.pending[state] = dict(owner=owner, version=version, expires=now + 600)
            return self.meta.login(state)

    def callback(self, state, code):
        with self.db.lock:
            entry = self.pending.get(state)
            if (
                not entry
                or entry["expires"] <= time.monotonic()
                or entry.get("received")
                or not 0 < len(code) <= 4096
            ):
                raise HTTPException(400, "Expired Facebook login")
            ticket = secrets.token_urlsafe(18)
            entry.update(received=True, code=code, ticket=hashlib.sha256(ticket.encode()).digest())
            return ticket

    def connect(self, owner, version, ticket):
        digest = hashlib.sha256(ticket.encode()).digest()
        with self.db.lock:
            state = next(
                (
                    k
                    for k, e in self.pending.items()
                    if e["owner"] == owner
                    and e["version"] == version
                    and e["expires"] > time.monotonic()
                    and secrets.compare_digest(e.get("ticket", b""), digest)
                ),
                None,
            )
            if not state:
                raise HTTPException(400, "Invalid or expired connection code")
            entry = self.pending[state]
            code = entry.pop("code")
            entry.pop("ticket")
        pages, user_access = self.meta.pages(code)
        if not pages:
            raise HTTPException(403, "No Facebook Page with content creation permission")
        authority = self.reserve(owner, version)
        try:
            with self.db.lock:
                authority.check()
                if self.pending.get(state) is not entry or entry["expires"] <= time.monotonic():
                    raise HTTPException(409, "Facebook connection superseded")
                self.pending.pop(state)
                self.links[owner] = dict(
                    version=version,
                    pages=self.cipher.encode(pages),
                    user_grant=self.cipher.encode([{"access": user_access}]),
                )
                self.db.save()
        finally:
            authority.release()

    def pages(self, owner, version):
        item = self.links.get(owner)
        return self.cipher.decode(item["pages"]) if item and item["version"] == version else []

    def check_page(self, owner, version, pid):
        if not self.meta.available():
            raise HTTPException(503, "Facebook app is not configured")
        with self.db.lock:
            page = next((p for p in self.pages(owner, version) if p["id"] == pid), None)
            if not page:
                raise HTTPException(404, "Linked Page not found")
            link = self.links[owner]
            grant = link.get("user_grant")
            access = self.cipher.decode(grant)[0]["access"] if grant else None
        authority = self.reserve(owner, version)
        try:
            authority.check()
            status, name = self.meta.check_page(page, access)
            with self.db.lock:
                authority.check()
                if self.links.get(owner) is not link:
                    raise HTTPException(409, "Facebook connection changed")
                return dict(id=pid, name=name, status=status, checked_at=int(time.time()))
        finally:
            authority.release()

    def disconnect(self, owner):
        with self.db.lock:
            self.links.pop(owner, None)
            self.pending = {k: v for k, v in self.pending.items() if v["owner"] != owner}
            for j in self.jobs.values():
                if j["owner"] == owner and j["status"] in ("waiting", "scheduled"):
                    j["status"] = "cancelled"
            self.db.save()

    def sources(self, owner, p):
        options = [dict(id="next", label="Lần xuất MP4 kế tiếp")]
        render = p.get("render") or {}
        mid = self.db.render_media(owner, p["id"])
        if not mid or render.get("outdated") or self.store.media_owner(mid) != owner:
            return options
        options.append(dict(id=mid, label="MP4 đã xuất"))
        for key, j in self.db.data.get("vietsub_jobs", {}).items():
            if (
                key.startswith(owner + ":")
                and j["media_id"] == mid
                and j["status"] == "completed"
                and self.store.media_owner(j["output"]) == owner
            ):
                lines = [
                    line
                    for line in j["srt"].splitlines()
                    if line and not line.isdigit() and "-->" not in line
                ]
                options.append(
                    dict(id=j["output"], label="Vietsub · " + j["output"], copy=copy_for(p, " ".join(lines)))
                )
        return options

    def view(self, owner, version, pid):
        with self.db.lock:
            p = self.db.owned(owner, pid)
            jobs = [j for j in self.jobs.values() if j["owner"] == owner and j["pid"] == pid]
            return dict(
                available=self.meta.available(),
                supports_page_check=True,
                pages=[dict(id=a["id"], name=a["name"]) for a in self.pages(owner, version)],
                sources=self.sources(owner, p),
                copy=copy_for(p),
                jobs=[
                    {k: j[k] for k in ("id", "status", "page", "video_id", "url", "when") if k in j}
                    for j in reversed(jobs)
                ],
            )

    def submit(self, owner, version, pid, body, admit):
        fields = body.model_dump(mode="json")
        key = owner + ":" + fields["request_id"]
        with self.db.lock:
            p = self.db.owned(owner, pid)
            old = self.jobs.get(key)
            if old:
                if old["pid"] != pid or old["fields"] != fields:
                    raise HTTPException(409, "Receipt already used")
                return
            if any(
                key in self.db.data.get(table, {})
                for table in (
                    "requests",
                    "reference_imports",
                    "image_imports",
                    "web_download_requests",
                    "vietsub_jobs",
                )
            ):
                raise HTTPException(409, "UUID already used for another action")
            if not self.meta.available() or not any(a["id"] == body.page for a in self.pages(owner, version)):
                raise HTTPException(409, "Reconnect the Facebook Page")
            if not body.title.strip() or not body.description.strip():
                raise HTTPException(422, "Empty post copy")
            if body.when and not time.time() < body.when <= time.time() + 180 * 86400:
                raise HTTPException(422, "Invalid scheduled time")
            if body.source not in [s["id"] for s in self.sources(owner, p)]:
                raise HTTPException(409, "Output is outdated or unavailable")
            owned = [j for j in self.jobs.values() if j["owner"] == owner]
            if len(owned) >= 500 or sum(j["status"] in ACTIVE for j in owned) >= 20:
                raise HTTPException(429, "Publication limit reached")
            if any(
                j["pid"] == pid
                and j["page"] == body.page
                and (j["status"] in ACTIVE or (j["status"] == "published" and j.get("media") == body.source))
                for j in owned
            ):
                raise HTTPException(409, "Page publication already exists")
            admit()
            render = p.get("render") or {}
            self.jobs[key] = dict(
                id=fields["request_id"],
                owner=owner,
                version=version,
                pid=pid,
                page=body.page,
                fields=fields,
                when=body.when,
                status="waiting",
                media=None if body.source == "next" else body.source,
                render_id=render.get("id")
                if body.source != "next" or render.get("status") in ("queued", "processing")
                else None,
            )
            self.db.save()

    def cancel(self, owner, pid, rid):
        with self.db.lock:
            j = self.jobs.get(owner + ":" + rid)
            if not j or j["pid"] != pid:
                raise HTTPException(404, "Receipt not found")
            if j["status"] not in ("waiting", "scheduled", "cancelled"):
                raise HTTPException(409, "Upload already started")
            j["status"] = "cancelled"
            self.db.save()

    def tick(self):
        if not self.runner.acquire(False):
            return
        try:
            with self.db.lock:
                jobs = list(self.jobs.values())
            for job in jobs:
                try:
                    self.advance(job)
                except Exception:
                    with self.db.lock:
                        job["status"] = (
                            "uncertain"
                            if job["status"] in ("uploading", "checking", "uncertain")
                            else "failed"
                        )
                        job["next_check"] = time.time() + 60
                        self.db.save()
        finally:
            self.runner.release()

    def advance(self, j):
        with self.db.lock:
            if j["status"] not in ACTIVE or (j["status"] == "uncertain" and not j.get("video_id")):
                return
            owner, pid = j["owner"], j["pid"]
            p = self.db.owned(owner, pid)
            r = p.get("render") or {}
            reading = j["status"] in ("checking", "uncertain")
            if reading and time.time() < j.get("next_check", 0):
                return
            if not reading:
                if not j["render_id"]:
                    return
                if r.get("id") != j["render_id"] or r.get("outdated") or r["status"] in ("failed", "unknown"):
                    raise ValueError("Render changed")
                if r["status"] != "completed":
                    return
                if not j["media"]:
                    j["media"] = self.db.render_media(owner, pid)
                if not j["media"] or self.store.media_owner(j["media"]) != owner:
                    raise ValueError("Missing source")
                if time.time() < j["when"]:
                    if j["status"] != "scheduled":
                        j["status"] = "scheduled"
                        self.db.save()
                    return
            page = next(a for a in self.pages(owner, j["version"]) if a["id"] == j["page"])
            token = page["token"]
            authority = self.reserve(owner, j["version"])
        try:
            if reading:
                authority.check()
                with self.db.lock:
                    j["next_check"] = time.time() + 60
                link = self.meta.published(j["video_id"], token)
                if link:
                    with self.db.lock:
                        j.update(status="published", url=link)
                        self.db.save()
                return

            def check():
                authority.check()
                with self.db.lock:
                    render = self.db.owned(owner, pid).get("render") or {}
                    if (
                        render.get("id") != j["render_id"]
                        or render.get("outdated")
                        or self.store.media_owner(j["media"]) != owner
                        or not any(
                            a["id"] == j["page"] and a["token"] == token
                            for a in self.pages(owner, j["version"])
                        )
                    ):
                        raise ValueError("Publication authority changed")

            def remember(vid):
                with self.db.lock:
                    j.update(video_id=vid)
                    self.db.save()

            with self.db.lock:
                if j["status"] == "cancelled":
                    return
                check()
                j["status"] = "uploading"
                self.db.save()
            with self.store.open_media(j["media"]) as source:
                self.meta.upload(j["page"], token, source, j["fields"], remember, check)
            with self.db.lock:
                j["status"] = "checking"
                self.db.save()
        finally:
            authority.release()
