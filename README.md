# CI Artifact Packager

Small FastAPI service for CI: submit a handful of files, a Python executor
builds a verified ZIP, and the first valid result wins even when a retry is
racing a slow first round. Published ZIPs and winner records survive restarts.

## Run with Docker Compose

```bash
docker compose up --build -d
open http://localhost:8000/docs
```

The service listens on `http://localhost:8000` (override with `PACKAGER_PORT`).
State lives in the named volume `packager-data`, so `docker compose restart`
keeps published artifacts. Use `docker compose down -v` to reset.

Without Docker (dev):

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
CI_PACKAGER_DATA_DIR=./data uvicorn app.main:app --port 8000
```

## API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/jobs` | multipart upload (`files` repeated) + options; returns the job (202) |
| GET | `/jobs` | list jobs, newest first (`limit`, `offset`) |
| GET | `/jobs/{id}` | job state, both attempt states, winner, artifact metadata |
| GET | `/jobs/{id}/artifact` | download the published ZIP (`X-Artifact-SHA256`, `X-Artifact-Round`) |
| GET | `/jobs/{id}/winner` | winner record for one job |
| GET | `/winners` | winner records for every published job |
| GET | `/healthz` | liveness + counters |
| GET | `/staging` | current staging directory: base job id + file digests |
| POST | `/staging/init` | initialize staging from a published ZIP (`job_id`) |
| POST | `/staging/upgrade` | apply the delta between `old_job_id` and `new_job_id` |
| PUT | `/staging/files/{name}` | save one hotfix file (multipart field `file`) |
| POST | `/staging/hotfix` | save one hotfix file, name taken from the upload |
| GET | `/staging/files/{name}` | read one file from the current staging version |

### Options (multipart form fields on `POST /jobs`)

| Field | Default | Meaning |
| --- | --- | --- |
| `first_delay_seconds` | `0` | executor runtime of round 1 |
| `retry_delay_seconds` | `0` | executor runtime of round 2 |
| `first_fail` | `false` | make round 1 fail |
| `retry_fail` | `false` | make round 2 fail |
| `first_wait_seconds` | `10` | how long round 1 may run before a retry is started |
| `max_runtime_seconds` | `900` | absolute job cap; must exceed `first_wait_seconds` |

Limits (env): `CI_PACKAGER_MAX_FILES` (20), `CI_PACKAGER_MAX_FILE_BYTES`
(2 MiB), `CI_PACKAGER_MAX_TOTAL_BYTES` (5 MiB).

## Behaviour

* Round 1 starts immediately.
* Exactly one retry is started when round 1 **fails**, or when round 1 is still
  running after `first_wait_seconds` (the first round keeps running).
* The first ZIP that validates and commits is published; late valid results are
  recorded as `superseded` and never replace it.
* Both rounds failing (or the runtime cap) makes the job `failed`.
* A restart marks in-flight jobs `interrupted`; published artifacts and winner
  records stay downloadable.
* The staging directory (base job, version, hotfixes) is persisted in SQLite
  plus versioned directories under the data volume; restarts keep the last
  committed version.

### Race demo through `/docs`

1. `POST /jobs` with one file and
   `first_delay_seconds=5`, `retry_delay_seconds=0`, `first_wait_seconds=1`.
2. After ~1 s, `GET /jobs/{id}` shows round 1 `running`, round 2 `succeeded`,
   `winner_round=2`.
3. After ~5 s, round 1 turns `superseded`; the artifact hash is unchanged.
4. For a late win, use `first_delay_seconds=4`, `retry_delay_seconds=0.2`,
   `first_wait_seconds=1`, `retry_fail=true`: round 2 fails, round 1 publishes.
5. For total failure, `first_fail=true&retry_fail=true`.

## Staging hotfix upgrade

The duty engineer keeps a local staging directory that is initialized from a
published ZIP and can be hotfixed while the next package is being prepared.

* `POST /staging/init` with `{"job_id": "<published job>"}` extracts the ZIP.
  Only **flat files** are materialized: entries with `/`, directory markers
  and the packaging `manifest.json` are skipped. Re-submitting the same job is
  a no-op and never discards hotfixes. A different job on an initialized
  directory returns `409`.
* `PUT /staging/files/{name}` (or `POST /staging/hotfix` with a filename)
  saves one hotfix file. This works at any time, including while an upgrade is
  being prepared.
* `POST /staging/upgrade` with `{"old_job_id": ..., "new_job_id": ...}` applies
  **only the delta between the two package jobs**:
  * added files are created,
  * changed files are replaced,
  * files missing from the new package are deleted,
  * everything else (including hotfix files the delta does not mention) is
    kept unchanged.
  The old job must still be the current staging job; the new job must have a
  published artifact.
* A planned addition whose name already exists in staging, or a planned
  replacement/deletion whose staging content does not match the old package,
  is a conflict. The response is `409` with `files` (and `conflicts`) listing
  **every** offending name; the upgrade applies nothing at all.
* Re-submitting an upgrade whose `new_job_id` is already current is
  idempotent: it returns the current state (`200`) and changes nothing.
* The merge is written to a new version directory and committed with an
  atomic rename plus a SQLite state switch. A write failure leaves both the
  old deployment and every saved hotfix intact. After a successful switch a
  restart keeps using the new version (`GET /staging` reports the new job id
  and file digests).

Example flow through `/docs`:

1. Publish job **A**, then job **B** (`POST /jobs` and wait for `succeeded`).
2. `POST /staging/init` `{"job_id": "<A>"}`.
3. `PUT /staging/files/keep.txt` with a hotfixed body.
4. `POST /staging/upgrade` `{"old_job_id": "<A>", "new_job_id": "<B>"}`.
5. `GET /staging` shows job **B** and the merged digests; the hotfix is still
   present unless B replaced/deleted that exact file.

## Layout

```
app/executor.py      Python ZIP executor (separate process per round)
app/orchestrator.py  submission, first-wait deadline, retry race, publication
app/storage.py       SQLite (WAL, FULL sync) jobs/attempts/artifacts/staging
app/staging.py       staging tree: init from ZIP, hotfixes, delta upgrade
app/main.py          FastAPI routes and lifespan/restart reconciliation
tests/               API, race, restart, executor and staging tests
scripts/e2e.sh       packaging/race/restart E2E against a real server
scripts/staging_e2e.sh  staging init/hotfix/upgrade/conflict/restart E2E
```

## Tests

```bash
pip install -r requirements.txt pytest httpx
python -m pytest
# optional, real uvicorn process:
./scripts/e2e.sh
./scripts/staging_e2e.sh
```
