"""FastAPI entry point for the CI packaging service.

Run with ``uvicorn app.main:app``.  Interactive docs are available at
``/docs`` (and ``/redoc``).
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.openapi.docs import get_swagger_ui_html
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import __version__
from .config import Settings
from .models import (
    HealthView,
    JobList,
    JobOptions,
    JobView,
    StagingInitRequest,
    StagingUpgradeRequest,
    StagingView,
    WinnerRecord,
)
from .orchestrator import Orchestrator, SubmissionError
from .staging import (
    StagingConflict,
    StagingError,
    StagingManager,
)
from .storage import Storage

log = logging.getLogger("ci_packager")

STATIC_DIR = Path(__file__).resolve().parent / "static"

DESCRIPTION = """
Submit a handful of files and let a Python executor build a verified ZIP.

* Round 1 starts immediately.
* If round 1 fails **or** exceeds `first_wait_seconds`, exactly one retry is
  started while a still-running round 1 keeps executing.
* The first ZIP that passes verification and is committed is published; later
  results can never replace it.
* The job only fails when both rounds fail.
* Published ZIPs and winner records survive a restart; jobs that were still
  running are marked `interrupted`.

Use `first_delay_seconds`, `retry_delay_seconds`, `first_fail` and
`retry_fail` to stage the race in `/docs`.

## Staging hotfix upgrade

`/staging/init` extracts a published ZIP (flat files only, `manifest.json` is
skipped) into the local staging directory.  While an upgrade from
`old_job_id` to `new_job_id` is being prepared, `/staging/hotfix` saves single
hotfix files.  `/staging/upgrade` applies only the additions, replacements and
deletions between the two packages; a conflict names every offending file and
nothing changes.  Unrelated hotfixes survive the switch.
"""


def _settings() -> Settings:
    return Settings.from_env()


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or _settings()
    settings.ensure_dirs()
    storage = Storage(settings.db_path)
    orchestrator = Orchestrator(settings, storage)
    staging = StagingManager(settings, storage)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Any job that was in flight when the previous process stopped is
        # interrupted; published artifacts stay downloadable.
        interrupted = storage.mark_interrupted()
        if interrupted:
            log.warning("marked %s in-flight job(s) interrupted", interrupted)
        removed = orchestrator.prune_orphan_zips()
        if removed:
            log.info("removed %s orphan round ZIP(s)", removed)
        pruned = staging.prune_orphans()
        if pruned:
            log.info("removed %s unused staging version(s)", pruned)
        orchestrator.start()
        app.state.settings = settings
        app.state.storage = storage
        app.state.orchestrator = orchestrator
        app.state.staging = staging
        try:
            yield
        finally:
            orchestrator.shutdown()
            storage.close()

    app = FastAPI(
        title="CI Artifact Packager",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.storage = storage
    app.state.orchestrator = orchestrator
    app.state.staging = staging

    static_dir = STATIC_DIR
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/docs", include_in_schema=False)
    def swagger_ui():
        # Assets are vendored so /docs works without outbound network access.
        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=f"{app.title} - Swagger UI",
            swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
            swagger_css_url="/static/swagger-ui/swagger-ui.css",
            swagger_favicon_url="/static/swagger-ui/favicon-32x32.png",
        )

    @app.get("/redoc", include_in_schema=False)
    def redoc_ui():
        # ReDoc's bundle is not vendored, so serve the offline Swagger UI here
        # as well; /docs remains the canonical interactive console.
        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=f"{app.title} - API docs",
            swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
            swagger_css_url="/static/swagger-ui/swagger-ui.css",
            swagger_favicon_url="/static/swagger-ui/favicon-32x32.png",
        )

    @app.get("/healthz", response_model=HealthView, tags=["ops"])
    def healthz() -> HealthView:
        return HealthView(
            status="ok",
            version=__version__,
            jobs=storage.count_jobs(),
            artifacts=storage.count_artifacts(),
        )

    @app.post(
        "/jobs",
        response_model=JobView,
        status_code=202,
        tags=["packaging"],
        summary="Submit files and start packaging",
    )
    async def submit_job(
        files: Annotated[list[UploadFile], File(description="Small set of files")],
        first_delay_seconds: Annotated[float, Form(ge=0, le=300)] = 0.0,
        retry_delay_seconds: Annotated[float, Form(ge=0, le=300)] = 0.0,
        first_fail: Annotated[bool, Form()] = False,
        retry_fail: Annotated[bool, Form()] = False,
        first_wait_seconds: Annotated[float, Form(ge=0, le=300)] = 10.0,
        max_runtime_seconds: Annotated[float, Form(ge=1, le=3600)] = 900.0,
    ) -> JobView:
        try:
            options = JobOptions(
                first_delay_seconds=first_delay_seconds,
                retry_delay_seconds=retry_delay_seconds,
                first_fail=first_fail,
                retry_fail=retry_fail,
                first_wait_seconds=first_wait_seconds,
                max_runtime_seconds=max_runtime_seconds,
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
                    for err in exc.errors()
                ],
            ) from exc

        payload: list[tuple[str, bytes]] = []
        total = 0
        for upload in files:
            name = _safe_upload_name(upload.filename)
            data = await _read_limited(
                upload,
                settings.max_file_bytes,
                settings.max_total_bytes - total,
                settings.max_total_bytes,
            )
            total += len(data)
            payload.append((name, data))

        try:
            job_id = orchestrator.submit(payload, options)
        except SubmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        job = storage.get_job(job_id)
        assert job is not None
        return job

    @app.get(
        "/jobs",
        response_model=JobList,
        tags=["packaging"],
        summary="List jobs (newest first)",
    )
    def list_jobs(
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> JobList:
        jobs, total = storage.list_jobs(limit, offset)
        return JobList(jobs=jobs, total=total, limit=limit, offset=offset)

    @app.get(
        "/jobs/{job_id}",
        response_model=JobView,
        tags=["packaging"],
        summary="Job status, attempts and published artifact",
    )
    def get_job(job_id: str) -> JobView:
        job = storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.get(
        "/jobs/{job_id}/artifact",
        tags=["packaging"],
        summary="Download the published ZIP",
        response_class=FileResponse,
    )
    def download_artifact(job_id: str):
        job = storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        path = orchestrator.artifact_path(job_id)
        if path is None:
            raise HTTPException(status_code=404, detail="artifact not published")
        row = storage.get_artifact(job_id)
        assert row is not None
        return FileResponse(
            path,
            media_type="application/zip",
            filename=f"{job_id}.zip",
            headers={
                "X-Artifact-SHA256": row["sha256"],
                "X-Artifact-Round": str(row["round"]),
            },
        )

    @app.get(
        "/winners",
        response_model=list[WinnerRecord],
        tags=["packaging"],
        summary="Winner records for every published job",
    )
    def list_winners() -> list[WinnerRecord]:
        return [_winner(row) for row in storage.all_artifacts()]

    @app.get(
        "/jobs/{job_id}/winner",
        response_model=WinnerRecord,
        tags=["packaging"],
        summary="Winning record for one job",
    )
    def get_winner(job_id: str) -> WinnerRecord:
        row = storage.get_artifact(job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="no published artifact")
        return _winner(row)

    # -- staging -------------------------------------------------------
    @app.get(
        "/staging",
        response_model=StagingView,
        tags=["staging"],
        summary="Current local staging directory (job id + file digests)",
    )
    def get_staging() -> StagingView:
        view = staging.get()
        if view is None:
            raise HTTPException(
                status_code=404,
                detail="staging directory is not initialized; call POST /staging/init",
            )
        return view

    @app.post(
        "/staging/init",
        response_model=StagingView,
        status_code=201,
        tags=["staging"],
        summary="Initialize the staging directory from a published ZIP",
    )
    def init_staging(body: StagingInitRequest) -> StagingView:
        return staging.initialize(body.job_id)

    @app.post(
        "/staging/upgrade",
        response_model=StagingView,
        tags=["staging"],
        summary="Apply file additions/replacements/deletions between two jobs",
    )
    def upgrade_staging(body: StagingUpgradeRequest) -> StagingView:
        # A re-submitted upgrade whose target is already current is idempotent
        # and simply reports the current state.
        return staging.upgrade(body.old_job_id, body.new_job_id)

    @app.put(
        "/staging/files/{name}",
        response_model=StagingView,
        tags=["staging"],
        summary="Save one hotfix file while an upgrade is prepared",
    )
    @app.post(
        "/staging/files/{name}",
        response_model=StagingView,
        tags=["staging"],
        summary="Save one hotfix file (POST alias of PUT)",
    )
    async def save_staging_file(
        name: str,
        file: Annotated[UploadFile, File(description="Hotfix file content")],
    ) -> StagingView:
        data = await _read_limited(
            file,
            settings.max_file_bytes,
            settings.max_file_bytes,
            settings.max_file_bytes,
        )
        # The URL is authoritative; the multipart name is ignored so that a
        # hotfix can be uploaded with any client-side filename.
        return await run_in_threadpool(staging.save_hotfix, name, data)

    @app.post(
        "/staging/hotfix",
        response_model=StagingView,
        tags=["staging"],
        summary="Save one hotfix file (name taken from the upload)",
    )
    async def save_staging_hotfix(
        file: Annotated[UploadFile, File(description="Hotfix file content")],
    ) -> StagingView:
        if not file.filename:
            raise HTTPException(status_code=400, detail="hotfix file needs a name")
        data = await _read_limited(
            file,
            settings.max_file_bytes,
            settings.max_file_bytes,
            settings.max_file_bytes,
        )
        return await run_in_threadpool(staging.save_hotfix, file.filename, data)

    @app.get(
        "/staging/files/{name}",
        tags=["staging"],
        summary="Read one file from the current staging directory",
        response_class=Response,
    )
    def read_staging_file(name: str) -> Response:
        found = staging.read_file(name)
        if found is None:
            raise HTTPException(status_code=404, detail="staging file not found")
        entry, data = found
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{_quote(name)}"',
                "X-File-SHA256": entry.sha256,
            },
        )

    @app.exception_handler(StagingError)
    async def _staging_error(_request, exc: StagingError):
        detail = str(exc)
        body: dict = {"detail": detail}
        if isinstance(exc, StagingConflict):
            body["files"] = exc.files
            body["conflicts"] = exc.files
            if exc.files:
                body["detail"] = f"{detail}: {', '.join(exc.files)}"
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.exception_handler(SubmissionError)
    async def _submission_error(_request, exc: SubmissionError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    return app


def _winner(row) -> WinnerRecord:
    return WinnerRecord(
        job_id=row["job_id"],
        round=row["round"],
        sha256=row["sha256"],
        size=row["size"],
        file_count=row["file_count"],
        published_at=_parse(row["published_at"]),
        download_url=f"/jobs/{row['job_id']}/artifact",
    )


def _parse(raw: str):
    from .utils import parse_iso

    return parse_iso(raw)


def _safe_upload_name(name: Optional[str]) -> str:
    """File names are taken verbatim; validation rejects unsafe paths."""
    if not name:
        raise HTTPException(status_code=400, detail="every file needs a name")
    return name


def _quote(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")


async def _read_limited(
    upload: UploadFile, max_file: int, max_remaining: int, max_total: int
) -> bytes:
    limit = min(max_file, max_remaining)
    if limit <= 0:
        raise HTTPException(status_code=413, detail="submission too large")
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            detail = (
                f"submission exceeds {max_total} bytes"
                if limit == max_remaining
                else f"file {upload.filename} exceeds the size limit"
            )
            raise HTTPException(status_code=413, detail=detail)
        chunks.append(chunk)
    await upload.close()
    return b"".join(chunks)


app = create_app()


def main() -> None:  # pragma: no cover - convenience entry point
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
    )


if __name__ == "__main__":
    main()
