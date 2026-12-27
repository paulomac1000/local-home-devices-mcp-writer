"""Behavioral rehearsal of the full quarantine writer and publisher chain.

RED/GREEN contract (campaign lhd-v2-pr-train R6): the harness executes the
production step scripts extracted verbatim from the workflow YAML against a
controlled provider, the real candidate image bytes and disposable registries.

Positive path covers the writer chain, the orchestrate dispatch/receipt
binding, the read-only quarantined-image smoke test and the registry-to-
registry promotion, in that order. Negative paths prove each forged or
unobservable input is refused before any mutation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml

from rehearsal_support import (
    assert_declared_writer_coordinates,
    assert_writer_revision_provisioned,
    provisioned_publisher,
    PRODUCTION_REPOSITORY,
    QUARANTINE_REPOSITORY,
    REPO_ROOT,
    REGISTRY_PASSWORD,
    REGISTRY_USER,
    REAL_ARTIFACT_ID,
    REAL_ARTIFACT_NAME,
    REAL_RUN_ID,
    REVISION,
    WRITER_PIN,
    WRITER_REF,
    JobRunner,
    MaterializerProvider,
    build_candidate_zip,
    docker,
    docker_login,
    docker_logout,
    load_workflow,
    materializer_loader,
    make_provider_dir,
    provider_store_path,
    registry_catalog_digest,
    requires_docker,
    run_step,
    step_script,
    write_provider,
)

pytestmark = [pytest.mark.rehearsal, requires_docker]

WRITER_JOB = "quarantine-write"


def writer_workflow() -> dict:
    return load_workflow(REPO_ROOT / ".github/workflows/quarantine-writer.yml")


def publish_workflow() -> dict:
    publisher = provisioned_publisher()
    assert publisher.is_file(), f"publisher workflow not found: {publisher}"
    return load_workflow(publisher)


@pytest.fixture(scope="session")
def provider_dir(tmp_path_factory) -> Path:
    return make_provider_dir(tmp_path_factory)


@pytest.fixture(scope="session")
def synth(provider_dir: Path, candidate_zip: Path, candidate_metadata: dict) -> dict:
    """Controlled provider truth: real image bytes under the writer's name contract."""
    zip_path, zip_digest = build_candidate_zip(
        Path(candidate_zip).parent.parent, candidate_zip, candidate_metadata
    )
    artifacts_payload = {
        "artifacts": [
            {
                "id": int(REAL_ARTIFACT_ID),
                "name": f"image-{REVISION}",
                "digest": zip_digest,
                "expired": False,
                "size_in_bytes": zip_path.stat().st_size,
            }
        ],
        "total_count": 1,
    }
    return {
        "zip_path": zip_path,
        "zip_digest": zip_digest,
        "artifacts_payload": artifacts_payload,
        "content_digest": candidate_metadata["content_digest"],
        "config_digest": candidate_metadata["config_digest"],
    }


@pytest.fixture()
def writer_workdir(tmp_path: Path) -> Path:
    d = tmp_path / "writer-job"
    d.mkdir()
    return d


def base_inputs(content_digest: str | None = None) -> dict[str, str]:
    return {
        "REVISION": REVISION,
        "RUN_ID": REAL_RUN_ID,
        "ARTIFACT_ID": REAL_ARTIFACT_ID,
        "CONTENT_DIGEST": content_digest or "",
        # mock-only value; real registries come from the session fixtures
        "WRITER_REGISTRY": "127.0.0.1:15999",
        "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        "QUARANTINE_ACTOR": REGISTRY_USER,
        "QUARANTINE_PASSWORD": REGISTRY_PASSWORD,
        "PRODUCTION_REPOSITORY": PRODUCTION_REPOSITORY,
        "WRITER_REPOSITORY": "paulomac1000/local-home-devices-mcp-writer",
        # rendered production env block of the validation step (fixed values a
        # dispatch payload cannot influence)
        "AUTHORIZED_REGISTRY": "ghcr.io",
        "AUTHORIZED_QUARANTINE_REPOSITORY": "paulomac1000/local-home-devices-mcp-quarantine",
        "WRITER_REHEARSAL_TARGET": "0",
    }


def dispatch_env(store_digest: str) -> dict[str, str]:
    """Environment the publisher's orchestrate job would pass to the writer."""
    return {
        **base_inputs(store_digest),
        "RUN_ID": REAL_RUN_ID,
    }


def placed_dir(workdir: Path) -> Path:
    return workdir / "runner-temp" / "artifacts" / "image"


def seed_placed_from_zip(workdir: Path, zip_path: Path) -> None:
    """Materialize the placed layout the way the canonical materializer does.

    Used only by negative-path tests that do not exercise the materializer
    itself; the positive path runs the canonical materializer verbatim.
    """
    target = placed_dir(workdir)
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as bundle:
        for name in bundle.namelist():
            (target / name).write_bytes(bundle.read(name))


# ---------------------------------------------------------------------------
# static contract assertions (workflow topology and dataflow)
# ---------------------------------------------------------------------------

def test_publisher_consumes_only_declared_job_outputs() -> None:
    wf = publish_workflow()
    validate_outputs = set(wf["jobs"]["validate"].get("outputs", {}))
    orchestrate_outputs = set(wf["jobs"]["orchestrate"].get("outputs", {}))
    publish_text = yaml.safe_dump(wf["jobs"]["publish"])
    orchestrate_text = yaml.safe_dump(wf["jobs"]["orchestrate"])
    verify_text = yaml.safe_dump(wf["jobs"]["verify-quarantine"])
    for consumer_text, consumer in ((publish_text, "publish"), (orchestrate_text, "orchestrate"),
                                    (verify_text, "verify-quarantine")):
        assert "needs.validate.outputs.quarantine_digest" not in consumer_text, (
            f"{consumer} reads quarantine_digest from validate, which never declares it"
        )
    assert "quarantine_digest" in orchestrate_outputs
    assert "needs.orchestrate.outputs.quarantine_digest" in publish_text
    for output in ("revision", "version", "release_tag", "notes_sha256",
                   "ci_run_id", "artifact_id", "content_digest"):
        assert output in validate_outputs
    # EXPECTED_DIGEST consumers must all resolve against the real producer.
    for step in wf["jobs"]["publish"]["steps"]:
        env = step.get("env") or {}
        for value in env.values():
            if "quarantine_digest" in str(value):
                assert "needs.orchestrate.outputs" in str(value), value


def test_writer_publishes_receipt_and_cleans_credentials() -> None:
    wf = writer_workflow()
    steps = wf["jobs"][WRITER_JOB]["steps"]
    upload = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert upload, "writer never uploads the transfer receipt"
    with_spec = upload[0]["with"]
    assert with_spec["if-no-files-found"] == "error"
    assert with_spec["name"].startswith("quarantine-write-receipt-")
    assert "${{ runner.temp }}" in with_spec["path"]
    pinned = upload[0]["uses"].split("@")[1]
    assert len(pinned) == 40, "upload-artifact must be pinned to a full commit SHA"
    push_steps = [s for s in steps if s.get("name", "").startswith("Tag and push")]
    assert push_steps and "docker logout" not in push_steps[0]["run"], (
        "push step must not destroy registry credentials before the final readback"
    )
    cleanup = [s for s in steps if s.get("name", "").lower().startswith("clean")]
    assert cleanup and cleanup[0].get("if") == "always()", (
        "registry credential cleanup must run regardless of the outcome"
    )
    receipt = [s for s in steps if s.get("name", "").startswith("Write the transfer receipt")][0]
    assert 'os.environ["RUNNER_TEMP"]' in receipt["run"], (
        "receipt verification must expand RUNNER_TEMP through os.environ, not a quoted heredoc"
    )
    assert '$RUNNER_TEMP/artifacts/image' not in receipt["run"]


def test_writer_loads_and_confirms_the_exact_image() -> None:
    wf = writer_workflow()
    steps = wf["jobs"][WRITER_JOB]["steps"]
    load = [s for s in steps if s.get("name", "").startswith("Load the exact")]
    assert load, "writer never loads the verified image.tar.gz"
    script = load[0]["run"]
    assert "docker load" in script
    assert "docker save" in script, (
        "the loaded image identity must be confirmed store-independently (round-trip)"
    )
    assert "image_config_digest" in script or "CONFIG_ID" in script


# ---------------------------------------------------------------------------
# positive path
# ---------------------------------------------------------------------------

def test_full_positive_path_rehearsal(
    provider_dir: Path,
    writer_workdir: Path,
    synth: dict,
    quarantine_registry: dict,
    promotion_registry: dict,
    standards_src: Path,
) -> None:
    wf = writer_workflow()
    publish = publish_workflow()
    # the DECLARED writer coordinates are a property of the qualified
    # PUBLISHER workflow, not of the writer workflow under rehearsal
    assert_declared_writer_coordinates(publish)
    job = JobRunner(writer_workdir, path_prepend=[provider_dir], cwd=REPO_ROOT)
    rehearsal_flag = {"WRITER_REHEARSAL_TARGET": "1"}

    # (1) exact source identity of the writer under test: the provisioned
    # revision must be the checkout HEAD, the tree pristine and the executed
    # workflow bytes identical to that revision. An ancestry check alone would
    # not prove exact source identity.
    assert_writer_revision_provisioned()
    head = subprocess.run(["git", "rev-parse", "HEAD"],
                          cwd=REPO_ROOT, capture_output=True, text=True)
    assert head.returncode == 0, head.stderr
    detached = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"],
                              cwd=REPO_ROOT, capture_output=True, text=True)
    assert detached.returncode != 0, (
        "the writer checkout must be a DETACHED exact revision, not a branch: "
        f"{detached.stdout.strip()} would move with future commits"
    )
    assert head.stdout.strip() == WRITER_PIN, (
        f"checkout HEAD {head.stdout.strip()[:12]} != the provisioned "
        f"revision {WRITER_PIN[:12]}; run the rehearsal from an exact "
        "detached checkout of the qualified writer"
    )
    pristine = subprocess.run(["git", "status", "--porcelain"],
                              cwd=REPO_ROOT, capture_output=True, text=True)
    assert pristine.returncode == 0, pristine.stderr
    assert not pristine.stdout.strip(), (
        "writer checkout is dirty; a qualified rehearsal requires pristine "
        f"source: {pristine.stdout[:200]}"
    )
    pinned_workflow = subprocess.run(
        ["git", "show", f"{WRITER_PIN}:.github/workflows/quarantine-writer.yml"],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    current_workflow = (REPO_ROOT / ".github/workflows/quarantine-writer.yml").read_text(encoding="utf-8")
    assert pinned_workflow.stdout == current_workflow, (
        "quarantine-writer.yml drifted from the provisioned revision; "
        "re-qualify before rehearsing"
    )

    # (2) dispatch input validation
    inputs = {**base_inputs(synth["content_digest"]),
              "WRITER_REGISTRY": quarantine_registry["registry"],
              "QUARANTINE_ACTOR": quarantine_registry["username"],
              "QUARANTINE_PASSWORD": quarantine_registry["password"],
              # session-scoped insecure-registry configuration for every step
              # that drives a containers-image tool (skopeo promotion)
              "CONTAINERS_REGISTRIES_CONF": str(quarantine_registry["registry_dropin"])}
    result = job.run(step_script(wf, WRITER_JOB, "Validate dispatch input formats"),
                     {**inputs, **rehearsal_flag})
    assert result.ok, result.proc.stderr

    # (3) provider provenance verification (controlled provider)
    write_provider(provider_dir, artifact_digest=synth["zip_digest"],
                   artifact_name=f"image-{REVISION}")
    env = {**inputs, "GH_TOKEN": "rehearsal", "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
           "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")}
    result = job.run(step_script(wf, WRITER_JOB, "Verify run and artifact provenance against the provider"), env)
    assert result.ok, result.proc.stderr
    provenance = json.loads(result.proc.stdout.strip().splitlines()[-1])
    assert provenance["artifact_digest"] == synth["zip_digest"]

    # (4-6) canonical materialization against the controlled provider
    standards = REPO_ROOT / ".standards" / "scripts" / "materialize_exact_artifacts.py"
    materializer_loader(standards)
    server = MaterializerProvider(writer_workdir / "provider-http",
                                  synth["artifacts_payload"], synth["zip_path"], REAL_ARTIFACT_ID)
    try:
        mat_env = {
            **inputs,
            "CANDIDATE_REPOSITORY": "paulomac1000/local-home-devices-mcp",
            "EVIDENCE_RUN_ID": REAL_RUN_ID,
            "GITHUB_TOKEN": "rehearsal",
            "PYTHONDONTWRITEBYTECODE": "1",
            "REHEARSAL_STANDARDS_SRC": str(standards_src),
            "REHEARSAL_API_ROOT": server.root,
        }
        result = job.run(
            step_script(wf, WRITER_JOB,
                        "Materialize the exact image artifact (provider digest, bounded extraction)"),
            mat_env,
        )
        assert result.ok, result.proc.stderr
        receipts = json.loads(result.proc.stdout)
        material_receipt = next(r for r in receipts if isinstance(r, dict) and r.get("name") == f"image-{REVISION}")
        # provider-pinned binding: the downloaded artifact id and digest must be
        # exactly the qualified pair, not another artifact with the same name.
        assert str(material_receipt["id"]) == REAL_ARTIFACT_ID
        assert material_receipt["digest"] == synth["zip_digest"]
    finally:
        server.stop()

    # (7) placed content verification
    result = job.run(step_script(wf, WRITER_JOB, "Verify placed content digest and source revision"),
                     {**inputs, "REHEARSAL_NOTE": "step reads RUNNER_TEMP"})
    assert result.ok, result.proc.stderr

    # (8) archive config identity
    result = job.run(step_script(wf, WRITER_JOB, "Read the image config identity from the archive"), inputs)
    assert result.ok, result.proc.stderr
    assert job.env_file.read_text().count("CONFIG_ID=") == 1
    config_id = [line for line in job.env_file.read_text().splitlines() if line.startswith("CONFIG_ID=")][0]
    assert config_id == f"CONFIG_ID={synth['config_digest']}"

    # (9) exact image load with store-independent identity confirmation
    result = job.run(step_script(wf, WRITER_JOB, "Load the exact tested image and confirm its identity"), inputs)
    assert result.ok, result.proc.stderr
    loaded_ref = [line for line in job.env_file.read_text().splitlines() if line.startswith("LOADED_REF=")]
    assert loaded_ref, "load step must record the confirmed image reference"
    loaded_ref = loaded_ref[0].split("=", 1)[1]
    assert loaded_ref.startswith("local-home-devices-mcp:")

    # (10) disposable registry login (writer authority)
    result = job.run(step_script(wf, WRITER_JOB, "Log in to the quarantine registry"), inputs)
    assert result.ok, result.proc.stderr

    # (11) conflict classification: reference confirmed absent
    result = job.run(step_script(wf, WRITER_JOB, "Classify the quarantine reference before any mutation"), inputs, step_id="conflict")
    assert result.ok, result.proc.stderr
    assert result.outputs.get("skip_push") == "false"

    # (12-14) tag + push + post-mutation readback (manifest AND config)
    result = job.run(step_script(wf, WRITER_JOB, "Tag and push the exact image into the quarantine package"), inputs, step_id="push")
    assert result.ok, result.proc.stderr
    registry_digest = result.outputs.get("registry_digest", "")
    assert registry_digest.startswith("sha256:") and len(registry_digest) == 71
    result = job.run(step_script(wf, WRITER_JOB, "Confirm the registry identity after the mutation"), inputs)
    assert result.ok, result.proc.stderr
    docker_logout(quarantine_registry["registry"])

    # (15) transfer receipt on correctly materialized artifacts
    result = job.run(step_script(wf, WRITER_JOB, "Write the transfer receipt"),
                     {**inputs, "REGISTRY_DIGEST": registry_digest,
                      "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
                      "WRITER_WORKFLOW_REVISION": WRITER_PIN,
                      "WRITER_RUN_ID": "999001",
                      "WRITER_RUN_ATTEMPT": "1"})
    assert result.ok, result.proc.stderr
    receipt_path = writer_workdir / "runner-temp" / "quarantine-write-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["quarantine_registry_digest"] == registry_digest
    assert receipt["image_config_digest"] == synth["config_digest"]

    # (16-18) orchestrate: dispatch, watch, download, verify receipt, outputs
    publish = publish_workflow()
    # orchestrate scripts are self-contained: they run in the job workspace,
    # not in a source checkout (production parity).
    orch = JobRunner(writer_workdir / "orchestrate", path_prepend=[provider_dir],
                     cwd=writer_workdir / "orchestrate")
    (writer_workdir / "orchestrate" / "runner-temp").mkdir(parents=True, exist_ok=True)
    write_provider(
        provider_dir,
        artifact_digest=synth["zip_digest"],
        dispatch_response="",
        writer_run_id="999001",
        writer_run_attempt=1,
    )
    orch_env = {
        "GH_TOKEN": "rehearsal",
        "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
        "MOCK_GH_LOG": str(provider_dir / "mock-gh.log"),
        "MOCK_RECEIPT_SOURCE": str(receipt_path),
        "WRITER_REPOSITORY": "paulomac1000/local-home-devices-mcp-writer",
        "WRITER_REVISION": WRITER_PIN,
        "WRITER_REF": WRITER_REF,
        "WRITER_WORKFLOW": "quarantine-writer.yml",
        # mock-only value; real registries come from the session fixtures
        "WRITER_REGISTRY": "127.0.0.1:15999",
        "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        "REVISION": REVISION,
        "RUN_ID": REAL_RUN_ID,
        "ARTIFACT_ID": REAL_ARTIFACT_ID,
        "CONTENT_DIGEST": synth["content_digest"],
    }
    result = orch.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"), orch_env)
    assert result.ok, result.proc.stderr
    writer_run_id = result.outputs.get("writer_run_id", "")
    assert writer_run_id == "999001", f"dispatch must record the run id: outputs={result.outputs}"
    result = orch.run(step_script(publish, "orchestrate", "Wait for the writer and verify its transfer receipt"),
                      {**orch_env, "WRITER_RUN_ID": writer_run_id})
    assert result.ok, result.proc.stderr
    quarantine_digest = result.outputs.get("registry_digest", "")
    assert quarantine_digest == registry_digest

    # (19-20) read-only verification of the quarantined identity + acceptance
    docker_login(quarantine_registry["registry"], quarantine_registry["username"],
                 quarantine_registry["password"])
    vq_env = {
        "QUARANTINE_REF": f"{quarantine_registry['registry']}/{QUARANTINE_REPOSITORY}:sha-{REVISION}",
        "QUARANTINE_DIGEST": quarantine_digest,
    }
    result = run_step(step_script(publish, "verify-quarantine",
                                  "Smoke-test the exact quarantined image (read-only authority)"),
                      vq_env, workdir=writer_workdir / "verify-quarantine")
    assert result.ok, result.proc.stderr
    docker_logout(quarantine_registry["registry"])

    # (21-22) registry-to-registry promotion and final digest readback
    pub = JobRunner(writer_workdir / "publish", path_prepend=[provider_dir],
                    cwd=writer_workdir / "publish")
    pub_env = {
        "QUARANTINE_REGISTRY": quarantine_registry["registry"],
        "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        "QUARANTINE_READ_USERNAME": quarantine_registry["username"],
        "QUARANTINE_READ_TOKEN": quarantine_registry["password"],
        "RELEASE_REGISTRY": promotion_registry["registry"],
        "PRODUCTION_ACTOR": "rehearsal-actor",
        "PRODUCTION_TOKEN": "rehearsal-production-dummy",
        "GITHUB_REPOSITORY": "synthetic-local-home-devices-mcp",
        "EXPECTED_DIGEST": quarantine_digest,
        "REVISION": REVISION,
        "VERSION": "2.1.0",
        "RELEASE_TAG": "v2.1.0",
        "GH_TOKEN": "rehearsal",
        "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
        "MOCK_GH_LOG": str(provider_dir / "mock-gh.log"),
        "MOCK_RELEASE_TAG": "v2.1.0",
        "MOCK_RELEASE_BODY": f"**Released source revision:** `{REVISION}`\n\n**Container image:** "
                             f"`synthetic-local-home-devices-mcp@{quarantine_digest}`",
        "NOTES_SHA256": "0" * 64,
        "EXPECTED_NOTES_SHA256": "0" * 64,
    }
    result = pub.run(step_script(publish, "publish", "Prepare credential-isolated promotion tooling"),
                     {**pub_env, "RUNNER_TEMP": str(pub.workdir / "runner-temp")})
    assert result.ok, result.proc.stderr
    result = pub.run(step_script(publish, "publish",
                                 "Assert the exact quarantine digest via isolated credentials"),
                     {**pub_env, "QUARANTINE_AUTHFILE": pub.env.get("QUARANTINE_AUTHFILE", "")})
    assert result.ok, result.proc.stderr
    result = pub.run(step_script(publish, "publish",
                                 "Prepare isolated production authfile for promotion"),
                     {**pub_env, "RUNNER_TEMP": str(pub.workdir / "runner-temp")})
    assert result.ok, result.proc.stderr
    result = pub.run(step_script(publish, "publish",
                                 "Promote exact tested digest without checkout, load, build, or execution"),
                     {**pub_env, "QUARANTINE_AUTHFILE": pub.env.get("QUARANTINE_AUTHFILE", ""),
                      "PRODUCTION_AUTHFILE": pub.env.get("PRODUCTION_AUTHFILE", "")})
    assert result.ok, result.proc.stderr
    assert result.outputs.get("digest") == quarantine_digest
    final = registry_catalog_digest(promotion_registry["registry"], "synthetic-local-home-devices-mcp",
                                    f"sha-{REVISION}")
    assert final == quarantine_digest

    # (23) credential and resource cleanup is exercised by the session fixtures
    # (registry containers) and docker_logout calls above.


# ---------------------------------------------------------------------------
# negative paths: forged or unobservable provenance is refused
# ---------------------------------------------------------------------------

def _refuse_run(provider_dir: Path, workdir: Path, **store_kwargs) -> "object":
    write_provider(provider_dir, **store_kwargs)
    wf = writer_workflow()
    return JobRunner(workdir, path_prepend=[provider_dir], cwd=REPO_ROOT).run(
        step_script(wf, WRITER_JOB, "Verify run and artifact provenance against the provider"),
        {**base_inputs("sha256:" + "0" * 64), "GH_TOKEN": "x",
         "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
         "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")},
    )


def test_wrong_revision_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, head_sha="a" * 40)
    assert not result.ok and "does not match revision" in result.proc.stderr


def test_wrong_workflow_identity_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, workflow_path=".github/workflows/other.yml")
    assert not result.ok


def test_failed_run_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, conclusion="failure")
    assert not result.ok and "not success" in result.proc.stderr


def test_wrong_artifact_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, artifact_id="12345")
    assert not result.ok and "does not belong to run" in result.proc.stderr


def test_expired_artifact_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, artifact_expired=True)
    assert not result.ok and "expired" in result.proc.stderr


def test_truncated_provider_digest_refused(provider_dir: Path, tmp_path: Path) -> None:
    result = _refuse_run(provider_dir, tmp_path, artifact_digest="sha256:abc123")
    assert not result.ok


def test_wrong_content_digest_refused(provider_dir: Path, tmp_path: Path, synth: dict, candidate_zip: Path) -> None:
    write_provider(provider_dir)
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    seed_placed_from_zip(tmp_path, synth["zip_path"])
    bad = "sha256:" + "e" * 64
    result = job.run(step_script(wf, WRITER_JOB, "Verify placed content digest and source revision"),
                     base_inputs(bad))
    assert not result.ok and "does not match the expected" in result.proc.stderr


def test_stale_extraction_refused(provider_dir: Path, tmp_path: Path, synth: dict) -> None:
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    placed = placed_dir(tmp_path)
    placed.mkdir(parents=True)
    (placed / "image.tar.gz").write_bytes(synth["zip_path"].read_bytes()[:100])
    result = job.run(step_script(wf, WRITER_JOB, "Verify placed content digest and source revision"),
                     base_inputs(synth["content_digest"]))
    assert not result.ok


def test_missing_archive_refused(provider_dir: Path, tmp_path: Path, synth: dict) -> None:
    """A missing local image must fail the load step, never the push step."""
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    result = job.run(step_script(wf, WRITER_JOB, "Load the exact tested image and confirm its identity"),
                     base_inputs(synth["content_digest"]))
    assert not result.ok
    steps = wf["jobs"][WRITER_JOB]["steps"]
    push = [s for s in steps if s.get("name", "").startswith("Tag and push")][0]
    assert "docker load" not in push["run"], "push must not resurrect a missing image"


def test_wrong_registry_target_refused(provider_dir: Path, tmp_path: Path, synth: dict) -> None:
    """The writer must refuse a quarantine target that violates the isolation contract."""
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    bad = base_inputs(synth["content_digest"])
    bad["QUARANTINE_REPOSITORY"] = PRODUCTION_REPOSITORY  # production namespace
    result = job.run(step_script(wf, WRITER_JOB, "Validate dispatch input formats"), bad)
    assert not result.ok


def test_authorization_failure_is_unobservable(
    provider_dir: Path, tmp_path: Path, synth: dict, quarantine_registry: dict,
) -> None:
    """An unauthenticated probe must fail closed, not classify the ref as absent."""
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    seed_placed_from_zip(tmp_path, synth["zip_path"])
    write_provider(provider_dir, artifact_digest=synth["zip_digest"])
    env = {**base_inputs(synth["content_digest"]),
           "WRITER_REGISTRY": quarantine_registry["registry"],
           # no QUARANTINE_ACTOR/PASSWORD: a genuinely unauthenticated probe
           "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
           "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")}
    for name in ("Verify placed content digest and source revision",
                 "Read the image config identity from the archive"):
        result = job.run(step_script(wf, WRITER_JOB, name), env)
        assert result.ok, result.proc.stderr
    result = job.run(step_script(wf, WRITER_JOB, "Classify the quarantine reference before any mutation"), env)
    assert not result.ok
    assert "REF_UNOBSERVABLE" in result.proc.stderr
    assert "skip_push=true" not in result.outputs


def test_registry_conflict_refused_before_mutation(
    provider_dir: Path, tmp_path: Path, synth: dict, quarantine_registry: dict,
    promotion_registry: dict, foreign_image: str,
) -> None:
    wf = writer_workflow()
    rev = "b" * 40
    workdir = tmp_path / "conflict"
    job = JobRunner(workdir, cwd=REPO_ROOT)
    seed_placed_from_zip(workdir, synth["zip_path"])
    (placed_dir(workdir) / "image-metadata.txt").write_text(f"revision={rev}\n", encoding="utf-8")
    write_provider(provider_dir, artifact_digest=synth["zip_digest"])
    env = {**base_inputs(synth["content_digest"]), "REVISION": rev, "GH_TOKEN": "x",
           "WRITER_REHEARSAL_TARGET": "1",
           "WRITER_REGISTRY": quarantine_registry["registry"],
           "QUARANTINE_ACTOR": quarantine_registry["username"],
           "QUARANTINE_PASSWORD": quarantine_registry["password"],
           "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
           "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")}
    for name in ("Validate dispatch input formats",
                 "Verify placed content digest and source revision",
                 "Read the image config identity from the archive"):
        result = job.run(step_script(wf, WRITER_JOB, name), env)
        assert result.ok, result.proc.stderr
    docker_login(quarantine_registry["registry"], quarantine_registry["username"],
                 quarantine_registry["password"])
    foreign = "sha256:" + "d" * 64
    foreign_tag = f"{quarantine_registry['registry']}/{QUARANTINE_REPOSITORY}:sha-{rev}@{foreign}"
    # place a foreign identity under the claimed ref
    import gzip
    import tarfile
    import io

    assert docker("tag", foreign_image,
                  f"{quarantine_registry['registry']}/{QUARANTINE_REPOSITORY}:sha-{rev}",
                  check=False).returncode == 0, "controlled foreign image must tag cleanly"
    docker("push", f"{quarantine_registry['registry']}/{QUARANTINE_REPOSITORY}:sha-{rev}")
    before = registry_catalog_digest(quarantine_registry["registry"], QUARANTINE_REPOSITORY, f"sha-{rev}")
    result = job.run(step_script(wf, WRITER_JOB, "Classify the quarantine reference before any mutation"), env)
    assert not result.ok and "REF_CONFLICT" in result.proc.stderr
    after = registry_catalog_digest(quarantine_registry["registry"], QUARANTINE_REPOSITORY, f"sha-{rev}")
    assert before == after, "a refused writer must not mutate the reference"
    docker_logout(quarantine_registry["registry"])


# ---------------------------------------------------------------------------
# orchestrate dispatch and receipt verification regressions
# ---------------------------------------------------------------------------

ORCH_BASE = {
    "GH_TOKEN": "rehearsal",
    "WRITER_REPOSITORY": "paulomac1000/local-home-devices-mcp-writer",
    "WRITER_REVISION": WRITER_PIN,
    "WRITER_REF": WRITER_REF,
    "WRITER_REGISTRY": "127.0.0.1:15999",  # mock-only value
    "WRITER_WORKFLOW": "quarantine-writer.yml",
    "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
    "REVISION": REVISION,
    "RUN_ID": REAL_RUN_ID,
    "ARTIFACT_ID": REAL_ARTIFACT_ID,
    "CONTENT_DIGEST": "sha256:" + "f" * 64,
}


def orch_job(workdir: Path, provider_dir: Path) -> JobRunner:
    return JobRunner(workdir, path_prepend=[provider_dir], cwd=workdir)


def orch_env(provider_dir: Path) -> dict[str, str]:
    return {**ORCH_BASE,
            "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
            "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")}


def test_dispatch_accepted_with_lost_response_reconciles_uniquely(
    provider_dir: Path, tmp_path: Path,
) -> None:
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_response="")
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert result.ok, result.proc.stderr
    assert result.outputs.get("writer_run_id") == "999001"


def test_dispatch_response_with_run_id_writes_output_directly(
    provider_dir: Path, tmp_path: Path,
) -> None:
    """The documented 2026-03-10 response carries workflow_run_id; the parser
    consumes it and never reaches the reconciliation fallback."""
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_response=json.dumps({
        "workflow_run_id": 4242,
        "run_url": "https://api.github.com/repos/paulomac1000/local-home-devices-mcp-writer/actions/runs/4242",
        "html_url": "https://github.com/paulomac1000/local-home-devices-mcp-writer/actions/runs/4242",
    }))
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert result.ok, result.proc.stderr
    assert result.outputs.get("writer_run_id") == "4242"


def test_dispatch_response_without_contract_id_refuses(provider_dir: Path, tmp_path: Path) -> None:
    """A non-empty body lacking workflow_run_id is a contract violation:
    refuse, never mask it through the recovery fallback."""
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_response=json.dumps({"run_id": 4242}))
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert not result.ok and "DISPATCH_RESPONSE_INVALID" in result.proc.stderr
    log_text = (provider_dir / "mock-gh.log").read_text(encoding="utf-8")
    assert "/runs?" not in log_text, "a refused parse must not trigger reconciliation"


def test_dispatch_invalid_json_refused(provider_dir: Path, tmp_path: Path) -> None:
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_response="<html>gateway</html>")
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert not result.ok


def test_dispatch_ambiguous_runs_refused(provider_dir: Path, tmp_path: Path) -> None:
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_response="", runs_list=[
        {"id": 1, "head_sha": WRITER_PIN, "event": "workflow_dispatch"},
        {"id": 2, "head_sha": WRITER_PIN, "event": "workflow_dispatch"},
    ])
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert not result.ok and "AMBIGUOUS" in result.proc.stderr


def test_dispatch_http_failure_no_retry(provider_dir: Path, tmp_path: Path) -> None:
    publish = publish_workflow()
    write_provider(provider_dir, dispatch_http_error=True)
    job = orch_job(tmp_path, provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert not result.ok
    # Count every real dispatch ATTEMPT in the provider invocation log: the
    # HTTP failure path exits before dispatch-log.jsonl is written, so that
    # file cannot detect a retry loop.
    mock_log = provider_dir / "mock-gh.log"
    attempts = sum(
        1 for line in mock_log.read_text().splitlines()
        if "dispatches" in line and "POST" in line.upper()
    )
    assert attempts == 1, (
        f"exactly one dispatch attempt is allowed, found {attempts}; "
        "a refused dispatch must never be retried"
    )
    dispatch_log = provider_dir / "dispatch-log.jsonl"
    assert not dispatch_log.exists() or not dispatch_log.read_text().strip(), (
        "a refused dispatch must never be recorded as accepted"
    )


def test_orchestrate_receipt_binding_rejects_wrong_attempt(
    provider_dir: Path, tmp_path: Path,
) -> None:
    publish = publish_workflow()
    receipt = {
        "source_revision": REVISION,
        "candidate_run_id": REAL_RUN_ID,
        "candidate_artifact_id": REAL_ARTIFACT_ID,
        "image_content_digest": ORCH_BASE["CONTENT_DIGEST"],
        "image_config_digest": "sha256:" + "c" * 64,
        "quarantine_registry_digest": "sha256:" + "a" * 64,
        "quarantine_repository": QUARANTINE_REPOSITORY,
        "writer_repository": "paulomac1000/local-home-devices-mcp-writer",
        "writer_workflow_revision": WRITER_PIN,
        "writer_run_id": "999001",
        "writer_run_attempt": "3",
    }
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    write_provider(provider_dir, dispatch_response="", writer_run_id="999001",
                   writer_run_attempt=1)
    job = orch_job(tmp_path, provider_dir)
    env = {**orch_env(provider_dir), "WRITER_RUN_ID": "999001",
           "MOCK_RECEIPT_SOURCE": str(receipt_path)}
    result = job.run(step_script(publish, "orchestrate",
                                 "Wait for the writer and verify its transfer receipt"), env)
    assert not result.ok


def test_orchestrate_rejects_missing_and_corrupt_receipt(
    provider_dir: Path, tmp_path: Path,
) -> None:
    publish = publish_workflow()
    write_provider(provider_dir, download_failure=True)
    job = orch_job(tmp_path / "missing", provider_dir)
    env = {**orch_env(provider_dir), "WRITER_RUN_ID": "999001"}
    result = job.run(step_script(publish, "orchestrate",
                                 "Wait for the writer and verify its transfer receipt"), env)
    assert not result.ok

    corrupt = tmp_path / "corrupt-receipt.json"
    corrupt.write_text("{ not json", encoding="utf-8")
    write_provider(provider_dir)
    job = orch_job(tmp_path / "corrupt", provider_dir)
    env = {**orch_env(provider_dir), "WRITER_RUN_ID": "999001",
           "MOCK_RECEIPT_SOURCE": str(corrupt)}
    result = job.run(step_script(publish, "orchestrate",
                                 "Wait for the writer and verify its transfer receipt"), env)
    assert not result.ok


def test_missing_provider_output_refuses_publisher(provider_dir: Path, tmp_path: Path) -> None:
    """An empty orchestrate digest must refuse promotion, not continue silently."""
    publish = publish_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    env = {
        "QUARANTINE_REGISTRY": "127.0.0.1:15999",  # mock-only value
        "QUARANTINE_REPOSITORY": QUARANTINE_REPOSITORY,
        "EXPECTED_DIGEST": "",
        "REVISION": REVISION,
        "GH_TOKEN": "x",
        "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
        "MOCK_GH_LOG": str(provider_dir / "mock-gh.log"),
    }
    result = job.run(step_script(publish, "publish",
                                 "Assert the exact quarantine digest via isolated credentials"), env)
    assert not result.ok


# ---------------------------------------------------------------------------
# idempotent retry
# ---------------------------------------------------------------------------

def test_idempotent_retry_skips_second_push(
    provider_dir: Path, tmp_path: Path, synth: dict, quarantine_registry: dict,
) -> None:
    wf = writer_workflow()
    rev = "c" * 40  # fresh identity: earlier tests may have pushed sha-REVISION
    workdir = tmp_path / "idempotent"
    job = JobRunner(workdir, cwd=REPO_ROOT)
    write_provider(provider_dir, artifact_digest=synth["zip_digest"])
    env = {**base_inputs(synth["content_digest"]), "REVISION": rev, "GH_TOKEN": "x",
           "WRITER_REHEARSAL_TARGET": "1",
           "WRITER_REGISTRY": quarantine_registry["registry"],
           "QUARANTINE_ACTOR": quarantine_registry["username"],
           "QUARANTINE_PASSWORD": quarantine_registry["password"],
           "MOCK_PROVIDER_STORE": str(provider_store_path(provider_dir)),
           "MOCK_GH_LOG": str(provider_dir / "mock-gh.log")}
    seed_placed_from_zip(workdir, synth["zip_path"])
    (placed_dir(workdir) / "image-metadata.txt").write_text(f"revision={rev}\n", encoding="utf-8")
    steps = ["Validate dispatch input formats",
             "Verify placed content digest and source revision",
             "Read the image config identity from the archive",
             "Load the exact tested image and confirm its identity"]
    for name in steps:
        result = job.run(step_script(wf, WRITER_JOB, name), env)
        assert result.ok, (name, result.proc.stderr)
    docker_login(quarantine_registry["registry"], quarantine_registry["username"],
                 quarantine_registry["password"])
    result = job.run(step_script(wf, WRITER_JOB, "Classify the quarantine reference before any mutation"), env)
    assert result.ok and result.outputs.get("skip_push") == "false"
    result = job.run(step_script(wf, WRITER_JOB, "Tag and push the exact image into the quarantine package"), env)
    assert result.ok, result.proc.stderr
    first_digest = result.outputs["registry_digest"]
    before = registry_catalog_digest(quarantine_registry["registry"], QUARANTINE_REPOSITORY, f"sha-{rev}")

    # retry with the same identity: conflict classification must skip the push
    retry = JobRunner(tmp_path / "retry", cwd=REPO_ROOT)
    seed_placed_from_zip(retry.workdir, synth["zip_path"])
    for name in ["Read the image config identity from the archive"]:
        result = retry.run(step_script(wf, WRITER_JOB, name), env)
        assert result.ok, result.proc.stderr
    result = retry.run(step_script(wf, WRITER_JOB, "Classify the quarantine reference before any mutation"), env)
    assert result.ok, result.proc.stderr
    assert result.outputs.get("skip_push") == "true"
    assert result.outputs.get("registry_digest") == first_digest
    after = registry_catalog_digest(quarantine_registry["registry"], QUARANTINE_REPOSITORY, f"sha-{rev}")
    assert before == after, "an idempotent retry must not create a second push"
    docker_logout(quarantine_registry["registry"])


# ---------------------------------------------------------------------------
# qualified dispatch ref (SHA refs are rejected by the dispatch API)
# ---------------------------------------------------------------------------

def test_qualified_tag_dispatch_binds_executed_revision(
    provider_dir: Path, tmp_path: Path,
) -> None:
    """The preflight peels the annotated tag to the pinned commit; a moved tag
    refuses before any dispatch."""
    publish = publish_workflow()
    job = orch_job(tmp_path, provider_dir)
    write_provider(provider_dir)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert result.ok, result.proc.stderr
    dispatch_log = (provider_dir / "dispatch-log.jsonl")
    assert dispatch_log.exists()
    payload = json.loads(dispatch_log.read_text().splitlines()[-1])
    assert payload["ref"] == "writer-v1"

    moved = orch_job(tmp_path / "moved", provider_dir)
    write_provider(provider_dir, tag_commit="e" * 40)  # qualified tag moved away
    result = moved.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                       orch_env(provider_dir))
    assert not result.ok
    assert not (provider_dir / "dispatch-log.jsonl").exists() or len(
        (provider_dir / "dispatch-log.jsonl").read_text().splitlines()) == 0 or \
        json.loads((provider_dir / "dispatch-log.jsonl").read_text().splitlines()[-1])["ref"] != "writer-v1" or \
        len((provider_dir / "dispatch-log.jsonl").read_text().splitlines()) == 0


def test_deep_tag_chain_preflight_refuses(provider_dir: Path, tmp_path: Path) -> None:
    publish = publish_workflow()
    job = orch_job(tmp_path / "deep", provider_dir)
    write_provider(provider_dir, tag_peel_to_tag=True)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert not result.ok and "TOO_DEEP" in result.proc.stderr


def test_lightweight_tag_preflight_resolves_directly(provider_dir: Path, tmp_path: Path) -> None:
    publish = publish_workflow()
    job = orch_job(tmp_path / "light", provider_dir)
    write_provider(provider_dir, tag_is_annotated=False)
    result = job.run(step_script(publish, "orchestrate", "Dispatch the pinned quarantine writer"),
                     orch_env(provider_dir))
    assert result.ok, result.proc.stderr


# ---------------------------------------------------------------------------
# trusted registry destination (3.1): dispatch inputs cannot extend authority
# ---------------------------------------------------------------------------

def test_unauthorized_registry_target_refused(provider_dir: Path, tmp_path: Path) -> None:
    """A dispatch input naming any non-authorized registry/package is refused
    before the login step ever runs, so GITHUB_TOKEN never reaches it."""
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    bad = base_inputs("sha256:" + "0" * 64)
    bad["WRITER_REGISTRY"] = "evil.example.com"
    bad["QUARANTINE_REPOSITORY"] = "attacker/quarantine"
    result = job.run(step_script(wf, WRITER_JOB, "Validate dispatch input formats"), bad)
    assert not result.ok
    assert "QUARANTINE_TARGET_UNAUTHORIZED" in result.proc.stderr
    steps = wf["jobs"][WRITER_JOB]["steps"]
    names = [s.get("name") for s in steps]
    assert names.index("Log in to the quarantine registry") > names.index(
        "Validate dispatch input formats"
    ), "login must never precede target validation"
    login = [s for s in steps if s.get("name") == "Log in to the quarantine registry"][0]
    assert login["env"]["QUARANTINE_PASSWORD"] == "${{ secrets.GITHUB_TOKEN }}"


def test_authorized_production_target_accepted(provider_dir: Path, tmp_path: Path) -> None:
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    prod = base_inputs("sha256:" + "0" * 64)
    prod["WRITER_REGISTRY"] = "ghcr.io"
    prod["QUARANTINE_REPOSITORY"] = "paulomac1000/local-home-devices-mcp-quarantine"
    result = job.run(step_script(wf, WRITER_JOB, "Validate dispatch input formats"), prod)
    assert result.ok, result.proc.stderr


def test_rehearsal_target_requires_the_rehearsal_flag(provider_dir: Path, tmp_path: Path) -> None:
    """The disposable localhost target is accepted only when the job
    environment carries the rehearsal flag — a dispatch input can never set
    it, so production runs cannot redirect the writer."""
    wf = writer_workflow()
    job = JobRunner(tmp_path, cwd=REPO_ROOT)
    base = base_inputs("sha256:" + "0" * 64)
    result = job.run(step_script(wf, WRITER_JOB, "Validate dispatch input formats"), base)
    assert not result.ok, "localhost target must refuse without the rehearsal flag"
