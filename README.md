# iFind Scraper API

FastAPI service that scrapes internship listings from 7 sources, runs them through the
moderation pipeline (validation → dedup → scam detection) and stores them in MongoDB
staging collection **`internships.mod-unvectorised`**.

Deployed on **Zoho Catalyst AppSail** as a Docker image (see Deploying). The image installs Chrome for the Selenium scrapers and listens on `$PORT` (9000 on AppSail).

## Pipeline

```
POST /scrape → for each scraper, one after another:
    scrape → validate required fields → SHA-256 fingerprint dedup (vs staging AND live `internships`)
          → scam_detector → insert into  internships.mod-unvectorised
          → POST {VECTORISER_URL}/vectorize-hnsw   (best effort; vectorizes + graph-indexes auto-approved items,
                                                     then the vectoriser re-runs every student through the graph)
```

Results are saved **per scraper, as soon as that scraper finishes** (not at the end of the whole run), so a
crash, restart or out-of-memory kill loses at most the scraper that was running. Listings are scored in
one batch per scraper; duplicate and peer-group checks in the detector work within that batch.

Scam-detector decision → `moderation.status` on the staged document:

| decision   | score band | `moderation.status` | what happens next                          |
| ---------- | ---------- | --------------------- | ------------------------------------------ |
| `clear`  | < 30       | `auto_approved`     | vectorizer publishes it to `internships` |
| `review` | 30 – 70   | `pending_review`    | waits in staging for a moderator           |
| `block`  | ≥ 70      | `auto_rejected`     | stays in staging                           |

If the detector itself fails, **every** listing is routed to `pending_review` (never auto-approved).

Each staged document contains the listing fields plus `moderation` (`status`, `score`,
`flags`, `source`, `reviewedBy`, `reviewedAt`, `rejectionReason`, `scamDetails`). It carries
no vectors; those are added by the vectorizer when the listing is published.

**Source.** Every listing carries `source`, the place a student applies: a known job site decided by the
apply link's host (`internshala`, `indeed`, `naukri`, `unstop`, `freshersworld`, `letsintern`, `github`), `web` when
the link leaves for a company's own site or any host we do not recognise (whichever scraper found it), `telegram`
for posts from the bot, or `ifind` for internships employers post on our own platform.
`moderation.source` says how it arrived (`web_scraping`, `community_bot` or `employer`). Older documents carry the
legacy `web_scraping` or the finding scraper's id; `python -m tools.backfill_source` (dry run) / `--apply` recomputes
`source` from the apply link.

**Deadline.** `deadlineDate` is parsed from whatever the scraper provides (`deadline_text` "28 May' 26",
`apply_by` "May 5, 2026", `deadline` "5 days left", or an ISO value) by `pipeline.parse_deadline`; no deadline stays
null. `python -m tools.backfill_deadlines` (dry run) / `--apply` fills the stored Internshala listings.

**Platform path.** Employer-posted internships use the same validation and scam detection through
`POST /process`. The document belongs to ifind (`internships.this-platform`), so nothing is staged here: the verdict
goes back to the caller, and for an existing document that is still `pending_review` it is also written onto it.
Auto-approved posts are then sent to the vectoriser (`POST {VECTORISER_URL}/vectorize-platform`), which vectorizes them
in place, adds them to the graph and re-runs every student through it.
The full flow for both paths is drawn in [`docs/pipeline-diagram.md`](docs/pipeline-diagram.md).

## Run log (`ifind.scrape.runs`)

Every run writes one document, updated after each scraper (a crash keeps what finished). Top level:
`jobId`, `trigger` (`scrape`/`checkpoint`), `status` (`running`/`done`/`failed`), `startedAt`, `finishedAt`,
`durationSeconds`, `requested` (`{scraper: max}`), `totals`, `error`, `sources[]`, `counting` (version of the
count definitions, currently `2`; ifind leaves runs without it out of its statistics).

Each `sources[]` entry (one per scraper): `scraped`, `saved`, `duplicate`, `rejected`
(+ `rejectedMissingFields`, `rejectedBadUrl`), `errors`, `seen`, `scrapeSeconds`, `pipelineSeconds`, `detectorSeconds`,
`scraperError` / `pipelineError` / `detectorFailed` / `emptyResult` (reliability), `statusCounts`
(auto_approved / pending_review / auto_rejected), `decisionCounts`, `scoreHistogram` (ten buckets `0-10` … `90-100`),
`lowConfidence`, `hardDisqualified`, `topTriggeredRules`, `uniqueCompanies`, `stipend` (paid/unpaid/performanceBased),
`remote`, `noSkills`, `noDeadline`. Averages and rates are not stored; compute them on read.

`scraped = saved + duplicate + rejected + errors + seen`. Scrapers return mostly the same listings every run, so a
duplicate or invalid listing is counted **once**:

- the stored listing coming back (same apply link, ignoring tracking parameters) is `seen`, never a duplicate;
- the same company, title and city at **another** apply link is a `duplicate` the first time, then `seen`;
- an invalid listing (missing fields or bad URL) is `rejected` the first time, then `seen`.

What has been counted is kept in `ifind.scrape.seen` (one hashed key per listing). Emptying that collection makes
every duplicate and invalid listing count once more. Telegram posts are not recorded there: the bot reports each one.

## Endpoints

Base URL: `https://<service>.onrender.com` · Interactive docs: `/docs` (Swagger), `/redoc`, `/openapi.json`

| Method   | Path                 | Description                                                                                                                                                                                                              |
| -------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET`  | `/health`          | Liveness check → `{"status": "ok"}`                                                                                                                                                                                   |
| `GET`  | `/version`         | Deployed commit → `{"service", "commit", "builtAt", "home"}` |
| `GET`  | `/check/{scraper}` | Smoke-test one scraper (or `all`): tries to scrape one internship, saves nothing → `working` / `error` |
| `POST` | `/scrape`          | Start a background scrape job → **202** with `job_id`                                                                                                                                                           |
| `GET`  | `/scrape/{job_id}` | Poll a job's status and stats                                                                                                                                                                                            |
| `GET`  | `/scrape`          | List all jobs, newest first                                                                                                                                                                                              |
| `POST` | `/analyze`         | Re-run ONE stored internship through validation + scam detection and return every detail (normalized document, verdict, triggered rules, pipeline stages). Read-only: nothing is written, nothing goes to the vectoriser |
| `POST` | `/process`         | Scam-check one internship or a batch (platform path); returns verdicts, records them on the ifind document and sends auto-approved posts to the vectoriser                                                               |

There is no auth on these endpoints. Anyone with the URL can start a scrape; keep the service
private or put a gateway in front of it.

### `POST /scrape`

Scraping takes minutes (HF proxies time out at ~60 s), so the job runs in a background thread
and the call returns immediately.

Request body (all fields optional):

| Field           | Type                         | Default   | Notes                                                                                                                                                     |
| --------------- | ---------------------------- | --------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scrapers`    | `list[string \| {id: max}]` | all 7     | Plain id uses the default cap of **300** items; `{id: n}` overrides the cap for that scraper (`n` must be a positive integer).                  |
| `skip_scrape` | `bool`                     | `false` | `true` skips scraping and re-pushes `data/checkpoint_internships.json` through the pipeline. The checkpoint lives in the container and is lost on restart. |

Valid scraper ids: `github`, `internshala`, `indeed`, `naukri`, `unstop`, `freshersworld`, `letsintern`.

```bash
# everything, default caps
curl -X POST https://<service>.onrender.com/scrape -H "Content-Type: application/json" -d '{}'

# per-scraper caps, mixed with plain ids
curl -X POST https://<service>.onrender.com/scrape -H "Content-Type: application/json" \
  -d '{"scrapers": [{"github": 50}, {"internshala": 200}, "naukri"]}'
```

Response `202`:

```json
{
  "job_id": "7c1f…",
  "status": "running",
  "scrapers": ["github", "internshala", "naukri"],
  "max_values": {"github": 50, "internshala": 200, "naukri": 300},
  "message": "Scrape job started for: github, internshala, naukri. Poll GET /scrape/7c1f… for status.",
  "started_at": "2026-10-05T14:00:00+00:00"
}
```

Errors: `400` for an unknown scraper id, a non-positive max, or an entry that is neither a string nor `{id: max}`.

### `GET /scrape/{job_id}`

```json
{
  "job_id": "7c1f…",
  "status": "running | done | failed",
  "started_at": "…",
  "finished_at": "… | null",
  "stats": {"saved": 120, "duplicate": 30, "rejected": 12, "errors": 0, "seen": 840},
  "error": null
}
```

`stats` is updated **live after each scraper finishes** (so you can watch `saved` grow while the job is still
`running`) and is final when `done`. It also includes `scraped` (items returned by scrapers). Fields: `saved` = inserted into staging, `duplicate` = an already stored job found at another
apply link, `rejected` = missing name/company/link/summary or non-http link, `errors` = unexpected
per-item failures, `seen` = already stored or already counted (see [Run log](#run-log-ifindscraperuns)). `404` if the job id is unknown.

### `GET /scrape`

```json
{"jobs": [{"job_id": "…", "status": "done", "started_at": "…", "finished_at": "…", "stats": {…}, "error": null}], "total": 1}
```

### `GET /check/{scraper}`

Smoke test: runs the scraper for a single internship and reports whether it worked. Nothing is
written to MongoDB or the checkpoint (the Selenium scrapers still overwrite their own files under
`data/scrapers/`). `{scraper}` is `all` or one of `github`, `internshala`, `indeed`, `naukri`, `unstop`,
`freshersworld`, `letsintern`. An unknown id returns `404` listing the valid ones.

```bash
curl https://<service>/check/naukri
# {"id":"naukri","status":"working","seconds":21.4}
# {"id":"naukri","status":"error","seconds":3.4,"error":"PermissionError: …"}

curl https://<service>/check/all
# {"status":"error","results":[{"id":"github","status":"working","seconds":0.0}, …]}
```

`status` is `error` when the scraper raised or returned no internships; `error` carries the message.
`/check/all` runs the scrapers one after another, so with the Chrome-based ones it can take a few
minutes and hit a proxy timeout: check scrapers individually in that case.

### `POST /analyze`

Used by the moderator **Analyze** tab in ifind to re-run a single, already stored internship through the pipeline.
Unlike `/process` it never writes to MongoDB and never calls the vectoriser, for any source; the caller decides what to keep.

```json
{ "source": "internshala", "internship": { "...": "the stored document (applyLink, deadlineDate, stipend, address, ...)" } }
```

Response 200:

```json
{
  "source": "internshala",
  "detectorFailed": false, "detectorError": null, "detectorSeconds": 0.4,
  "stages": [ { "stage": "validation", "status": "passed", "detail": "..." }, { "stage": "scam detection", "status": "passed", "rules": ["..."] }, "..." ],
  "result": {
    "outcome": "scored", "moderationStatus": "pending_review", "score": 42.0, "decision": "review", "confidence": 0.7,
    "flags": [], "triggeredRules": [], "lowConfidence": false, "hardDisqualified": false,
    "scamDetails": { "...": "..." }, "fingerprint": "...", "document": { "...": "normalized internship" }
  }
}
```

`result.outcome` is `rejected` (with `reason`, e.g. `missing_required_fields`) or `error` when the item cannot be scored.
Requires the `x-api-key` header when `INTERNSCRAPER_API_KEY` is set.

### `POST /process`

For internships posted on our own platform. Synchronous, 1 to 50 items per call. For `source: "ifind"` each item should
carry the ifind document's `id` and `companyVerified` (boolean): a post is auto-approved only when `companyVerified` is
exactly `true`, otherwise a clear listing comes back `pending_review` with the flag `unverified_company`.

```json
{ "source": "ifind", "internship": { "id": "abc", "name": "...", "company": "...", "applyLink": "https://...", "summary": "..." } }
```

or `"internships": [ {...}, {...} ]`. `source` defaults to `ifind` and must be one of the sources above.
Item fields are the same loose shape the scrapers produce (`name`/`title`, `applyLink`/`apply_link`,
`summary`/`description`, `city`/`location` (or `address`: a list of `{city, state, country}`), `skills`, `stipend`, `duration`, `deadline_date`, ...).

Response `200`:

```json
{
  "source": "ifind", "count": 1, "detectorFailed": false,
  "summary": { "auto_approved": 1, "pending_review": 0, "auto_rejected": 0, "rejected": 0, "errors": 0 },
  "results": [ {
    "index": 0, "id": "abc", "outcome": "scored", "reason": null,
    "moderationStatus": "auto_approved", "score": 5.4, "decision": "clear", "confidence": 0.8,
    "flags": [], "rejectionReason": null, "fingerprint": "...", "scamDetails": { "...": "..." }
  } ]
}
```

For `source: "ifind"`, when `id` is a document in `internships.this-platform` that is still `pending_review`, the
verdict (`moderation.status`, score, flags, rejection reason, scam details) is written onto it (`persisted: true`) and, if
auto-approved, `{VECTORISER_URL}/vectorize-platform` is called in the background (`vectorizerTriggered: true`). A document a
moderator already decided is never overwritten.

`results[i]` matches the i-th input. `outcome` is `scored`, `rejected` (`reason`: `missing_required_fields` or
`invalid_url`) or `error`. No de-duplication is done here (employers may repost). If the detector fails, every
item comes back `pending_review`. `400` for an unknown source, no items, or more than 50; `401` when
`INTERNSCRAPER_API_KEY` is set and the `x-api-key` header does not match.

### Notes

- Jobs are stored **in memory** (single instance, `--workers 1`). They disappear on restart or when
  the service sleeps; staged documents in MongoDB are unaffected.
- Concurrent `POST /scrape` calls are not blocked. Avoid starting a second job while one is running.

## Addresses

A listing stores its locations as `address: [{city, state, country}, ...]` (no flat `city`/`state`/`country`).
Scrapers still produce one flat `city`; the pipeline wraps it. The dedup fingerprint uses the **first** address's city.
Documents from before this change are converted once with `python -m tools.migrate_address` (dry run) / `--apply`;
run it before deploying code that reads `address`.

## Telegram bot (`scrapers/telegram_bot/`)

Forward internship posts (e.g. from WhatsApp) to the bot. For each post it opens the apply link, reads the details
from the page and runs them through the same pipeline as the scrapers with `source: "telegram"`
(`moderation.source: "community_bot"`).

```
Telegram → POST /telegram/webhook → split into posts → fetch the link (requests, Selenium if JS-rendered)
         → Cohere extraction (page beats message) → push_to_pipeline → one reply per post
```

- A pasted WhatsApp chat export is split on its `[date, time] sender:` headers; a plain message is one post.
- One internship per role in a post; every location goes into that internship's `address[]`.
- Not saved (and the bot says why): page can't be loaded / login wall / closed, no company or role found, no link or email.
- A post with only an email address is saved with `applyLink: "mailto:<address>"` (allowed for this source only). The scam
  detector scores the email's domain; a free-mail address (gmail, ...) adds `free_email_domain` and is never auto-approved.
- Only user ids in `TELEGRAM_ALLOWED_USER_IDS` are served.
- Register the webhook once after deploying: `python -m scrapers.telegram_bot.bot set-webhook https://<host>/telegram/webhook`.
- Tests: `pytest scrapers/telegram_bot/tests`. `scrapers/telegram_bot/examples.txt` (local sample messages) is gitignored.

## Environment secrets

Set in the host's environment settings (Catalyst AppSail **Environment Variable**, Render **Environment**, Oracle/Railway `.env`). A ready list is in `.env.example.oracle`:

| Secret                        | Required                          | Description                                                                                                                                                                                                                                                                                                                                                                                               |
| ----------------------------- | --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MONGODB_URI`               | yes                               | MongoDB Atlas connection string (database `ifind`)                                                                                                                                                                                                                                                                                                                                                      |
| `COHERE_API_KEY`            | for GitHub / Indeed / Internshala | AI enrichment                                                                                                                                                                                                                                                                                                                                                                                             |
| `MAIN_URL`                  | optional                          | The main project (ifind): browser origin(s) allowed by CORS, comma-separated (e.g. `https://ifind.example.com,http://localhost:3000`). Nothing is allowed by default. The old name `MAIN_SERVER` is still read when this is unset.                                                                                                                                                                    |
| `FIRST_PARTY_DOMAINS`       | for `/process`                  | iFind's own domains, comma-separated (e.g. `ifind.app`; `localhost:3000` in dev). Employer listings link to iFind itself; without this the scam detector treats that link as an off-platform domain and scores every employer post into review. Exact domain or real subdomain only.                                                                                                                  |
| `INTERNSCRAPER_API_KEY`     | optional                          | If set, `POST /process` and `POST /analyze` require it in the `x-api-key` header.                                                                                                                                                                                                                                                                                                                   |
| `TELEGRAM_BOT_TOKEN`        | for the Telegram bot              | Token from @BotFather.                                                                                                                                                                                                                                                                                                                                                                                    |
| `TELEGRAM_WEBHOOK_SECRET`   | for the Telegram bot              | Any random string. Telegram echoes it in a header; `POST /telegram/webhook` rejects requests without it (503 while unset).                                                                                                                                                                                                                                                                              |
| `TELEGRAM_ALLOWED_USER_IDS` | for the Telegram bot              | Comma-separated Telegram user ids allowed to submit posts. Everyone else is ignored.                                                                                                                                                                                                                                                                                                                      |
| `VECTORISER_URL`            | recommended                       | Base URL of the vectoriser service (`tf-idfs+berts/vectoriser`). After a push, `POST {VECTORISER_URL}/vectorize-hnsw` vectorizes and graph-indexes auto-approved listings, and the vectoriser re-runs every student through the graph. `/process` calls `/vectorize-platform` the same way for auto-approved employer posts. Unset → they wait until the vectorizer is triggered some other way. |
| `PUBLIC_URL` | **required on Catalyst** | This service's own public address (e.g. `https://internscraper.development.catalystappsail.in`). While a scrape job runs, the service requests `PUBLIC_URL/health` every 60 s so the host does not stop it as idle. Unset → no keep-alive (fine on your own machine), and a warning in the log when a job starts. |

## Run locally

```bash
uv sync                                               # creates .venv (Python 3.11) from pyproject.toml + uv.lock
uv run python app.py                                  # http://localhost:5000  (/health, /docs)
uv run pytest                                         # tests/
uv add <package>                                      # add a dependency (updates pyproject.toml and uv.lock)
```

`pyproject.toml` + `uv.lock` are the source of truth. `requirements.txt` is kept in step for the Docker images (they still use pip): after `uv add`, mirror the pin there.

Needs `.env` (or exported variables) with at least `MONGODB_URI`. Selenium scrapers need Chrome installed. `python app.py` prints
the port and what it talks to; if 5000 is taken it prints a red warning and uses the next free port (then update
`INTERNSCRAPER_URL` in ifind and the vectoriser). Local-only overrides go in `.env.local` (for example
`VECTORISER_URL=http://localhost:6000`); it is loaded after `.env`, gitignored and never part of the Docker image.

## Deploying

One image, three Dockerfiles, because hosts differ in the user the container runs as:

| File                    | Used for                                                                                                                                                                                           |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Dockerfile`          | Hugging Face Spaces / Render. Non-root uid 1000, Google Chrome, `webdriver-manager`                                                                                                              |
| `Dockerfile.catalyst` | **Zoho Catalyst AppSail (current host).** Runs in `/app`, `HOME=/opt/home`, everything world-writable, because AppSail runs the container as an unknown non-root user. Default port 9000 |
| `Dockerfile.oracle`   | Oracle Always Free Arm VM (arm64/amd64 Debian Chromium) with `docker-compose.oracle.yml` (optional Cloudflare tunnel or Caddy profiles)                                                          |

### Zoho Catalyst AppSail (current)

Live at `https://internscraper.development.catalystappsail.in` (Development environment; Production gets a separate URL and separate env vars).

1. **Build:** `.github/workflows/docker-hub.yml` builds `Dockerfile.catalyst` (linux/amd64) on every push to `main` and pushes `<DOCKERHUB_USERNAME>/ifind-scraper:latest` and `:<sha>`. Repo secrets: `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN`.
2. **Catalyst console:** Serverless, AppSail, Create (or Create Deployment). Deployment type *Docker Image*, registry *Docker Hub* (add the account under Settings, Integrations), image `<user>/ifind-scraper:latest`, port `9000`, memory `2048`, **startup command empty** (the image CMD runs from `/app`), environment variables from `.env`.
3. **Check:** `GET /health` returns `{"status":"ok"}`. Instances scale to zero, so the first request after idle takes several seconds.
   **Set `PUBLIC_URL`** to the app's address: `POST /scrape` replies before the scrape runs, so without the keep-alive
   Catalyst sees an idle instance and can stop it mid-scrape (runs stuck at "timed out or was interrupted").
4. **Register the Telegram webhook:** `python -m scrapers.telegram_bot.bot set-webhook https://<host>/telegram/webhook`.
5. Allow `0.0.0.0/0` in MongoDB Atlas Network Access (AppSail has no fixed outbound IP).

Disk is ephemeral: the checkpoint file, the scam-detector reputation store and the in-memory job list reset on every deploy or restart.

### Railway

`railway.json` points at `Dockerfile`, health check `/health`. Railway is not free (Hobby plan).

### Oracle Always Free

`docker compose -f docker-compose.oracle.yml up -d` with a `.env` copied from `.env.example.oracle`; binds `127.0.0.1:7860`. Profiles: `tunnel` (cloudflared, `TUNNEL_TOKEN`) or `caddy` (`DOMAIN`).

### Render (legacy)

`render.yaml` Blueprint, Docker runtime, `standard` plan (about 2 GB; 512 MB plans OOM during a scrape). Free instances sleep after about 15 minutes, which also kills a running scrape thread.

## Other files

```
app.py            FastAPI entrypoint (uvicorn app:app)
core/             pipeline.py (validate, dedup, score, stage, vectorizer trigger), script.py (scraper registry + runner),
                  usage_log.py, services.py, ifind_log.py, localrun.py
scam_detector/    scam scoring
scrapers/         github, internshala, indeed, naukri, unstop, freshersworld, letsintern, telegram_bot
tools/            one-off scripts, run from the project root: python -m tools.backfill_source | backfill_deadlines | migrate_address;
                  python tools/env_manager.py
docs/             pipeline-diagram.md
tests/            pytest
data/             runtime output, gitignored: checkpoint, scraper JSON (data/scrapers/), source_baselines.json
```
