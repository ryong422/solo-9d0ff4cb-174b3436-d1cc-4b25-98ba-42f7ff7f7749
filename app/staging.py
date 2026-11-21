"""Local staging directory initialized from published ZIPs.

A duty engineer keeps a local staging tree that mirrors a published CI
artifact, then applies hotfixes to individual files while an upgrade is being
prepared.  The model is deliberately small:

* **Flat files only.**  Only ZIP members without ``/`` are extracted; nested
  entries and directory markers are skipped, and ``manifest.json`` is an
  archive detail that is never materialized.
* **Two jobs per upgrade.**  An upgrade names the *old* job the staging tree
  is based on and the *new* published job.  Only file additions, replacements
  and deletions between the two packages are applied; hotfixes saved on top of
  the old tree survive when the new package does not touch their file.
* **Conflict detection.**  A planned addition whose file already exists, or a
  replacement/deletion whose staging content no longer matches the old
  package, is a conflict.  Every conflicting name is returned and nothing is
  written: the upgrade is all-or-nothing.
* **Atomic switch.**  The merged tree is written to a fresh version directory
  and only then swapped in with ``os.replace``.  A write failure leaves both
  the previous deployment and the saved hotfixes untouched.  SQLite points at
  the version directory, so a restart continues with whichever version was
  committed last.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import Settings
from .models import StagingFileView, StagingView
from .storage import Storage
from .utils import parse_iso

log = logging.getLogger("ci_packager.staging")

MANIFEST_NAME = "manifest.json"

# Upper bound for one extracted package; submission limits already cap every
# individual file, this only guards zip bombs / pathological archives.
MAX_EXTRACTED_BYTES = 64 * 1024 * 1024


class StagingError(ValueError):
    """Client-visible staging failure (maps to 4xx)."""

    status_code = 400


class StagingNotFound(StagingError):
    status_code = 404


class StagingConflict(StagingError):
    status_code = 409

    def __init__(self, message: str, files: list[str]) -> None:
        super().__init__(message)
        self.files = sorted(files)


class StagingWriteError(StagingError):
    """The filesystem refused the change; the old version is still intact."""

    status_code = 500


@dataclass
class _Snapshot:
    job_id: str
    version_id: str
    updated_at: datetime
    files: dict[str, StagingFileView] = field(default_factory=dict)


class StagingManager:
    """Owns the on-disk staging version directories and their state.

    All mutations are serialized by one lock: an upgrade must see a stable
    tree, and a hotfix saved concurrently must land before or after it, never
    halfway through.
    """

    def __init__(self, settings: Settings, storage: Storage) -> None:
        self.settings = settings
        self.storage = storage
        self._lock = threading.RLock()

    # -- helpers -------------------------------------------------------
    def _version_dir(self, version_id: str) -> Path:
        return self.settings.staging_versions_dir / version_id

    def _state(self) -> Optional[_Snapshot]:
        row = self.storage.get_staging_state()
        if row is None:
            return None
        directory = self._version_dir(row["version_id"])
        if not directory.is_dir():
            # Should not happen: the DB row is committed only after the version
            # directory exists, and startup prunes unreferenced directories.
            raise StagingError(
                "staging version directory is missing from the data volume"
            )
        files = _scan(directory)
        return _Snapshot(
            job_id=row["job_id"],
            version_id=row["version_id"],
            updated_at=parse_iso(row["updated_at"]),
            files=files,
        )

    def _require(self) -> _Snapshot:
        snapshot = self._state()
        if snapshot is None:
            raise StagingNotFound(
                "staging directory is not initialized; POST /staging/init first"
            )
        return snapshot

    # -- startup reconciliation ---------------------------------------
    def prune_orphans(self) -> int:
        """Drop version directories and temp trees the state does not use."""
        with self._lock:
            row = self.storage.get_staging_state()
            keep = row["version_id"] if row is not None else None
            removed = 0
            root = self.settings.staging_versions_dir
            if not root.is_dir():
                return 0
            for entry in root.iterdir():
                if entry.name == keep:
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            return removed

    # -- queries -------------------------------------------------------
    def get(self) -> Optional[StagingView]:
        with self._lock:
            snapshot = self._state()
            return None if snapshot is None else _view(snapshot)

    def read_file(self, name: str) -> tuple[StagingFileView, bytes] | None:
        """Read one file and its digest under the same lock as mutations.

        Returning the bytes (not a path) means an upgrade that swaps and
        prunes the version directory cannot yank the file mid-download.
        """
        with self._lock:
            snapshot = self._state()
            if snapshot is None:
                return None
            entry = snapshot.files.get(name)
            if entry is None:
                return None
            path = self._version_dir(snapshot.version_id) / name
            if not path.is_file():
                return None
            return entry, path.read_bytes()

    # -- read a published ZIP -----------------------------------------
    def _read_package(self, job_id: str) -> dict[str, bytes]:
        """Extract the flat files of a published, still-verifiable ZIP."""
        artifact = self.storage.get_artifact(job_id)
        if artifact is None:
            raise StagingNotFound(f"job {job_id} has no published artifact")
        path = self.settings.artifacts_dir / job_id / artifact["zip_name"]
        if not path.is_file():
            raise StagingNotFound(f"artifact for job {job_id} is not available")

        files: dict[str, bytes] = {}
        total = 0
        try:
            with zipfile.ZipFile(path) as zf:
                if zf.testzip() is not None:
                    raise StagingError(f"artifact for job {job_id} is corrupt")
                for info in zf.infolist():
                    name = info.filename
                    if info.is_dir() or name.endswith("/"):
                        continue
                    if "/" in name or "\\" in name:
                        # Nested entries are out of scope: flat files only.
                        continue
                    if name == MANIFEST_NAME:
                        continue
                    _validate_flat_name(name)
                    if name in files:
                        raise StagingError(
                            f"artifact for job {job_id} has duplicate file {name!r}"
                        )
                    total += info.file_size
                    if total > MAX_EXTRACTED_BYTES:
                        raise StagingError(
                            f"artifact for job {job_id} exceeds the staging size limit"
                        )
                    files[name] = zf.read(name)
        except zipfile.BadZipFile as exc:
            raise StagingError(f"artifact for job {job_id} is not a valid ZIP") from exc
        return files

    # -- initialization ------------------------------------------------
    def initialize(self, job_id: str) -> StagingView:
        with self._lock:
            existing = self._state()
            if existing is not None:
                if existing.job_id == job_id:
                    # Re-submitting the same initialization is a no-op; it must
                    # never discard hotfixes saved on top of the tree.
                    return _view(existing)
                raise StagingConflict(
                    "staging directory is already initialized from another job",
                    [],
                )
            files = self._read_package(job_id)
            if not files:
                raise StagingError(
                    f"artifact for job {job_id} contains no flat files to stage"
                )
            version_id = uuid.uuid4().hex
            target = self._version_dir(version_id)
            try:
                _write_tree(target, files)
            except OSError as exc:
                log.error("staging init write failed: %s", exc)
                raise StagingWriteError(
                    "could not write the staging directory; nothing was changed"
                ) from exc
            try:
                created = self.storage.init_staging(job_id, version_id)
            except BaseException:
                shutil.rmtree(target, ignore_errors=True)
                raise
            if not created:
                shutil.rmtree(target, ignore_errors=True)
                raise StagingConflict(
                    "staging directory was initialized concurrently", []
                )
            log.info("staging initialized from job %s (%d files)", job_id, len(files))
            return _view(self._require())

    # -- hotfix while an upgrade is being prepared ---------------------
    def save_hotfix(self, name: str, data: bytes) -> StagingView:
        _validate_flat_name(name)
        if name == MANIFEST_NAME:
            raise StagingError("manifest.json is reserved and is not a staging file")
        if not data:
            raise StagingError(f"file {name} is empty")
        if len(data) > self.settings.max_file_bytes:
            raise StagingError(
                f"file {name} exceeds the {self.settings.max_file_bytes} byte limit"
            )
        with self._lock:
            snapshot = self._require()
            try:
                _write_hotfix(self._version_dir(snapshot.version_id), name, data)
            except OSError as exc:
                log.error("staging hotfix write failed for %s: %s", name, exc)
                raise StagingWriteError(
                    f"could not save hotfix {name!r}; staging is unchanged"
                ) from exc
            if not self.storage.touch_staging(snapshot.job_id, snapshot.version_id):
                raise StagingConflict(
                    "staging state changed while the hotfix was saved", [name]
                )
            log.info("staging hotfix saved: %s", name)
            return _view(self._require())

    # -- upgrade -------------------------------------------------------
    def upgrade(self, old_job_id: str, new_job_id: str) -> StagingView:
        with self._lock:
            snapshot = self._require()
            if snapshot.job_id == new_job_id:
                # Idempotent re-submission: the target is already deployed.
                return _view(snapshot)
            if snapshot.job_id != old_job_id:
                raise StagingConflict(
                    "old_job_id is not the current staging job; upgrade not applied",
                    [],
                )

            new_files = self._read_package(new_job_id)
            old_files = self._read_package(old_job_id)

            additions = new_files.keys() - old_files.keys()
            replacements = {
                name
                for name in new_files.keys() & old_files.keys()
                if new_files[name] != old_files[name]
            }
            deletions = old_files.keys() - new_files.keys()

            conflicts: list[str] = []
            for name in additions:
                if name in snapshot.files:
                    # Something (usually a hotfix) already occupies this name;
                    # the new package does not define it, so applying would
                    # silently discard that content.
                    conflicts.append(name)
            for name in replacements | deletions:
                current = snapshot.files.get(name)
                if current is None or current.sha256 != _sha256(old_files[name]):
                    # The staging copy was hotfixed (or otherwise changed), so
                    # blindly replacing/deleting it would lose the hotfix.
                    conflicts.append(name)
            if conflicts:
                raise StagingConflict(
                    "staging files conflict with the upgrade; upgrade not applied",
                    conflicts,
                )

            merged: dict[str, bytes] = {}
            current_dir = self._version_dir(snapshot.version_id)
            for name in snapshot.files:
                if name in deletions:
                    continue
                if name in replacements:
                    merged[name] = new_files[name]
                else:
                    merged[name] = (current_dir / name).read_bytes()
            for name in additions:
                merged[name] = new_files[name]

            version_id = uuid.uuid4().hex
            target = self._version_dir(version_id)
            try:
                _write_tree(target, merged)
            except OSError as exc:
                log.error("staging upgrade write failed: %s", exc)
                raise StagingWriteError(
                    "could not write the new staging version;"
                    " the previous deployment is unchanged"
                ) from exc
            try:
                switched = self.storage.switch_staging(
                    old_job_id, new_job_id, version_id
                )
            except BaseException:
                shutil.rmtree(target, ignore_errors=True)
                raise
            if not switched:
                shutil.rmtree(target, ignore_errors=True)
                raise StagingConflict(
                    "old_job_id is no longer the current staging job;"
                    " upgrade not applied",
                    [],
                )
            self._prune_versions(keep=version_id)
            log.info(
                "staging upgraded %s -> %s (+%d ~%d -%d, %d files)",
                old_job_id,
                new_job_id,
                len(additions),
                len(replacements),
                len(deletions),
                len(merged),
            )
            return _view(self._require())

    def _prune_versions(self, keep: str) -> None:
        root = self.settings.staging_versions_dir
        for entry in root.iterdir():
            if entry.name == keep:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)


# -- flat-file helpers -------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_flat_name(name: str) -> None:
    if not name or len(name) > 200:
        raise StagingError("file names must be 1-200 characters")
    if "/" in name or "\\" in name:
        raise StagingError(f"only flat file names are supported: {name!r}")
    if name in (".", "..") or "\x00" in name:
        raise StagingError(f"invalid file name: {name!r}")


def _scan(directory: Path) -> dict[str, StagingFileView]:
    files: dict[str, StagingFileView] = {}
    if not directory.is_dir():
        return files
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        files[path.name] = StagingFileView(
            name=path.name, sha256=_sha256(data), size=len(data)
        )
    return files


def _write_tree(directory: Path, files: dict[str, bytes]) -> None:
    """Write a complete version directory atomically, deleting it on failure."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    staging_tmp = directory.with_name(directory.name + ".tmp")
    try:
        _clean(staging_tmp)
        staging_tmp.mkdir(parents=False)
        for name in sorted(files):
            target = staging_tmp / name
            with target.open("wb") as fh:
                fh.write(files[name])
                fh.flush()
                os.fsync(fh.fileno())
        _fsync_dir(staging_tmp)
        os.replace(staging_tmp, directory)
        _fsync_dir(directory.parent)
    except BaseException:
        _clean(staging_tmp)
        raise


def _write_hotfix(directory: Path, name: str, data: bytes) -> None:
    """Atomically replace one flat file inside an existing version directory."""
    target = directory / name
    # The temp file lives beside the version directory, not inside it, so a
    # crash can never leave a partial file visible as part of the deployment.
    tmp = directory.parent / f".hotfix-{uuid.uuid4().hex}"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        _fsync_dir(directory)
    finally:
        tmp.unlink(missing_ok=True)


def _clean(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _view(snapshot: _Snapshot) -> StagingView:
    names = sorted(snapshot.files)
    return StagingView(
        job_id=snapshot.job_id,
        files=[snapshot.files[name] for name in names],
        file_count=len(names),
        updated_at=snapshot.updated_at,
    )


__all__ = [
    "MANIFEST_NAME",
    "StagingConflict",
    "StagingError",
    "StagingManager",
    "StagingNotFound",
    "StagingWriteError",
]
