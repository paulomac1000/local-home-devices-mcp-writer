"""Focused RED/GREEN for the quarantine-reference classifier (F1).

A stubbed `docker` buildx emits controlled diagnostics so every classification
state can be exercised without a registry. Only a literal diagnostic naming
THIS exact reference authorizes creation (skip_push=false); credential-helper,
transport, wrong-reference and bare-token failures are UNOBSERVABLE and must
never authorize a push (no skip_push output, step fails).
"""
from __future__ import annotations

from pathlib import Path

import pytest

import yaml

from rehearsal_support import JobRunner, QUARANTINE_REPOSITORY, WRITER_WORKFLOW

WRITER_JOB = "quarantine-write"


def writer_workflow() -> dict:
    return yaml.safe_load(WRITER_WORKFLOW.read_text(encoding="utf-8"))

REVISION = "e" * 40
CONFIG = "sha256:" + "c" * 64
MANIFEST = "sha256:" + "a" * 64
REGISTRY = "127.0.0.1:15999"
REF = f"{REGISTRY}/{QUARANTINE_REPOSITORY}:sha-{REVISION}"

FAKE_DOCKER = """#!/usr/bin/env bash
set -u
args="$*"
if [[ "$args" == *"--raw"* ]]; then
  if [ -n "${FAKE_RAW_RC:-}" ] && [ "${FAKE_RAW_RC}" -ne 0 ]; then
    printf '%s\\n' "${FAKE_ERR:-}" >&2
    exit "${FAKE_RAW_RC}"
  fi
  printf '{"config":{"digest":"%s"}}\\n' "${FAKE_CONFIG_DIGEST:-}"
  exit 0
fi
if [[ "$args" == *"--format"* && "$args" == *"Manifest.Digest"* ]]; then
  if [ -n "${FAKE_MANIFEST_DIGEST:-}" ]; then
    printf '%s\\n' "${FAKE_MANIFEST_DIGEST}"
    exit 0
  fi
  printf '%s\\n' "${FAKE_ERR:-}" >&2
  exit "${FAKE_RC:-1}"
fi
exit 2
"""


def _run(tmp_path: Path, scenario: dict):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    wf = writer_workflow()
    job = JobRunner(tmp_path / "work", path_prepend=[bin_dir], cwd=tmp_path)
    env = {
        "WRITER_REGISTRY": REGISTRY,
        "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        "REVISION": REVISION,
        "CONFIG_ID": CONFIG,
        **scenario,
    }
    return job.run(step_script_safe(wf), env)


def step_script_safe(wf: dict) -> str:
    from rehearsal_support import step_script
    return step_script(wf, "quarantine-write",
                       "Classify the quarantine reference before any mutation")


def test_absent_genuine_diagnostic_authorizes_creation(tmp_path: Path) -> None:
    result = _run(tmp_path, {"FAKE_RC": "1", "FAKE_ERR": f"ERROR: {REF}: not found"})
    assert result.ok, result.proc.stderr
    assert result.outputs.get("skip_push") == "false"


def test_absent_wrapped_diagnostic_authorizes_creation(tmp_path: Path) -> None:
    result = _run(tmp_path, {"FAKE_RC": "1",
                             "FAKE_ERR": f"ERROR: tcp: {REF}: manifest unknown"})
    assert result.ok, result.proc.stderr
    assert result.outputs.get("skip_push") == "false"


@pytest.mark.parametrize("scenario", [
    # credential-helper failure contains 'not found' but is NOT absence
    {"FAKE_RC": "1", "FAKE_ERR": 'error getting credentials - err: exec: "docker-credential-desktop": executable file not found in $PATH'},
    # unrelated reference diagnostic must not classify THIS reference
    {"FAKE_RC": "1", "FAKE_ERR": f"ERROR: {REF}-other: not found"},
    {"FAKE_RC": "1", "FAKE_ERR": f"ERROR: {REGISTRY}/other-repo:sha-{REVISION}: not found"},
    {"FAKE_RC": "1", "FAKE_ERR": "ERROR: NAME_UNKNOWN"},
    {"FAKE_RC": "1", "FAKE_ERR": "unauthorized: authentication required"},
], ids=["credential-helper", "longer-tag-wrong-ref", "other-repo", "bare-token", "auth"])
def test_unobservable_never_authorizes_push(tmp_path: Path, scenario: dict) -> None:
    result = _run(tmp_path, scenario)
    assert not result.ok, "an unobservable failure must fail the step"
    assert "REF_UNOBSERVABLE" in result.proc.stderr
    assert "skip_push" not in result.outputs, (
        "UNOBSERVABLE must not set any push authorization"
    )


def test_present_matching_config_is_idempotent(tmp_path: Path) -> None:
    result = _run(tmp_path, {"FAKE_MANIFEST_DIGEST": MANIFEST,
                             "FAKE_CONFIG_DIGEST": CONFIG})
    assert result.ok, result.proc.stderr
    assert result.outputs.get("skip_push") == "true"
    assert result.outputs.get("registry_digest") == MANIFEST


def test_present_conflicting_config_refuses(tmp_path: Path) -> None:
    result = _run(tmp_path, {"FAKE_MANIFEST_DIGEST": MANIFEST,
                             "FAKE_CONFIG_DIGEST": "sha256:" + "b" * 64})
    assert not result.ok
    assert "REF_CONFLICT" in result.proc.stderr
    assert "skip_push" not in result.outputs, "CONFLICT must set no push authorization"


def test_present_but_raw_manifest_unreadable_is_unobservable(tmp_path: Path) -> None:
    result = _run(tmp_path, {"FAKE_MANIFEST_DIGEST": MANIFEST,
                             "FAKE_RAW_RC": "1", "FAKE_ERR": "transport error"})
    assert not result.ok
    assert "REF_UNOBSERVABLE" in result.proc.stderr
    assert "skip_push" not in result.outputs
