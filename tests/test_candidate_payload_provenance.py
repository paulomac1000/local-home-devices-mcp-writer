"""SR-03 discriminators: cached historical payload binding to verified identity.

The rehearsal repackages the HISTORICAL provider payload (run 50856910245,
artifact 17461609829). Cache reuse must be bound to the pinned content digest:
substituted, corrupted or stale cached bytes are rejected; a missing payload
is a failed rehearsal, never a skip; and the repackaged metadata separates the
historical source from the tested writer/publisher revisions and states that
this is synthetic rehearsal input, not exact candidate provider evidence.
"""
from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

import rehearsal_support as rs


def _cache(tmp_path: Path, monkeypatch) -> Path:
    cache = tmp_path / "cache"
    (cache / "gh-image").mkdir(parents=True)
    monkeypatch.setattr(rs, "CACHE_DIR", cache)
    return cache / "gh-image"


def _session(tmp_path: Path) -> Path:
    d = tmp_path / "session"
    d.mkdir()
    return d


def test_red_substituted_cache_bytes_rejected(tmp_path: Path, monkeypatch) -> None:
    gh = _cache(tmp_path, monkeypatch)
    (gh / "image.tar.gz").write_bytes(b"substituted payload")  # wrong bytes
    with pytest.raises(RuntimeError, match="pinned digest"):
        rs.candidate_zip.__wrapped__(_session(tmp_path))


def test_red_sha256_file_mismatch_rejected(tmp_path: Path, monkeypatch) -> None:
    payload = b"payload-with-pinned-digest"
    monkeypatch.setattr(rs, "EXPECTED_HISTORICAL_IMAGE_SHA256",
                        hashlib.sha256(payload).hexdigest())
    gh = _cache(tmp_path, monkeypatch)
    (gh / "image.tar.gz").write_bytes(payload)
    (gh / "image.tar.gz.sha256").write_text("0" * 64 + "  image.tar.gz\n")
    with pytest.raises(RuntimeError, match="image.tar.gz.sha256"):
        rs.candidate_zip.__wrapped__(_session(tmp_path))


def test_red_unavailable_payload_is_failure_not_skip(tmp_path: Path, monkeypatch) -> None:
    _cache(tmp_path, monkeypatch)  # empty cache: no archive, no sha file

    def failing_gh(args, *a, **kw):
        import subprocess
        return subprocess.CompletedProcess(args, 1, "", "artifact expired")

    monkeypatch.setattr(rs.subprocess, "run", failing_gh)
    with pytest.raises(RuntimeError, match="unavailable"):
        rs.candidate_zip.__wrapped__(_session(tmp_path))


def test_green_verified_payload_repackages_with_explicit_provenance(
    tmp_path: Path, monkeypatch
) -> None:
    payload = b"pinned payload bytes"
    monkeypatch.setattr(rs, "EXPECTED_HISTORICAL_IMAGE_SHA256",
                        hashlib.sha256(payload).hexdigest())
    monkeypatch.setenv("REHEARSAL_WRITER_REVISION", "1" * 40)
    monkeypatch.setenv("REHEARSAL_PUBLISHER_REVISION", "2" * 40)
    gh = _cache(tmp_path, monkeypatch)
    (gh / "image.tar.gz").write_bytes(payload)
    (gh / "image.tar.gz.sha256").write_text(
        hashlib.sha256(payload).hexdigest() + "  image.tar.gz\n")
    zip_path = rs.candidate_zip.__wrapped__(_session(tmp_path))
    with zipfile.ZipFile(zip_path) as bundle:
        meta = bundle.read("image-metadata.txt").decode()
        assert bundle.read("image.tar.gz") == payload
    assert f"revision={rs.REVISION}" in meta
    assert "provenance=synthetic-repackaged-historical-artifact" in meta
    assert f"source_run_id={rs.REAL_RUN_ID}" in meta
    assert f"source_artifact_id={rs.REAL_ARTIFACT_ID}" in meta
    assert f"source_artifact_name={rs.REAL_ARTIFACT_NAME}" in meta
    assert f"source_provider_head={rs.REVISION}" in meta
    assert f"tested_writer_revision={'1' * 40}" in meta
    assert f"tested_publisher_revision={'2' * 40}" in meta
    assert "NOT exact candidate provider evidence" in meta
    assert "exact-main CI artifact" in meta
