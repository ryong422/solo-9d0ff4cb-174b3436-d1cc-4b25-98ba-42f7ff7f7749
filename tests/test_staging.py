"""Staging directory: init from a published ZIP, hotfixes, upgrade semantics."""

from __future__ import annotations

import hashlib
import io
import os
import threading
from pathlib import Path

from conftest import submit, wait_for_state


def _publish(client, files) -> dict:
    job = wait_for_state(client, submit(client, files)["job_id"])
    assert job["state"] == "succeeded", job
    return job


def _init(client, job_id: str):
    return client.post("/staging/init", json={"job_id": job_id})


def _upgrade(client, old_job_id: str, new_job_id: str):
    return client.post(
        "/staging/upgrade",
        json={"old_job_id": old_job_id, "new_job_id": new_job_id},
    )


def _hotfix(client, name: str, data: bytes):
    return client.put(
        f"/staging/files/{name}",
        files={"file": (name, io.BytesIO(data), "application/octet-stream")},
    )


def _files(client) -> dict[str, bytes]:
    body = client.get("/staging").json()
    result = {}
    for entry in body["files"]:
        response = client.get(f"/staging/files/{entry['name']}")
        assert response.status_code == 200
        assert response.headers["x-file-sha256"] == entry["sha256"]
        assert hashlib.sha256(response.content).hexdigest() == entry["sha256"]
        result[entry["name"]] = response.content
    return result


def _client_for(data_dir: Path):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    os.environ["CI_PACKAGER_DATA_DIR"] = str(data_dir)
    try:
        return TestClient(create_app(Settings.from_env()))
    finally:
        os.environ.pop("CI_PACKAGER_DATA_DIR", None)


# -- initialization ----------------------------------------------------


def test_init_extracts_flat_files_and_skips_manifest_and_nested(client):
    job = _publish(
        client,
        [
            ("app.conf", b"port=8080\n"),
            ("run.sh", b"#!/bin/sh\n"),
            ("src/nested.py", b"print('nested')\n"),
            ("docs/readme.md", b"# docs\n"),
        ],
    )
    response = _init(client, job["job_id"])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["job_id"] == job["job_id"]
    assert body["file_count"] == 2
    assert [f["name"] for f in body["files"]] == ["app.conf", "run.sh"]
    assert "manifest.json" not in {f["name"] for f in body["files"]}

    current = client.get("/staging").json()
    assert current["job_id"] == job["job_id"]
    assert current["files"] == body["files"]
    assert _files(client) == {
        "app.conf": b"port=8080\n",
        "run.sh": b"#!/bin/sh\n",
    }


def test_init_rejects_a_package_without_flat_files(client):
    job = _publish(client, [("src/nested.py", b"print(1)\n")])
    response = _init(client, job["job_id"])
    assert response.status_code == 400
    assert client.get("/staging").status_code == 404


def test_init_requires_a_published_artifact(client):
    assert _init(client, "does-not-exist").status_code == 404
    running = submit(client, [("a.txt", b"x")], first_delay_seconds=30)
    assert _init(client, running["job_id"]).status_code == 404
    failed = wait_for_state(
        client,
        submit(client, [("a.txt", b"x")], first_fail="true", retry_fail="true")[
            "job_id"
        ],
    )
    assert failed["state"] == "failed"
    assert _init(client, failed["job_id"]).status_code == 404
    assert client.get("/staging").status_code == 404


def test_init_same_job_is_idempotent_and_keeps_hotfix(client):
    job = _publish(client, [("a.txt", b"one\n")])
    assert _init(client, job["job_id"]).status_code == 201
    assert _hotfix(client, "a.txt", b"hotfixed\n").status_code == 200
    again = _init(client, job["job_id"])
    assert again.status_code == 201
    assert _files(client)["a.txt"] == b"hotfixed\n"


def test_init_from_another_job_conflicts(client):
    first = _publish(client, [("a.txt", b"one\n")])
    second = _publish(client, [("a.txt", b"two\n")])
    assert _init(client, first["job_id"]).status_code == 201
    response = _init(client, second["job_id"])
    assert response.status_code == 409
    assert client.get("/staging").json()["job_id"] == first["job_id"]


# -- hotfixes ----------------------------------------------------------


def test_hotfix_saves_new_and_replaces_existing_file(client):
    job = _publish(client, [("a.txt", b"one\n")])
    assert _init(client, job["job_id"]).status_code == 201

    response = _hotfix(client, "a.txt", b"patched\n")
    assert response.status_code == 200
    body = response.json()
    assert body["job_id"] == job["job_id"]
    assert _files(client)["a.txt"] == b"patched\n"

    response = _hotfix(client, "extra.cfg", b"flag=1\n")
    assert response.status_code == 200
    assert _files(client) == {"a.txt": b"patched\n", "extra.cfg": b"flag=1\n"}


def test_hotfix_upload_by_filename(client):
    job = _publish(client, [("a.txt", b"one\n")])
    _init(client, job["job_id"])
    response = client.post(
        "/staging/hotfix",
        files={"file": ("b.txt", io.BytesIO(b"from form\n"), "text/plain")},
    )
    assert response.status_code == 200
    assert _files(client)["b.txt"] == b"from form\n"


def test_hotfix_put_and_post_are_equivalent(client):
    job = _publish(client, [("a.txt", b"one\n")])
    _init(client, job["job_id"])
    via_put = client.put(
        "/staging/files/a.txt",
        files={"file": ("ignored-name.txt", io.BytesIO(b"put\n"), "text/plain")},
    )
    assert via_put.status_code == 200
    assert _files(client)["a.txt"] == b"put\n"
    via_post = client.post(
        "/staging/files/b.txt",
        files={"file": ("also-ignored.txt", io.BytesIO(b"post\n"), "text/plain")},
    )
    assert via_post.status_code == 200
    assert _files(client)["b.txt"] == b"post\n"


def test_hotfix_rejects_uninitialized_and_bad_names(client):
    response = _hotfix(client, "a.txt", b"x")
    assert response.status_code == 404

    job = _publish(client, [("a.txt", b"one\n")])
    _init(client, job["job_id"])
    assert _hotfix(client, "manifest.json", b"{}").status_code == 400
    assert _hotfix(client, "empty.txt", b"").status_code == 400
    response = client.post(
        "/staging/hotfix",
        files={"file": ("nested/x.txt", io.BytesIO(b"x"), "text/plain")},
    )
    assert response.status_code == 400


# -- upgrade -----------------------------------------------------------


def test_upgrade_applies_only_the_package_delta(client):
    old = _publish(
        client,
        [
            ("keep.txt", b"same\n"),
            ("replace.txt", b"old\n"),
            ("delete.txt", b"gone\n"),
            ("src/nested.py", b"ignored\n"),
        ],
    )
    new = _publish(
        client,
        [
            ("keep.txt", b"same\n"),
            ("replace.txt", b"new\n"),
            ("added.txt", b"fresh\n"),
            ("src/nested.py", b"ignored\n"),
        ],
    )
    assert _init(client, old["job_id"]).status_code == 201
    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["job_id"] == new["job_id"]
    assert _files(client) == {
        "keep.txt": b"same\n",
        "replace.txt": b"new\n",
        "added.txt": b"fresh\n",
    }
    assert {f["name"] for f in body["files"]} == {
        "keep.txt",
        "replace.txt",
        "added.txt",
    }


def test_unrelated_hotfixes_survive_the_upgrade(client):
    old = _publish(
        client,
        [("keep.txt", b"same\n"), ("replace.txt", b"old\n"), ("delete.txt", b"gone\n")],
    )
    new = _publish(
        client,
        [("keep.txt", b"same\n"), ("replace.txt", b"new\n")],
    )
    _init(client, old["job_id"])
    # A hotfix on a file the delta does not touch, plus a brand-new hotfix file.
    assert _hotfix(client, "keep.txt", b"hotfixed keep\n").status_code == 200
    assert _hotfix(client, "ops.cfg", b"temporary\n").status_code == 200

    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 200, response.text
    files = _files(client)
    assert files["keep.txt"] == b"hotfixed keep\n"
    assert files["ops.cfg"] == b"temporary\n"
    assert files["replace.txt"] == b"new\n"
    assert "delete.txt" not in files
    assert response.json()["job_id"] == new["job_id"]


def test_resubmitting_upgrade_when_target_is_current_reports_state(client):
    old = _publish(client, [("a.txt", b"old\n")])
    new = _publish(client, [("a.txt", b"new\n")])
    _init(client, old["job_id"])
    first = _upgrade(client, old["job_id"], new["job_id"])
    assert first.status_code == 200

    again = _upgrade(client, old["job_id"], new["job_id"])
    assert again.status_code == 200
    assert again.json() == first.json()
    # Even with a stale old id the already-current target is just reported.
    assert _upgrade(client, "stale", new["job_id"]).json() == first.json()
    assert _files(client) == {"a.txt": b"new\n"}


def test_upgrade_requires_old_job_to_be_current(client):
    old = _publish(client, [("a.txt", b"old\n")])
    other = _publish(client, [("a.txt", b"other\n")])
    new = _publish(client, [("a.txt", b"new\n")])
    _init(client, old["job_id"])
    response = _upgrade(client, other["job_id"], new["job_id"])
    assert response.status_code == 409
    assert _files(client) == {"a.txt": b"old\n"}
    assert client.get("/staging").json()["job_id"] == old["job_id"]


def test_upgrade_new_job_must_be_published(client):
    old = _publish(client, [("a.txt", b"old\n")])
    _init(client, old["job_id"])
    pending = submit(client, [("a.txt", b"new\n")], first_delay_seconds=30)
    assert _upgrade(client, old["job_id"], pending["job_id"]).status_code == 404
    assert client.get("/staging").json()["job_id"] == old["job_id"]


# -- conflicts ---------------------------------------------------------


def test_added_file_that_already_exists_conflicts(client):
    old = _publish(client, [("a.txt", b"old\n")])
    new = _publish(client, [("a.txt", b"old\n"), ("added.txt", b"package\n")])
    _init(client, old["job_id"])
    assert _hotfix(client, "added.txt", b"local hotfix\n").status_code == 200

    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 409
    assert response.json()["files"] == ["added.txt"]
    assert client.get("/staging").json()["job_id"] == old["job_id"]
    assert _files(client)["added.txt"] == b"local hotfix\n"


def test_modified_file_with_a_hotfix_conflicts_on_replacement(client):
    old = _publish(client, [("a.txt", b"old\n"), ("b.txt", b"same\n")])
    new = _publish(client, [("a.txt", b"new\n"), ("b.txt", b"same\n")])
    _init(client, old["job_id"])
    assert _hotfix(client, "a.txt", b"hotfixed\n").status_code == 200

    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 409
    assert response.json()["conflicts"] == ["a.txt"]
    assert _files(client)["a.txt"] == b"hotfixed\n"
    assert client.get("/staging").json()["job_id"] == old["job_id"]


def test_modified_file_with_a_hotfix_conflicts_on_deletion(client):
    old = _publish(client, [("removed.txt", b"old\n")])
    new = _publish(client, [("other.txt", b"new\n")])
    _init(client, old["job_id"])
    assert _hotfix(client, "removed.txt", b"hotfixed\n").status_code == 200

    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 409
    assert response.json()["files"] == ["removed.txt"]
    assert _files(client)["removed.txt"] == b"hotfixed\n"


def test_all_conflicts_are_reported_and_nothing_is_applied(client):
    old = _publish(
        client,
        [("changed.txt", b"old\n"), ("deleted.txt", b"old\n"), ("same.txt", b"s\n")],
    )
    new = _publish(
        client,
        [("changed.txt", b"new\n"), ("same.txt", b"s\n"), ("added.txt", b"pkg\n")],
    )
    _init(client, old["job_id"])
    _hotfix(client, "changed.txt", b"hot changed\n")
    _hotfix(client, "deleted.txt", b"hot deleted\n")
    _hotfix(client, "added.txt", b"hot added\n")

    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 409
    assert sorted(response.json()["files"]) == [
        "added.txt",
        "changed.txt",
        "deleted.txt",
    ]
    # No partial upgrade: every file and the base job are unchanged.
    assert client.get("/staging").json()["job_id"] == old["job_id"]
    assert _files(client) == {
        "changed.txt": b"hot changed\n",
        "deleted.txt": b"hot deleted\n",
        "added.txt": b"hot added\n",
        "same.txt": b"s\n",
    }


# -- failure and restart ----------------------------------------------


def test_write_failure_keeps_deployment_and_hotfixes(client, monkeypatch):
    old = _publish(client, [("a.txt", b"old\n"), ("keep.txt", b"keep\n")])
    new = _publish(client, [("a.txt", b"new\n"), ("keep.txt", b"keep\n")])
    _init(client, old["job_id"])
    assert _hotfix(client, "keep.txt", b"hotfixed keep\n").status_code == 200
    before = client.get("/staging").json()

    import app.staging as staging_module

    def boom(directory, files):
        raise OSError("disk full")

    monkeypatch.setattr(staging_module, "_write_tree", boom)
    response = _upgrade(client, old["job_id"], new["job_id"])
    assert response.status_code == 500
    assert "unchanged" in response.json()["detail"]

    after = client.get("/staging").json()
    assert after == before
    assert _files(client) == {
        "a.txt": b"old\n",
        "keep.txt": b"hotfixed keep\n",
    }
    # The DB still points at the old job; a later retry succeeds.
    monkeypatch.undo()
    assert _upgrade(client, old["job_id"], new["job_id"]).status_code == 200
    assert _files(client)["a.txt"] == b"new\n"


def test_switch_failure_after_write_keeps_old_state(client, monkeypatch):
    old = _publish(client, [("a.txt", b"old\n")])
    new = _publish(client, [("a.txt", b"new\n")])
    _init(client, old["job_id"])
    before = client.get("/staging").json()
    versions_before = {
        p.name for p in (client.app.state.settings.staging_versions_dir.iterdir())
    }

    staging = client.app.state.staging
    monkeypatch.setattr(
        staging.storage, "switch_staging", lambda *args, **kwargs: False
    )
    response = _upgrade(client, old["job_id"], new["job_id"])
    monkeypatch.undo()
    assert response.status_code == 409
    assert client.get("/staging").json() == before
    assert _files(client) == {"a.txt": b"old\n"}
    # The half-written candidate version was removed.
    versions_after = {
        p.name for p in (client.app.state.settings.staging_versions_dir.iterdir())
    }
    assert versions_after == versions_before


def test_successful_upgrade_survives_restart(tmp_path):
    data_dir = tmp_path / "data"
    with _client_for(data_dir) as client:
        old = _publish(client, [("a.txt", b"old\n"), ("gone.txt", b"x\n")])
        new = _publish(client, [("a.txt", b"new\n"), ("added.txt", b"y\n")])
        _init(client, old["job_id"])
        assert _hotfix(client, "ops.cfg", b"hotfix\n").status_code == 200
        response = _upgrade(client, old["job_id"], new["job_id"])
        assert response.status_code == 200
        expected = _files(client)
        assert expected == {
            "a.txt": b"new\n",
            "added.txt": b"y\n",
            "ops.cfg": b"hotfix\n",
        }
        assert response.json()["job_id"] == new["job_id"]

    with _client_for(data_dir) as client:
        current = client.get("/staging").json()
        assert current["job_id"] == new["job_id"]
        assert _files(client) == expected


def test_hotfix_and_upgrade_interleaved(client):
    """A hotfix and an upgrade racing must leave one complete, valid version."""
    old = _publish(client, [("a.txt", b"old\n"), ("keep.txt", b"keep\n")])
    new = _publish(client, [("a.txt", b"new\n"), ("keep.txt", b"keep\n")])
    _init(client, old["job_id"])

    barrier = threading.Barrier(2)
    outcome: dict[str, object] = {}

    def do_hotfix() -> None:
        barrier.wait()
        response = _hotfix(client, "a.txt", b"hotfix\n")
        outcome["hotfix"] = response.status_code

    def do_upgrade() -> None:
        barrier.wait()
        response = _upgrade(client, old["job_id"], new["job_id"])
        outcome["upgrade"] = response.status_code

    threads = [threading.Thread(target=do_hotfix), threading.Thread(target=do_upgrade)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcome["hotfix"] == 200
    assert outcome["upgrade"] in (200, 409)
    files = _files(client)
    current = client.get("/staging").json()
    if outcome["upgrade"] == 200:
        assert current["job_id"] == new["job_id"]
        assert files["a.txt"] in (b"new\n", b"hotfix\n")
        assert files["keep.txt"] == b"keep\n"
    else:
        assert current["job_id"] == old["job_id"]
        assert files == {"a.txt": b"hotfix\n", "keep.txt": b"keep\n"}


def test_startup_prunes_uncommitted_version_dirs(tmp_path):
    """A crash between writing a version and committing it leaves no trace."""
    data_dir = tmp_path / "data"
    with _client_for(data_dir) as client:
        old = _publish(client, [("a.txt", b"old\n")])
        new = _publish(client, [("a.txt", b"new\n")])
        _init(client, old["job_id"])
        state = client.get("/staging").json()
        versions = data_dir / "staging" / "versions"
        (versions / "uncommitted.tmp").mkdir()
        (versions / "uncommitted.tmp" / "a.txt").write_bytes(b"partial\n")

    # Restart: the stray directory is pruned, committed state survives.
    with _client_for(data_dir) as client:
        assert client.get("/staging").json() == state
        assert _files(client) == {"a.txt": b"old\n"}
        assert {p.name for p in versions.iterdir()} == {
            client.app.state.storage.get_staging_state()["version_id"]
        }
        # And a later upgrade still works against the old job.
        response = _upgrade(client, old["job_id"], new["job_id"])
        assert response.status_code == 200
        assert _files(client) == {"a.txt": b"new\n"}


def test_saved_hotfix_survives_restart(tmp_path):
    data_dir = tmp_path / "data"
    with _client_for(data_dir) as client:
        job = _publish(client, [("a.txt", b"original\n")])
        _init(client, job["job_id"])
        assert _hotfix(client, "a.txt", b"patched\n").status_code == 200
        assert _hotfix(client, "ops.cfg", b"new hotfix\n").status_code == 200
        state = client.get("/staging").json()

    with _client_for(data_dir) as client:
        assert client.get("/staging").json() == state
        assert _files(client) == {
            "a.txt": b"patched\n",
            "ops.cfg": b"new hotfix\n",
        }


def test_upgrade_after_restart_sees_the_restored_hotfixes(tmp_path):
    data_dir = tmp_path / "data"
    with _client_for(data_dir) as client:
        old = _publish(client, [("a.txt", b"old\n"), ("keep.txt", b"keep\n")])
        new = _publish(client, [("a.txt", b"new\n"), ("keep.txt", b"keep\n")])
        _init(client, old["job_id"])
        _hotfix(client, "keep.txt", b"hotfixed\n")

    with _client_for(data_dir) as client:
        # The restored hotfix blocks replacing/deleting the file if it were in
        # the delta; here it is untouched, so the upgrade keeps it.
        response = _upgrade(client, old["job_id"], new["job_id"])
        assert response.status_code == 200
        assert _files(client) == {"a.txt": b"new\n", "keep.txt": b"hotfixed\n"}


def test_hotfix_write_failure_keeps_previous_content(client, monkeypatch):
    job = _publish(client, [("a.txt", b"original\n")])
    _init(client, job["job_id"])
    before = client.get("/staging").json()

    import os as os_module

    real_replace = os_module.replace

    def failing_replace(src, dst):
        if str(dst).endswith("a.txt"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr("app.staging.os.replace", failing_replace)
    response = _hotfix(client, "a.txt", b"broken\n")
    assert response.status_code == 500
    assert "unchanged" in response.json()["detail"]
    monkeypatch.undo()

    assert _files(client)["a.txt"] == b"original\n"
    assert client.get("/staging").json() == before


def test_read_unknown_staging_file_is_404(client):
    job = _publish(client, [("a.txt", b"one\n")])
    _init(client, job["job_id"])
    assert client.get("/staging/files/missing.txt").status_code == 404


def test_openapi_lists_staging_endpoints(client):
    spec = client.get("/openapi.json").json()
    for path in (
        "/staging",
        "/staging/init",
        "/staging/upgrade",
        "/staging/hotfix",
        "/staging/files/{name}",
    ):
        assert path in spec["paths"], path
