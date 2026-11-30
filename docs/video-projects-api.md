# Video projects MVP API

## Accepted planner formatting

Planning accepts plain JSON or one whole-response triple-backtick block with an optional `json` marker (case-insensitive), surrounding whitespace, and an optional leading BOM. JSON strings containing braces or backticks remain unchanged. Only wrappers are removed: no substring searching, prose extraction, JSON repair, default script/scenes, or schema coercion. Surrounding prose is deliberately rejected rather than guessing which content is authoritative. Multiple objects/blocks, trailing tokens, truncation, duplicate keys, non-finite JSON constants and nesting deeper than 64 are rejected. The response remains bounded to 64,000 characters. Both asynchronous and legacy planning use this parser; exact script/scenes schema, scene/duration bounds, ownership, approval and revision checks still apply. Normalization makes no additional provider calls and never retries a failed or unknown plan.

The chat adapter joins assistant text chunks unchanged into `choices[0].message.content`; it does not provide native JSON mode or separate upstream system-role enforcement. The planner's existing explicit JSON/schema instruction remains in the actual flattened prompt. A prompt-only guarantee is therefore insufficient, but changing role labels cannot guarantee structured output either. Historical `invalid_json` evidence alone does not prove that the discarded response was fenced.

## Safe planning diagnostics and curl

Async `planning` and request receipts add nullable `error_code` and `error_stage`; the existing `error` string and status/stage enums remain compatible. New queued/successful plans have null diagnostic fields. Older records may omit them: absence means unavailable evidence, not a model-configuration diagnosis. Historical exceptions discarded by older workers cannot be reconstructed. Receipt snapshots retain diagnostics when a newer plan replaces the current one.

| error_code | error_stage | Meaning / next check |
| --- | --- | --- |
| `no_account` | `adapter` | Account selection found no eligible account; ask administrator to check availability. |
| `auth_failed` | `adapter` | Adapter authority/auth rejection (401/403); check session/account health. |
| `upstream_failed` | `adapter` | Known upstream failure or HTTP 429/502/503/504; check service health. |
| `upstream_failed` | `adapter_response` | Missing/invalid choices/message/content envelope, non-text content, or content over 64,000 characters. |
| `invalid_json` | `parse` | Text is not valid JSON after bounded whole-response wrapper normalization. |
| `invalid_schema` | `schema` | JSON is not a bounded unapproved script/scenes draft (including total duration and unique order). |
| `project_changed` | `apply` | Revision conflict; generated content was not applied. Refresh; human edits survive. |
| `unknown` | last observed stage | Unclassified exception; do not infer its cause. Restart uses the persisted milestone; thread-start interruption uses `admission`. |

`stage` remains the broad lifecycle milestone (`failed` on failure); `error_stage` identifies the last failing boundary. Diagnostics are categories, not proof of a specific underlying provider cause. Unexpected adapter exceptions remain `unknown` rather than guessing authentication/configuration. Pre-admission failures remain HTTP errors without creating a receipt; legacy revision-only POST retains its existing synchronous safe error contract.

Server logger `video_projects` emits one JSON `planning_failed` warning with project/request/job IDs, category, stage, exception class, numeric HTTP status when known, and fixed schema location `draft` for schema rejection. It never includes exception text/traceback, Pydantic input or arbitrary schema keys, prompts, raw model output, keys or cookies. Do not enable verbose curl or shell tracing with real credentials. Do not paste credentials or full project text into support logs.

Read-only diagnosis (Bash; requires `curl` and Python 3). Set these values privately in your shell; placeholders below are not real credentials or user IDs. Use a trusted HTTPS API URL with no trailing slash, query, or fragment. Curl receives the bearer header through stdin, not its process arguments:

```bash
MUSE_URL='https://your-trusted-api.example'
read -rsp 'API key: ' MUSE_API_KEY; printf '\n'
PROJECT_ID='your-project-id'
REQUEST_ID='your-existing-request-uuid'
: "${MUSE_URL:?}" "${MUSE_API_KEY:?}" "${PROJECT_ID:?}" "${REQUEST_ID:?}"

muse_get() {
  printf 'Authorization: Bearer %s\n' "$MUSE_API_KEY" |
    curl --fail-with-body --silent --show-error --max-time 30 \
      --proto '=https' --header @- "$MUSE_URL$1"
}

# Existing project: print only revision and planning diagnostics, not idea/script.
muse_get "/v1/video-projects/$PROJECT_ID" |
  python3 -c 'import json,sys; p=json.load(sys.stdin); q=p.get("planning") or {}; print(json.dumps({"revision":p.get("revision"),"planning":{k:q.get(k) for k in ("id","request_id","status","stage","error_code","error_stage","error")}},indent=2))'

# Exact owner/project-bound receipt: GET observes only; never submits work.
muse_get "/v1/video-projects/$PROJECT_ID/requests/$REQUEST_ID" |
  python3 -m json.tool
```

`not_found` is not retry authorization. Unknown/missing diagnostics on an old failed project cannot recover its lost exception. Share only the diagnostic subset and request ID with the administrator.

**Optional manual action — NOT diagnosis:** the following POST can incur model usage. Run only after explicitly deciding to authorize planning. It never runs as part of the GET commands above. Use the current revision from GET. For reconciliation of a possibly accepted submission, reuse that submission's exact UUID: the same UUID returns current project state without calling the planner again, even with a stale revision. A new UUID explicitly authorizes a new plan; never automatically rotate UUIDs or retry unknown outcomes.

```bash
REVISION='current-integer-revision'
REQUEST_ID='explicitly-chosen-request-uuid'
BODY=$(python3 -c 'import json,sys; from uuid import UUID; print(json.dumps({"revision":int(sys.argv[1]),"request_id":str(UUID(sys.argv[2]))}))' "$REVISION" "$REQUEST_ID") || exit
printf 'Authorization: Bearer %s\n' "$MUSE_API_KEY" |
  curl --fail-with-body --silent --show-error --max-time 30 --proto '=https' \
    --header @- --header 'Content-Type: application/json' \
    --request POST --data "$BODY" "$MUSE_URL/v1/video-projects/$PROJECT_ID/plan" |
  python3 -c 'import json,sys; p=json.load(sys.stdin); print(json.dumps({"revision":p.get("revision"),"planning":p.get("planning")},indent=2))'
unset MUSE_API_KEY BODY
```

All routes require the existing bearer authentication. Projects, tasks, and media are tenant-owned. Base: `/v1/video-projects`.

`GET /v1/me` explicitly returns `capabilities.generation: true` for authenticated normal tenants and administrators. This is permission, not provider readiness: account availability, quotas and request limits are checked at submission. Disabled/revoked/invalid keys get HTTP 401, never a successful capability response.

## Executed shared HTTP contract

`docs/verification-logs/video-projects-http-contract.json` is generated from actual FastAPI TestClient HTTP requests (no auth overrides), not hand-written response data. It captures me/create/manual script+scene/approve/generate/completed/select/render/render_completed/reload/list. Existing video workers run with only the external generation adapter replaced by an unpaid synthetic local FFmpeg clip; render runs the real renderer and signed media URLs are downloaded without bearer headers. `media_gets` records actual response status, content type, byte count and SHA-256. Credentials are omitted. Random IDs, timestamps and signed URLs are intentionally actual output; URLs expire and cannot be reused against another instance.

Regenerate from repository root with existing dependencies and ffmpeg/ffprobe installed:

```sh
TMPDIR=$PWD/tests MUSE2API_TEST_TMP=$PWD/tests MUSE2API_CONTRACT_EXPORT=$PWD/docs/verification-logs/video-projects-http-contract.json python tests/run_backend_offline.py tests/test_video_project_contract.py -v
```

The offline guard rejects network sockets, requests, real engine generation and unrelated subprocesses. Frontend contract harnesses can consume each `exchanges[].response` alongside its recorded method/path/request body. This artifact proves backend HTTP behavior; frontend consumption still needs its own paired verification. CI installs FFmpeg and runs this contract in the guarded suite. Docker image smoke explicitly imports `app` and `video_projects` and creates/reloads a project through the running image's HTTP routes. `Dockerfile` uses `COPY *.py`, so new root modules are packaged automatically.

## Routes

- `GET /` → `{ "projects": [project, ...] }` (also supported without trailing slash).
- `POST /` with `title`, `idea`, `aspect_ratio` (`16:9` or `9:16`) → full project.
- `GET /:id` → refreshed project, reconciled jobs and renewed signed media URLs.
- `PATCH /:id` with `revision` and editable `title`, `idea`, `aspect_ratio`, `script`, `script_approved`, `scenes` → full project.
- `POST /:id/plan` with `revision,request_id` (UUID) → full project promptly after a durable planning receipt is saved. Poll project GET for the validated unapproved draft. Same UUID replays latest project before checking revision, without calling the planner again. Legacy `revision`-only requests retain synchronous draft/error behavior (no receipt; may exceed client timeout).
- `GET /:id/requests/:request_id` → `{request_id,action,accepted,status,scene_id,task_id,error}`. Known action is `plan|generate|render`; absent receipt has `action:null,accepted:false,status:"not_found"` and null scene/task/error. Known status is `queued|processing|completed|failed|unknown`. Scene ID is populated only for generation; task ID is the durable planning/render ID or generation task ID. Lookup binds owner and project; another tenant gets 404, another owned project sees not_found. HTTP/auth/observation failures are errors, **not** not_found or an invented unknown. GET only observes existing work and never submits or retries. Even not_found must not trigger automatic POST with a new ID.
- `POST /:id/scenes/:scene_id/generate` with `revision`, `request_id` UUID → full project. Requires script and scene approval.
- `POST /:id/render` with `revision`, `request_id` UUID → full project; bounded asynchronous FFmpeg simple-cut MP4. Requires approved script and all scenes, each with a selected completed owned take.

Optional project `planning`: `{id,request_id,status,stage,error,started_at,updated_at}`. Status uses `queued|processing|completed|failed|unknown`; stage uses `queued|planning|validating|completed|failed|unknown`. These are factual milestones, not upstream percentages or a token stream. A single-runtime daemon worker resolves provider credentials only inside the existing authenticated chat adapter; credentials are never persisted. Authority is checked before and after planning. Restart turns unfinished planning into durable unknown, without reissue. Invalid JSON/provider failure leaves editorial content untouched and stores a fixed safe error message plus the additive diagnostics described below. Any revision change outside planning's own milestones prevents applying the result; the user edit survives and planning fails with an edit-conflict message. Only one active plan per project and eight globally are admitted. Admission rejection is an HTTP error before receipt persistence; after admission, worker outcomes are read through project/receipt GET. No automatic retries on uncertain outcomes.

Project: `id,title,idea,aspect_ratio,revision,script,script_approved,scenes,render,created_at,updated_at`, plus optional `planning`. Scene: `id,order,narration,prompt,duration,approved,attempts,selected_attempt_id`. Editable scenes exclude `attempts`; existing scene IDs must belong to this project; omit ID for new scenes. `selected_attempt_id` may select a completed take belonging to the same scene. Duration is requested integer seconds (1–15); maximum 12 scenes and 120 requested seconds total.

Attempt: `id,task_id,status,media_id,url,error`. Render: `id,status,url,error,outdated`. Status enum: `queued|processing|completed|failed|unknown`. Empty optional fields are null. IDs are opaque except request_id, which must be a UUID. Timestamps are Unix seconds. Every successful mutation returns the latest full project and increments revision; stale revisions return 409. Child reconciliation also increments revision when durable state changes. A replay of a previously admitted request_id returns latest state even if the submitted revision is old. Reusing that UUID for another action/project/scene returns 409; no automatic paid resubmission. New UUID means explicit authorization for a new attempt/render.

Content edits invalidate corresponding approvals even when an edit simultaneously sends approved=true: approve the updated content in a subsequent PATCH. Script/idea/aspect edits invalidate all scene approvals; scene content edits invalidate that scene. Existing selected takes are preserved on regeneration and only the first successful take is selected automatically. Output snapshots become outdated on editorial/selection changes; a render already running may finish, but remains outdated if content changed. Titles alone do not invalidate approvals.

Only stable media IDs persist in projects. Signed URLs are generated on reads, never saved. Credentials are never stored in projects. Child jobs use the incumbent in-process video infrastructure, not HTTP self-calls. A restart/lost worker is reported unknown and never automatically resubmitted. A fresh request_id can explicitly authorize another attempt; previous selected takes remain available. No cancellation or batch submission in this MVP.

Capability failures: generation/planning require an available tenant account and incumbent generation authority; rendering requires ffmpeg and ffprobe on PATH. Unavailable capabilities return 503/400 with a manual-edit/recovery message. Admission checks existing tenant storage and heavy-request limits. Output writes use the incumbent atomic owner/quota media writer. Exhausted quota returns 507 before submission, or a failed render if quota changes while rendering. Missing/unowned/unsafe media cannot be rendered.

Rendering accepts no paths, URLs, filter expressions, executable names, or remote media from the client. It copies opened owned local files into isolated scratch, probes local streams, normalizes to 1280x720 or 720x1280 at 24fps H.264/AAC, retains source audio (silence when absent), and concatenates simple cuts. Narration is planning text only: no TTS, music, subtitles, or timeline editor. Each clip is bounded by requested duration; shorter sources are padded. Process wall-time, input/output size, scene count and total duration are bounded. There are no dependency installs or runtime/deployment changes in this feature.

## Scene first-frame review

Project snapshots expose `first_frame_mode`. Existing and new text-only projects return `text`. Uploading the first image switches the project to `review`. New reference-video imports reuse each selected shot’s owned representative JPEG as an unapproved starting image. Each scene in review mode requires its own approved frame before generating a clip, in addition to script and scene approval. Existing takes stay available.

Under `/v1/video-projects/{pid}/scenes/{sid}/first-frame`, all routes require the project owner:

- POST with query `revision` and raw still-image bytes (PNG, JPEG or WebP, up to 8 MiB and 16 megapixels) stores an orientation-corrected JPEG up to 2560 px. The scene’s `first_frame` contains the immutable media ID and `approved: false`. Replacing an image affects only this scene. A stale revision returns 409.
- GET `/{frame_id}` serves the current JPEG with private, no-store caching. Foreign projects and mismatched frame IDs return 404.
- POST `/{frame_id}/approve?revision=…` approves that specific image and records its digest. Frame edits return the updated project snapshot. After an uncertain edit response, GET the project before making another edit.
- Generation snapshots the verified JPEG before persisting the usual UUID receipt and passes those exact bytes as the sole starting image to the existing video provider. Attempts record `first_frame_id`. Missing, expired, changed or unapproved input blocks admission with 409. Reloads and UUID replays do not invoke generation.

## Image storyboard import

POST /v1/video-projects/from-images creates an unapproved project from 3–12 local still images. The authenticated multipart upload contains exactly one metadata JSON field and repeated images files in storyboard order. Metadata contains request_id (UUID), title, idea, aspect_ratio and duration.

The initial duration is an integer 1–15 seconds per scene, with at most 120 seconds total. Title/idea/aspect use ProjectCreate validation. Images accept static JPEG, PNG and WebP, at most 8 MiB and 16 megapixels each, 64 MiB total, multipart body at most 65 MiB. The server applies the existing first-frame normalization, owner media writer, quota and authority checks. Upload filenames are ignored.

HTTP 200 returns the project snapshot with source_mode=images and first_frame_mode=review. The idea becomes an editable script. Every scene has an editable default motion prompt, an empty narration, an unapproved first frame, no takes and no selection. Script, scene and image approvals remain explicit. Import does not invoke AI or speech providers. Later edits, generation, narration, captions and rendering use the existing project APIs.

The server stores the project and UUID receipt atomically. A failed transaction removes its newly written images. Retrying the same owner/UUID and canonical ordered images/metadata returns the existing project's latest state. Changing payload or reusing a UUID from another action returns 409. Replays and fresh creates both retain the existing request admission limits.

GET /v1/video-projects/image-imports/{request_id} returns the current project for an accepted import belonging to the caller. A missing or foreign receipt returns 404. A missing receipt can also mean an upload is still being processed. Clients preserve the original UUID and payload, check the receipt after an uncertain outcome, and require an explicit user action to retry with the same UUID. Reopening the client never submits the import automatically.

Scenes may be reordered through the existing revision-guarded PATCH using their original IDs and new unique zero-based orders. First frames, takes and selected media remain attached to those IDs. Content/order edits follow the existing approval/outdated-render rules.

Grouped reference drafts carry `grouped_reference: true` and use the same approval, frame review, scene generation, reconciliation and final render routes. For these drafts PATCH accepts up to 32 scenes (orders 0–31), 1–15 seconds each, up to 144 requested seconds total. The limits on ordinary projects and planner drafts still apply. See [grouped reference import](reference-videos-api.md#grouped-reference-import).
