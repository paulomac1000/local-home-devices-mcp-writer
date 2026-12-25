"""Behavioural tests for the quarantine writer provenance boundary."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from scripts.verify_provenance import (
    CANDIDATE_REPOSITORY,
    ProvenanceError,
    verify_downloaded_archive,
    verify_run_and_artifact,
)

REVISION = "a" * 40
RUN_ID = "50769571783"
ARTIFACT_ID = "17424536244"


JOBS_OK = {
    "jobs": [
        {"name": name, "conclusion": "success"}
        for name in ("quality", "test", "exact-wheel", "container", "evidence")
    ]
}
WORKFLOW_FILE_AT_REVISION = {"sha": "blob" + "0" * 38, "name": "ci.yml"}


def _stub_gh(monkeypatch: pytest.MonkeyPatch, run: dict, artifacts: dict,
             *, jobs: dict | None = None, workflow_file: dict | None = None) -> None:
    jobs = jobs if jobs is not None else JOBS_OK
    workflow_file = workflow_file if workflow_file is not None else WORKFLOW_FILE_AT_REVISION

    def fake_gh_api(path: str) -> object:
        if path.split("?")[0].endswith(f"/actions/runs/{RUN_ID}/artifacts"):
            return artifacts
        if path.split("?")[0].endswith(f"/actions/runs/{RUN_ID}/jobs"):
            return jobs
        if path.split("?")[0].endswith(f"/actions/runs/{RUN_ID}"):
            return run
        if path.startswith(f"repos/{CANDIDATE_REPOSITORY}/contents/.github/workflows/ci.yml"):
            return workflow_file
        raise ProvenanceError(f"unexpected gh api path: {path}")

    monkeypatch.setattr("scripts.verify_provenance._gh_api", fake_gh_api)


def _run_payload(head_sha: str = REVISION, conclusion: str = "success") -> dict:
    return {
        "id": int(RUN_ID),
        "head_sha": head_sha,
        "conclusion": conclusion,
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "run_attempt": 1,
        "repository": {"full_name": CANDIDATE_REPOSITORY},
    }


def _artifact_payload(
    *,
    name: str | None = None,
    expired: bool = False,
    digest: str = "sha256:" + "1" * 64,
    artifact_id: str = ARTIFACT_ID,
) -> dict:
    return {
        "artifacts": [
            {
                "id": artifact_id,
                "name": name if name is not None else f"image-{REVISION}",
                "expired": expired,
                "digest": digest,
            }
        ]
    }


def test_run_and_artifact_provenance_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload())
    provenance = verify_run_and_artifact(
        repository=CANDIDATE_REPOSITORY,
        revision=REVISION,
        run_id=RUN_ID,
        artifact_id=ARTIFACT_ID,
    )
    assert provenance.artifact_name == f"image-{REVISION}"
    assert provenance.artifact_digest == "sha256:" + "1" * 64


def test_wrong_repository_is_refused() -> None:
    with pytest.raises(ProvenanceError, match="unexpected candidate repository"):
        verify_run_and_artifact(
            repository="evil/repo",
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_revision_not_matching_run_head_sha_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(head_sha="b" * 40), _artifact_payload())
    with pytest.raises(ProvenanceError, match="does not match revision"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_failed_run_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(conclusion="failure"), _artifact_payload())
    with pytest.raises(ProvenanceError, match="not success"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_artifact_from_another_run_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload(artifact_id="999"))
    with pytest.raises(ProvenanceError, match="does not belong to run"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_wrong_artifact_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload(name="wheel-x"))
    with pytest.raises(ProvenanceError, match="expected"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_expired_artifact_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload(expired=True))
    with pytest.raises(ProvenanceError, match="expired"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def test_missing_provider_digest_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload(digest=""))
    with pytest.raises(ProvenanceError, match="provider archive digest is malformed"):
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )


def _materialize_archive(
    tmp_path: Path,
    *,
    content: bytes = b"image-bytes",
    revision: str = REVISION,
) -> tuple[Path, str, str]:
    """Write a downloaded ZIP and its extraction.

    Returns (path, real zip sha256 digest, real content sha256 digest)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("image.tar.gz", content)
        archive.writestr("image-metadata.txt", f"revision={revision}\n")
    zip_bytes = buffer.getvalue()
    archive_path = tmp_path / "download.zip"
    archive_path.write_bytes(zip_bytes)
    extraction = tmp_path / "extracted"
    extraction.mkdir()
    with zipfile.ZipFile(archive_path) as archive:
        archive.extractall(extraction)
    provider_digest = "sha256:" + hashlib.sha256(zip_bytes).hexdigest()
    content_digest = "sha256:" + hashlib.sha256(content).hexdigest()
    return archive_path, provider_digest, content_digest


def test_downloaded_archive_digest_mismatch_is_refused(tmp_path: Path) -> None:
    archive, _, content_digest = _materialize_archive(tmp_path)
    with pytest.raises(ProvenanceError, match="does not match the provider"):
        verify_downloaded_archive(
            archive,
            provider_archive_digest="sha256:" + "0" * 64,
            expected_content_digest=content_digest,
            revision=REVISION,
        )


def test_image_content_digest_mismatch_is_refused(tmp_path: Path) -> None:
    archive, provider_digest, _ = _materialize_archive(tmp_path)
    with pytest.raises(ProvenanceError, match="image archive digest"):
        verify_downloaded_archive(
            archive,
            provider_archive_digest=provider_digest,
            expected_content_digest="sha256:" + "3" * 64,
            revision=REVISION,
        )


def test_metadata_revision_mismatch_is_refused(tmp_path: Path) -> None:
    archive, provider_digest, content_digest = _materialize_archive(
        tmp_path, revision="c" * 40
    )
    with pytest.raises(ProvenanceError, match="metadata declares revision"):
        verify_downloaded_archive(
            archive,
            provider_archive_digest=provider_digest,
            expected_content_digest=content_digest,
            revision=REVISION,
        )


def test_duplicate_image_archives_are_refused(tmp_path: Path) -> None:
    archive, provider_digest, content_digest = _materialize_archive(tmp_path)
    (archive.parent / "extracted" / "sub").mkdir()
    (archive.parent / "extracted" / "sub" / "image.tar.gz").write_bytes(b"x")
    with pytest.raises(ProvenanceError, match="exactly one image.tar.gz"):
        verify_downloaded_archive(
            archive,
            provider_archive_digest=provider_digest,
            expected_content_digest=content_digest,
            revision=REVISION,
        )


def test_provenance_chain_passes_end_to_end(tmp_path: Path) -> None:
    archive, provider_digest, content_digest = _materialize_archive(tmp_path)
    resolved = verify_downloaded_archive(
        archive,
        provider_archive_digest=provider_digest,
        expected_content_digest=content_digest,
        revision=REVISION,
    )
    assert resolved.name == "image.tar.gz"


def test_placed_root_content_and_metadata_are_verified(tmp_path: Path) -> None:
    import hashlib

    from scripts.verify_provenance import verify_placed

    placed = tmp_path / "placed"
    placed.mkdir()
    (placed / "image.tar.gz").write_bytes(b"image-bytes")
    (placed / "image-metadata.txt").write_text(f"revision={REVISION}\n")
    digest = "sha256:" + hashlib.sha256(b"image-bytes").hexdigest()

    assert verify_placed(placed, expected_content_digest=digest, revision=REVISION).name == (
        "image.tar.gz"
    )
    with pytest.raises(ProvenanceError, match="image archive digest"):
        verify_placed(
            placed,
            expected_content_digest="sha256:" + "4" * 64,
            revision=REVISION,
        )
    (placed / "image-metadata.txt").write_text("revision=c" + "c" * 39 + "\n")
    with pytest.raises(ProvenanceError, match="metadata declares revision"):
        verify_placed(placed, expected_content_digest=digest, revision=REVISION)


def _run_cli(tmp_path: Path, *, head_sha: str = REVISION, conclusion: str = "success"):
    """Run the real CLI against a fake gh binary serving fixture payloads."""
    import os
    import sys

    run = _run_payload(head_sha=head_sha, conclusion=conclusion)
    artifacts = _artifact_payload()
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "run.json").write_text(json.dumps(run))
    (fixtures / "artifacts.json").write_text(json.dumps(artifacts))
    (fixtures / "jobs.json").write_text(json.dumps(JOBS_OK))
    (fixtures / "workflow-file.json").write_text(json.dumps(WORKFLOW_FILE_AT_REVISION))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'case "$2" in\n'
        '  *"/jobs"*) cat "$GH_RUN_FIXTURES/jobs.json" ;;\n'
        '  *artifacts*) cat "$GH_RUN_FIXTURES/artifacts.json" ;;\n'
        '  *contents/*) cat "$GH_RUN_FIXTURES/workflow-file.json" ;;\n'
        '  *"runs/"*) cat "$GH_RUN_FIXTURES/run.json" ;;\n'
        '  *) echo "unexpected: $2" >&2; exit 1 ;;\n'
        "esac\n"
    )
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_RUN_FIXTURES": str(fixtures),
    }
    repo_root = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "verify_provenance.py"),
            "verify-run",
            "--repository",
            CANDIDATE_REPOSITORY,
            "--revision",
            REVISION,
            "--run-id",
            RUN_ID,
            "--artifact-id",
            ARTIFACT_ID,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_cli_verify_run_serializes_and_exits_zero(tmp_path: Path) -> None:
    result = _run_cli(tmp_path)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["head_sha"] == REVISION
    assert payload["conclusion"] == "success"
    assert payload["artifact_name"] == f"image-{REVISION}"
    assert payload["artifact_digest"] == "sha256:" + "1" * 64
    assert payload["workflow_path"] == ".github/workflows/ci.yml"
    assert payload["event"] == "push"
    assert payload["run_id"] == RUN_ID
    assert payload["run_attempt"] == 1
    assert payload["artifact_id"] == ARTIFACT_ID
    assert payload["repository"] == CANDIDATE_REPOSITORY


def test_cli_verify_run_refuses_mismatched_revision(tmp_path: Path) -> None:
    result = _run_cli(tmp_path, head_sha="b" * 40)
    assert result.returncode != 0
    assert "does not match revision" in result.stderr


def test_cli_verify_run_refuses_failed_run(tmp_path: Path) -> None:
    result = _run_cli(tmp_path, conclusion="failure")
    assert result.returncode != 0
    assert "not success" in result.stderr


def _write_oci_archive(tmp_path: Path, content: bytes = b"layer") -> tuple[Path, str]:
    """Build a docker-load style gzip archive with one config blob."""
    import gzip
    import hashlib
    import io
    import json
    import tarfile

    config_bytes = json.dumps({"os": "linux"}).encode()
    config_digest = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
    config_name = config_digest.split(":", 1)[1]
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in (
            (config_name, config_bytes),
            ("manifest.json", json.dumps([{"Config": config_name}]).encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    archive_path = tmp_path / "image.tar.gz"
    with gzip.open(archive_path, "wb") as handle:
        handle.write(buffer.getvalue())
    return archive_path, config_digest


def test_image_config_digest_is_read_from_the_archive(tmp_path: Path) -> None:
    from scripts.verify_provenance import image_config_digest

    archive_path, config_digest = _write_oci_archive(tmp_path)
    assert image_config_digest(archive_path) == config_digest


def test_image_config_digest_refuses_an_archive_without_manifest(tmp_path: Path) -> None:
    import gzip
    import io
    import tarfile

    from scripts.verify_provenance import ProvenanceError, image_config_digest

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("something.txt")
        payload = b"x"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    archive_path = tmp_path / "broken.tar.gz"
    with gzip.open(archive_path, "wb") as handle:
        handle.write(buffer.getvalue())
    with pytest.raises(ProvenanceError, match="manifest.json"):
        image_config_digest(archive_path)


def test_cli_config_digest_reads_the_archive(tmp_path: Path) -> None:
    import subprocess
    import sys

    archive_path, config_digest = _write_oci_archive(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "verify_provenance.py"),
            "config-digest",
            "--archive",
            str(archive_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == config_digest


def _refuse(monkeypatch: pytest.MonkeyPatch, **kwargs) -> str:
    run = _run_payload(
        head_sha=kwargs.pop("head_sha", REVISION),
        conclusion=kwargs.pop("conclusion", "success"),
    )
    run.update(kwargs.pop("run_overrides", {}))
    jobs = kwargs.pop("jobs", None)
    workflow_file = kwargs.pop("workflow_file", None)
    _stub_gh(monkeypatch, run, _artifact_payload(), jobs=jobs, workflow_file=workflow_file)
    with pytest.raises(ProvenanceError) as excinfo:
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )
    return str(excinfo.value)


def test_run_from_another_repository_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _refuse(monkeypatch, run_overrides={"repository": {"full_name": "other/repo"}})
    assert "belongs to" in message


def test_non_canonical_workflow_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _refuse(monkeypatch, run_overrides={"path": ".github/workflows/other.yml"})
    assert "canonical" in message


def test_non_canonical_event_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _refuse(monkeypatch, run_overrides={"event": "repository_dispatch"})
    assert "canonical CI trigger" in message


def test_missing_run_attempt_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _refuse(monkeypatch, run_overrides={"run_attempt": 0})
    assert "run attempt" in message


def test_workflow_file_absent_at_revision_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _refuse(monkeypatch, workflow_file={})
    assert "not present at the tested revision" in message


def test_missing_required_job_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = {"jobs": JOBS_OK["jobs"][:-1]}
    message = _refuse(monkeypatch, jobs=jobs)
    assert "missing required CI jobs" in message


def test_failed_required_job_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = {
        "jobs": [
            job for job in JOBS_OK["jobs"] if job["name"] != "exact-wheel"
        ]
        + [{"name": "exact-wheel", "conclusion": "failure"}]
    }
    message = _refuse(monkeypatch, jobs=jobs)
    assert "did not succeed" in message


def test_truncated_provider_digest_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload(digest="sha256:abc123"))
    with pytest.raises(ProvenanceError) as excinfo:
        verify_run_and_artifact(
            repository=CANDIDATE_REPOSITORY,
            revision=REVISION,
            run_id=RUN_ID,
            artifact_id=ARTIFACT_ID,
        )
    assert "malformed" in str(excinfo.value)


def test_provenance_record_carries_full_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_gh(monkeypatch, _run_payload(), _artifact_payload())
    provenance = verify_run_and_artifact(
        repository=CANDIDATE_REPOSITORY,
        revision=REVISION,
        run_id=RUN_ID,
        artifact_id=ARTIFACT_ID,
    )
    assert provenance.workflow_path == ".github/workflows/ci.yml"
    assert provenance.event == "push"
    assert provenance.run_id == RUN_ID
    assert provenance.run_attempt == 1
    assert provenance.required_jobs == ("quality", "test", "exact-wheel", "container", "evidence")
    assert provenance.artifact_id == ARTIFACT_ID
