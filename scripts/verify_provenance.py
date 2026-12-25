"""Provenance boundary for the restricted quarantine writer.

Every dispatch input is only a claim. This module re-derives the truth from the
provider (GitHub) before the writer is allowed to touch a registry:

- the CI run must belong to the candidate repository, have terminated with
  SUCCESS and its head SHA must equal the claimed revision;
- the claimed artifact must belong to that run, carry the canonical image
  artifact name, not be expired, and its provider archive digest must equal the
  expected value;
- the downloaded archive's bytes and the exact image archive inside it must
  match the expected content digest;
- the image metadata shipped next to the archive must carry the same source
  revision.

The four digest kinds are deliberately distinct and never interchangeable:
provider archive digest (GitHub artifact ZIP), content digest (image.tar.gz
bytes), image config digest (OCI config) and registry manifest digest (after
push).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

CANDIDATE_REPOSITORY = "paulomac1000/local-home-devices-mcp"
IMAGE_ARTIFACT_PREFIX = "image-"
# Canonical provider identity: only the fleet CI workflow at the claimed
# revision, on its normal triggers, with every required job verdict SUCCESS,
# may qualify an image artifact for the writer.
CANONICAL_CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
REQUIRED_CI_JOBS = ("quality", "test", "exact-wheel", "container", "evidence")
ALLOWED_CI_EVENTS = frozenset({"push", "pull_request"})


class ProvenanceError(Exception):
    """The claimed provenance does not match the provider; refuse to write."""


@dataclass(frozen=True, slots=True)
class RunProvenance:
    repository: str
    head_sha: str
    conclusion: str
    workflow_path: str
    workflow_revision: str
    event: str
    run_id: str
    run_attempt: int
    required_jobs: tuple[str, ...]
    artifact_id: str
    artifact_name: str
    artifact_digest: str


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("verify-run")
    run.add_argument("--repository", default=CANDIDATE_REPOSITORY)
    run.add_argument("--revision", required=True)
    run.add_argument("--run-id", required=True)
    run.add_argument("--artifact-id", required=True)
    config = sub.add_parser("config-digest")
    config.add_argument("--archive", required=True, type=Path)
    placed = sub.add_parser("verify-placed")
    placed.add_argument("--placed-dir", required=True, type=Path)
    placed.add_argument("--expected-content-digest", required=True)
    placed.add_argument("--revision", required=True)
    args = parser.parse_args(argv)
    if args.command == "config-digest":
        print(image_config_digest(args.archive))
    elif args.command == "verify-run":
        provenance = verify_run_and_artifact(
            repository=args.repository,
            revision=args.revision,
            run_id=args.run_id,
            artifact_id=args.artifact_id,
        )
        print(json.dumps(dataclasses.asdict(provenance), sort_keys=True))
    else:
        resolved = verify_placed(
            args.placed_dir,
            expected_content_digest=args.expected_content_digest,
            revision=args.revision,
        )
        print(resolved)
    return 0


def _gh_api(path: str) -> object:
    result = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise ProvenanceError(f"gh api {path} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def verify_run_and_artifact(
    *,
    repository: str,
    revision: str,
    run_id: str,
    artifact_id: str,
) -> RunProvenance:
    """The run must be a successful candidate run at this revision."""
    if repository != CANDIDATE_REPOSITORY:
        raise ProvenanceError(f"unexpected candidate repository: {repository!r}")

    run = _gh_api(f"repos/{repository}/actions/runs/{run_id}")
    if not isinstance(run, dict):
        raise ProvenanceError("run payload is not an object")
    run_repository = (run.get("repository") or {}).get("full_name") if isinstance(
        run.get("repository"), dict
    ) else None
    if run_repository != repository:
        raise ProvenanceError(
            f"run {run_id} belongs to {run_repository!r}, not {repository!r}"
        )
    if str(run.get("head_sha", "")) != revision:
        raise ProvenanceError(
            f"run {run_id} head_sha {run.get('head_sha')!r} does not match revision {revision!r}"
        )
    if run.get("conclusion") != "success":
        raise ProvenanceError(
            f"run {run_id} conclusion is {run.get('conclusion')!r}, not success"
        )
    workflow_path = str(run.get("path", ""))
    if workflow_path != CANONICAL_CI_WORKFLOW_PATH:
        raise ProvenanceError(
            f"run {run_id} executed workflow {workflow_path!r}, "
            f"expected the canonical {CANONICAL_CI_WORKFLOW_PATH!r}"
        )
    event = str(run.get("event", ""))
    if event not in ALLOWED_CI_EVENTS:
        raise ProvenanceError(f"run {run_id} event {event!r} is not a canonical CI trigger")
    try:
        run_attempt = int(run.get("run_attempt", 0))
    except (TypeError, ValueError):
        run_attempt = 0
    if run_attempt < 1:
        raise ProvenanceError(f"run {run_id} has no usable run attempt")
    workflow_file = _gh_api(
        f"repos/{repository}/contents/{CANONICAL_CI_WORKFLOW_PATH}?ref={revision}"
    )
    if not isinstance(workflow_file, dict) or not workflow_file.get("sha"):
        raise ProvenanceError(
            f"canonical workflow file is not present at the tested revision {revision!r}"
        )

    jobs_payload = _gh_api(f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100")
    job_entries = jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
    if not isinstance(job_entries, list):
        raise ProvenanceError("run has no jobs array")
    verdicts = {
        str(job.get("name")): str(job.get("conclusion")) for job in job_entries
    }
    missing = [name for name in REQUIRED_CI_JOBS if name not in verdicts]
    if missing:
        raise ProvenanceError(f"run {run_id} is missing required CI jobs: {sorted(missing)}")
    failed = [
        name for name in REQUIRED_CI_JOBS if verdicts.get(name) != "success"
    ]
    if failed:
        raise ProvenanceError(
            f"run {run_id} required CI jobs did not succeed: {sorted(failed)}"
        )

    artifacts = _gh_api(f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100")
    entries = artifacts.get("artifacts") if isinstance(artifacts, dict) else None
    if not isinstance(entries, list):
        raise ProvenanceError("artifact listing has no artifacts array")
    match = next((a for a in entries if str(a.get("id")) == artifact_id), None)
    if match is None:
        raise ProvenanceError(
            f"artifact {artifact_id} does not belong to run {run_id}"
        )
    expected_name = f"{IMAGE_ARTIFACT_PREFIX}{revision}"
    if str(match.get("name")) != expected_name:
        raise ProvenanceError(
            f"artifact {artifact_id} is {match.get('name')!r}, expected {expected_name!r}"
        )
    if match.get("expired") is True:
        raise ProvenanceError(f"artifact {artifact_id} has expired")
    provider_digest = str(match.get("digest", ""))
    import re

    if not re.fullmatch(r"sha256:[0-9a-f]{64}", provider_digest):
        raise ProvenanceError(
            f"artifact {artifact_id} provider archive digest is malformed: {provider_digest!r}"
        )
    return RunProvenance(
        repository=repository,
        head_sha=revision,
        conclusion="success",
        workflow_path=workflow_path,
        workflow_revision=str(workflow_file.get("sha")),
        event=event,
        run_id=str(run.get("id", run_id)),
        run_attempt=run_attempt,
        required_jobs=tuple(REQUIRED_CI_JOBS),
        artifact_id=str(artifact_id),
        artifact_name=expected_name,
        artifact_digest=provider_digest,
    )


def verify_placed(
    placed_dir: Path,
    *,
    expected_content_digest: str,
    revision: str,
) -> Path:
    """Verify the placed image archive after canonical materialization."""
    members = [p for p in placed_dir.rglob("*") if p.is_file() and not p.is_symlink()]
    archive_members = [p for p in members if p.name == "image.tar.gz"]
    if len(archive_members) != 1:
        raise ProvenanceError("placed image root must contain exactly one image.tar.gz")
    observed_content = hashlib.sha256(archive_members[0].read_bytes()).hexdigest()
    if f"sha256:{observed_content}" != expected_content_digest:
        raise ProvenanceError(
            f"image archive digest sha256:{observed_content} does not match the expected "
            f"{expected_content_digest}"
        )
    metadata_members = [p for p in members if p.name == "image-metadata.txt"]
    if len(metadata_members) != 1:
        raise ProvenanceError("placed image root must contain exactly one image-metadata.txt")
    declared_revision = ""
    for line in metadata_members[0].read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key == "revision":
            declared_revision = value.strip()
            break
    if declared_revision != revision:
        raise ProvenanceError(
            f"image metadata declares revision {declared_revision!r}, expected {revision!r}"
        )
    return archive_members[0]


def image_config_digest(image_archive: Path) -> str:
    """Read the OCI config digest from the loaded image archive.

    The Docker image ID is store-dependent (overlay2 vs containerd snapshotter)
    and must never stand in for the config digest: the digest is read from the
    archive's own manifest.json -> Config blob.
    """
    import gzip
    import tarfile

    with gzip.open(image_archive, "rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r:") as archive:
            try:
                manifest_member = archive.extractfile("manifest.json")
            except KeyError:
                manifest_member = None
            if manifest_member is None:
                raise ProvenanceError("image archive has no manifest.json")
            manifest = json.loads(manifest_member.read())
            if not isinstance(manifest, list) or len(manifest) != 1:
                raise ProvenanceError("image archive manifest.json is not a single entry")
            config_path = manifest[0].get("Config")
            if not isinstance(config_path, str) or not config_path:
                raise ProvenanceError("image archive manifest has no Config entry")
            try:
                config_member = archive.extractfile(config_path)
            except KeyError:
                config_member = None
            if config_member is None:
                raise ProvenanceError(f"image archive has no config blob {config_path!r}")
            digest = hashlib.sha256(config_member.read()).hexdigest()
    return f"sha256:{digest}"


def verify_downloaded_archive(
    archive_path: Path,
    *,
    provider_archive_digest: str,
    expected_content_digest: str,
    revision: str,
) -> Path:
    """The downloaded ZIP must match the provider digest; the image archive
    inside must match the expected content digest, and the metadata shipped
    beside it must name the same source revision."""
    observed_zip = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if f"sha256:{observed_zip}" != provider_archive_digest:
        raise ProvenanceError(
            f"downloaded archive digest sha256:{observed_zip} does not match the provider"
        )
    members = sorted(p for p in archive_path.parent.rglob("*") if p.is_file())
    archive_members = [p for p in members if p.name == "image.tar.gz"]
    if len(archive_members) != 1:
        raise ProvenanceError("archive must contain exactly one image.tar.gz")
    observed_content = hashlib.sha256(archive_members[0].read_bytes()).hexdigest()
    if f"sha256:{observed_content}" != expected_content_digest:
        raise ProvenanceError(
            f"image archive digest sha256:{observed_content} does not match the expected "
            f"{expected_content_digest}"
        )
    metadata_members = [p for p in members if p.name == "image-metadata.txt"]
    if len(metadata_members) != 1:
        raise ProvenanceError("archive must contain exactly one image-metadata.txt")
    declared_revision = ""
    for line in metadata_members[0].read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key == "revision":
            declared_revision = value.strip()
            break
    if declared_revision != revision:
        raise ProvenanceError(
            f"image metadata declares revision {declared_revision!r}, expected {revision!r}"
        )
    return archive_members[0]


if __name__ == "__main__":
    raise SystemExit(main())
