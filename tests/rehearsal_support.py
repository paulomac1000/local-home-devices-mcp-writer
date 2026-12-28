"""Behavioral rehearsal support for the quarantine writer and publisher chain.

The harness executes the production scripts that the workflows run — extracted
verbatim from the workflow YAML (parameterized only by environment so a
disposable registry can replace ghcr.io) — against a controlled provider and
disposable registries. Nothing here is a parallel implementation:

- ``run_step`` pulls a step's ``run:`` script out of the real workflow YAML and
  executes it under ``bash`` with a simulated ``GITHUB_ENV``/``GITHUB_OUTPUT``.
- the provider is controlled through a mock ``gh`` shim on ``PATH``; the mock
  serves metadata consistent with the real candidate artifact digests, so the
  writer's verification logic is exercised against plausible provider answers.
- the candidate image bytes are the real artifact bytes downloaded once from
  the provider with the GitHub client (cached), so docker load, the registry
  push, the skopeo promotion and the mock runtime acceptance run on the exact
  candidate image, not on a stand-in.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
import zipfile
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WRITER_WORKFLOW = REPO_ROOT / ".github/workflows/quarantine-writer.yml"

# The qualified candidate revision and its real provider artifacts. The mock
# provider metadata reuses the real provider archive digest so the rehearsal
# binds the same bytes the production chain would transfer.
REVISION = "70c1f4dc018491aca4f4b776058c83b6f836c177"
CANDIDATE_REPOSITORY = "paulomac1000/local-home-devices-mcp"
REAL_RUN_ID = "50856910245"
REAL_ARTIFACT_ID = "17461609829"
REAL_ARTIFACT_NAME = "image-eccdd03352af78cadd1d7d9a8e49848e51caf79f"
REAL_PROVIDER_ARCHIVE_DIGEST = (
    "sha256:5a981a1900815e16a709ec69aea896cad1cac287c8b2be524bba06e199bd98d1"
)
# Content digest of the image.tar.gz bytes inside historical artifact
# 17461609829 (run 50856910245, artifact name image-eccdd033..., provider head
# 70c1f4dc). The cached/downloaded bytes are verified against this digest
# before ANY use; a mismatch fails the rehearsal instead of silently
# qualifying a different payload.
EXPECTED_HISTORICAL_IMAGE_SHA256 = (
    "fcf405d53043c3a374b05c57c7ae9d1d8955710c06e2221d09ef48565403c7c9"
)
PRODUCTION_REPOSITORY = "paulomac1000/local-home-devices-mcp"
# Provisioned external sources (reproducibility contract): the rehearsal
# qualifies the REAL publisher and the REAL canonical materializer, so both
# must be provisioned explicitly. See tests/REHEARSAL_SETUP.md.
MATERIALIZER_AUTHORITY = os.environ.get(
    "REHEARSAL_MATERIALIZER_AUTHORITY",
    "a94d46f13f5ce4b91c1ec43d61211f0045073a70",
)


def provisioned_publisher() -> Path:
    """Resolve and fully qualify the candidate publisher source.

    The caller provisions BOTH the checkout path (LHD_PUBLISH_YML) and the
    exact expected revision (REHEARSAL_PUBLISHER_REVISION). The checkout must
    be at that revision with a pristine tree, and the publisher file bytes
    must be identical to that revision's committed bytes — a file on disk
    alone proves nothing about source identity.
    """
    value = os.environ.get("LHD_PUBLISH_YML", "").strip()
    if not value:
        raise RuntimeError(
            "LHD_PUBLISH_YML is not set: point it at the candidate "
            "repository's .github/workflows/publish.yml (tests/REHEARSAL_SETUP.md)"
        )
    path = Path(value)
    if not path.is_file():
        raise RuntimeError(f"LHD_PUBLISH_YML does not exist: {path}")
    expected_revision = os.environ.get("REHEARSAL_PUBLISHER_REVISION", "").strip()
    if len(expected_revision) != 40 or any(
        c not in "0123456789abcdef" for c in expected_revision
    ):
        raise AssertionError(
            "REHEARSAL_PUBLISHER_REVISION must be provisioned as the exact "
            "40-hex candidate revision the publisher is qualified against "
            "(tests/REHEARSAL_SETUP.md)"
        )
    repo = path.resolve().parents[2]
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0:
        raise RuntimeError(f"LHD_PUBLISH_YML is not inside a git checkout: {repo}")
    if head.stdout.strip() != expected_revision:
        raise RuntimeError(
            f"publisher checkout HEAD {head.stdout.strip()[:12]} != the "
            f"provisioned revision {expected_revision[:12]}"
        )
    pristine = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                              capture_output=True, text=True)
    if pristine.returncode != 0:
        raise RuntimeError(
            "git status failed in the publisher checkout; a non-zero "
            "returncode with empty stdout is NOT proof of a pristine tree: "
            f"{pristine.stderr.strip()[:200]}"
        )
    if pristine.stdout.strip():
        raise RuntimeError(
            "publisher checkout is dirty; source qualification requires a "
            f"pristine tree: {pristine.stdout[:200]}"
        )
    committed = subprocess.run(
        ["git", "-C", str(repo), "show",
         f"{expected_revision}:.github/workflows/publish.yml"],
        capture_output=True, text=True,
    )
    if committed.returncode != 0:
        raise RuntimeError(
            f"the provisioned revision does not contain publish.yml: "
            f"{committed.stderr.strip()[:120]}"
        )
    if committed.stdout != path.read_text(encoding="utf-8"):
        raise RuntimeError(
            "publish.yml on disk differs from the provisioned revision's "
            "committed bytes; the rehearsal would qualify different source "
            "than it verifies"
        )
    return path


def provisioned_standards_src() -> Path:
    """Resolve and verify the pinned materializer checkout on demand."""
    value = os.environ.get("REHEARSAL_STANDARDS_SRC", "").strip()
    if not value:
        raise RuntimeError(
            "REHEARSAL_STANDARDS_SRC is not set: point it at the pinned "
            f"ai-skills checkout's scripts directory (revision "
            f"{MATERIALIZER_AUTHORITY[:12]}; tests/REHEARSAL_SETUP.md)"
        )
    src = Path(value)
    if not src.is_dir():
        raise RuntimeError(f"REHEARSAL_STANDARDS_SRC does not exist: {src}")
    head = subprocess.run(["git", "-C", str(src.parent), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0:
        raise RuntimeError(f"REHEARSAL_STANDARDS_SRC is not a git checkout: {src}")
    if head.stdout.strip() != MATERIALIZER_AUTHORITY:
        raise RuntimeError(
            f"materializer checkout at {head.stdout.strip()[:12]} "
            f"!= pinned authority {MATERIALIZER_AUTHORITY[:12]} ({src.parent})"
        )
    pristine = subprocess.run(["git", "-C", str(src.parent), "status", "--porcelain"],
                              capture_output=True, text=True)
    if pristine.returncode != 0:
        raise RuntimeError(
            f"git status failed in the materializer checkout: "
            f"{pristine.stderr.strip()[:120]}"
        )
    if pristine.stdout.strip():
        raise RuntimeError(
            "materializer checkout is dirty; the pinned authority must be "
            f"pristine: {pristine.stdout[:200]}"
        )
    return src

REGISTRY_A_PORT = int(os.environ.get("REHEARSAL_REGISTRY_A_PORT", "15055"))
REGISTRY_B_PORT = int(os.environ.get("REHEARSAL_REGISTRY_B_PORT", "15056"))
REGISTRY_A = f"127.0.0.1:{REGISTRY_A_PORT}"
REGISTRY_B = f"127.0.0.1:{REGISTRY_B_PORT}"
QUARANTINE_REPOSITORY = "synthetic-local-home-devices-mcp-quarantine"
REGISTRY_USER = "rehearsal-writer"
REGISTRY_PASSWORD = "rehearsal-password"

requires_docker = pytest.mark.skipif(
    shutil.which("docker") is None or shutil.which("skopeo") is None,
    reason="docker and skopeo are required for the behavioral rehearsal",
)


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check,
        timeout=600, stdin=subprocess.DEVNULL,
    )


def sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------
# workflow script extraction
# --------------------------------------------------------------------------

def load_workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def step_script(workflow: dict, job: str, step_name: str) -> str:
    for step in workflow["jobs"][job]["steps"]:
        if step.get("name") == step_name:
            script = step.get("run")
            if script is None:
                raise AssertionError(f"step {step_name!r} in {job} has no run script")
            return script
    raise AssertionError(f"step {step_name!r} not found in job {job}")


def step_ids(workflow: dict, job: str) -> dict[str, str]:
    """Map step name -> step id so harness can consume `steps.*.outputs`."""
    ids: dict[str, str] = {}
    for step in workflow["jobs"][job]["steps"]:
        name = step.get("name")
        if name and step.get("id"):
            ids[name] = step["id"]
    return ids


class StepResult:
    def __init__(self, proc: subprocess.CompletedProcess[str], env_file: Path, out_file: Path):
        self.proc = proc
        self.env = _read_kv(env_file)
        self.outputs = _read_kv(out_file)

    @property
    def ok(self) -> bool:
        return self.proc.returncode == 0


def _read_kv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values.setdefault(key.strip(), value)
    return values


def run_step(
    script: str,
    env: dict[str, str],
    *,
    workdir: Path | None = None,
    cwd: Path | None = None,
    path_prepend: list[Path] | None = None,
    timeout: int = 900,
) -> StepResult:
    """Execute one workflow step script verbatim under bash."""
    workdir = workdir or REPO_ROOT
    workdir.mkdir(parents=True, exist_ok=True)
    cwd = cwd or workdir
    env_file = workdir / ".github_env"
    out_file = workdir / ".github_output"
    env_file.write_text("", encoding="utf-8")
    out_file.write_text("", encoding="utf-8")
    step_env = dict(os.environ)
    step_env.pop("RUNNER_TEMP", None)  # never inherit the parent runner temp
    step_env.update(env)
    step_env["GITHUB_ENV"] = str(env_file)
    step_env["GITHUB_OUTPUT"] = str(out_file)
    step_env.setdefault("RUNNER_TEMP", str(workdir / "runner-temp"))
    Path(step_env["RUNNER_TEMP"]).mkdir(parents=True, exist_ok=True)
    if path_prepend:
        step_env["PATH"] = os.pathsep.join(str(p) for p in path_prepend) + os.pathsep + step_env["PATH"]
    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=cwd,
        env=step_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    result = StepResult(proc, env_file, out_file)
    # GITHUB_ENV values persist for later steps in a real job.
    for key, value in result.env.items():
        os.environ.pop(key, None)
    return result


_EXPR = __import__("re").compile(r"\$\{\{\s*(.*?)\s*\}\}")


def render_expressions(script: str, env: dict[str, str], out_files: dict[str, Path]) -> str:
    """Render the Actions expressions the harness can resolve locally.

    ``steps.<id>.outputs.<key>`` reads the harness-recorded output file;
    ``env.<NAME>`` reads the composed job environment. ``needs``/``vars``/
    ``secrets`` expressions never appear inside ``run:`` scripts in these
    workflows (their values arrive via ``env:`` blocks, which the harness
    supplies directly).
    """
    import re as _re

    def substitute(match: "_re.Match[str]") -> str:
        expression = match.group(1).strip()
        steps_ref = _re.fullmatch(r"steps\.(\w+)\.outputs\.(\w+)", expression)
        if steps_ref:
            source = out_files.get(steps_ref.group(1))
            if source is None:
                return ""
            values = _read_kv(source)
            return values.get(steps_ref.group(2), "")
        env_ref = _re.fullmatch(r"env\.(\w+)", expression)
        if env_ref:
            return env.get(env_ref.group(1), "")
        return match.group(0)

    return _EXPR.sub(substitute, script)


class JobRunner:
    """Runs consecutive steps of one job, persisting GITHUB_ENV like Actions."""

    def __init__(self, workdir: Path, path_prepend: list[Path] | None = None,
                 cwd: Path | None = None):
        self.workdir = workdir
        self.cwd = cwd or REPO_ROOT
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.env_file = workdir / ".github_env"
        self.out_files: dict[str, Path] = {}
        self.path_prepend = path_prepend or []
        self.env: dict[str, str] = {}
        self.env_file.write_text("", encoding="utf-8")

    def run(self, script: str, env: dict[str, str], step_id: str | None = None) -> StepResult:
        job_env = _read_kv(self.env_file)
        job_env.update(env)
        if step_id:
            out_file = self.workdir / f".out_{step_id}"
            out_file.write_text("", encoding="utf-8")
            self.out_files[step_id] = out_file
        else:
            out_file = self.workdir / ".github_output"
            out_file.write_text("", encoding="utf-8")
        script = render_expressions(script, job_env, self.out_files)
        step_env = dict(os.environ)
        step_env.pop("RUNNER_TEMP", None)  # never inherit the parent runner temp
        step_env.update(job_env)
        step_env["GITHUB_ENV"] = str(self.env_file)
        step_env["GITHUB_OUTPUT"] = str(out_file)
        step_env.setdefault("RUNNER_TEMP", str(self.workdir / "runner-temp"))
        Path(step_env["RUNNER_TEMP"]).mkdir(parents=True, exist_ok=True)
        if self.path_prepend:
            step_env["PATH"] = (
                os.pathsep.join(str(p) for p in self.path_prepend)
                + os.pathsep
                + step_env["PATH"]
            )
        proc = subprocess.run(
            ["bash", "-c", script],
            cwd=self.cwd,
            env=step_env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        self.env = _read_kv(self.env_file)
        return StepResult(proc, self.env_file, out_file)


# --------------------------------------------------------------------------
# controlled provider: mock gh shim
# --------------------------------------------------------------------------

MOCK_GH = r'''
#!/usr/bin/env python3
"""Controlled `gh` shim serving recorded provider responses."""
import json, os, sys
from pathlib import Path

STORE = Path(os.environ["MOCK_PROVIDER_STORE"])
store = json.loads(STORE.read_text(encoding="utf-8"))
argv = sys.argv[1:]
log = Path(os.environ["MOCK_GH_LOG"])
with log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\n")

failures = store.get("force_failures", {})

if argv[:2] == ["api"] or (argv[:1] == ["run"] and argv[1:2] == ["watch"]):
    pass

def _jq_group(expression, pattern):
    import re as _re
    match = _re.search(pattern, expression)
    return match.group(1) if match else ""


if argv[0] == "api":
    args = argv[1:]
    path = next((a for a in args if a.startswith("repos/")), "")
    flags = [a for a in args if a != path]
    jq = ""
    if "--jq" in flags:
        jq = args[args.index("--jq") + 1]
    if any("2026-03-10" in a for a in flags):
        pass  # version pin recorded by callers; accepted
    if "-X" in flags and "POST" in flags and path.endswith("/dispatches"):
        if failures.get("dispatch_http_error"):
            print("GH: dispatch refused by provider (simulated)", file=sys.stderr)
            sys.exit(1)
        body = None
        if "--input" in flags:
            body = Path(flags[flags.index("--input") + 1]).read_text(encoding="utf-8")
        (STORE.parent / "dispatch-log.jsonl").open("a", encoding="utf-8").write(body.strip() + "\n")
        response = store.get("dispatch_response", "")
        sys.stdout.write(response)
        sys.exit(0)
    if "/commits/" in path:
        ref = path.rsplit("/", 1)[-1]
        if ref == store.get("pin_sha"):
            if jq == ".sha":
                print(store["pin_sha"])
                sys.exit(0)
            print(json.dumps({"sha": store["pin_sha"], "commit": {"message": "writer pin"}}))
            sys.exit(0)
        print(f"GH: no commit {ref}", file=sys.stderr)
        sys.exit(1)
    if "/contents/" in path:
        print(json.dumps({"sha": "blob0" * 5, "name": "quarantine-writer.yml"}))
        sys.exit(0)
    if "/git/refs/tags/" in path:
        tag = path.rsplit("/", 1)[-1]
        if store.get("tag_absent"):
            print("gh: Could not resolve: " + tag, file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"object": {"type": "commit", "sha": store.get("tag_commit", "")}}))
        sys.exit(0)
    if "/git/ref/tags/" in path:
        if store.get("tag_absent"):
            print("gh: Could not resolve: writer-v1", file=sys.stderr)
            sys.exit(1)
        if store.get("tag_is_annotated", True):
            print(json.dumps({"object": {"type": "tag", "sha": "tag" + "9" * 37}}))
            sys.exit(0)
        print(json.dumps({"object": {"type": "commit", "sha": store.get("tag_commit", store["pin_sha"])}}))
        sys.exit(0)
    if "/git/tags/" in path:
        if store.get("tag_peel_to_tag"):
            print(json.dumps({"object": {"type": "tag", "sha": "tag" + "8" * 37}}))
            sys.exit(0)
        print(json.dumps({"object": {"type": "commit", "sha": store.get("tag_commit", store["pin_sha"])}}))
        sys.exit(0)
    if path.endswith("/jobs") or "/jobs?" in path:
        print(json.dumps(store["jobs_payload"]))
        sys.exit(0)
    if path.endswith("/artifacts") or "/artifacts?" in path:
        payload = store["artifacts_payload"]
        if jq:
            entries = payload.get("artifacts", [])
            wanted = _jq_group(jq, r'select\(\.name == "\\(.*?)"\)')
            matches = [e for e in entries if e.get("name") == wanted]
            print(matches[0]["id"] if matches else "")
            sys.exit(0)
        print(json.dumps(payload))
        sys.exit(0)
    if "/actions/runs/" in path and path.endswith(str(store.get("run_id", ""))):
        print(json.dumps(store["run_payload"]))
        sys.exit(0)
    if "/actions/runs/" in path and path.endswith(str(store.get("writer_run_id", ""))):
        print(json.dumps(store["writer_run_payload"]))
        sys.exit(0)
    if "/commits/" in path:
        pass  # handled below
    if "/workflows/quarantine-writer.yml/runs" in path:
        counter = STORE.parent / "runs-list-calls"
        calls = int(counter.read_text() or "0") if counter.exists() else 0
        counter.write_text(str(calls + 1))
        transition = store.get("runs_list_transition")
        if transition and calls < transition["after"]:
            entries = []
        else:
            entries = store["runs_list_payload"]["workflow_runs"]
        wanted_sha = _jq_group(jq, r'select\(\.head_sha == "\\(.*?)"\)')
        selected = [e for e in entries if e.get("head_sha") == wanted_sha] if wanted_sha else entries
        if jq and "length" in jq:
            print(len(selected))
            sys.exit(0)
        if jq and "][0].id" in jq:
            print(selected[0]["id"] if selected else "")
            sys.exit(0)
        print(json.dumps({"workflow_runs": entries, "total_count": len(entries)}))
        sys.exit(0)
    print(f"GH MOCK: unhandled api path {path}", file=sys.stderr)
    sys.exit(64)

if argv[0] == "release":
    sub = argv[1]
    if sub == "view":
        if store.get("release_absent"):
            print("release not found", file=sys.stderr)
            sys.exit(1)
        body = os.environ.get("MOCK_RELEASE_BODY", "")
        print(json.dumps({"isDraft": False, "isPrerelease": False,
                          "tagName": os.environ.get("MOCK_RELEASE_TAG", ""),
                          "body": body}))
        sys.exit(0)
    if sub == "create":
        (STORE.parent / "release-log.jsonl").open("a", encoding="utf-8").write(
            json.dumps(argv) + "\n")
        sys.exit(0)

if argv[0] == "run":
    sub = argv[1]
    if sub == "watch":
        if failures.get("watch_failure"):
            sys.exit(1)
        sys.exit(0)
    if sub == "download":
        name_idx = argv.index("-n")
        name = argv[name_idx + 1]
        dest_idx = argv.index("-D")
        dest = Path(argv[dest_idx + 1])
        source = os.environ.get("MOCK_RECEIPT_SOURCE", "")
        if not source or not name.startswith("quarantine-write-receipt-"):
            print("GH MOCK: artifact not found", file=sys.stderr)
            sys.exit(1)
        if failures.get("download_failure"):
            print("GH MOCK: download failed", file=sys.stderr)
            sys.exit(1)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "quarantine-write-receipt.json").write_bytes(Path(source).read_bytes())
        sys.exit(0)
    if sub == "list":
        print(json.dumps(store.get("run_list", [])))
        sys.exit(0)

print(f"GH MOCK: unhandled invocation {argv}", file=sys.stderr)
sys.exit(64)
'''


def make_provider_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("provider")
    shim = d / "mock-gh"
    shim.write_text(MOCK_GH.lstrip(), encoding="utf-8")
    shim.chmod(0o755)
    gh = d / "gh"
    gh.write_text(MOCK_GH.lstrip(), encoding="utf-8")
    gh.chmod(0o755)
    return d


def provider_store_path(provider_dir: Path) -> Path:
    return provider_dir / "store.json"


def write_provider(
    provider_dir: Path,
    *,
    run_id: str = REAL_RUN_ID,
    artifact_id: str = REAL_ARTIFACT_ID,
    artifact_name: str | None = None,
    artifact_digest: str = REAL_PROVIDER_ARCHIVE_DIGEST,
    artifact_expired: bool = False,
    head_sha: str = REVISION,
    conclusion: str = "success",
    event: str = "push",
    workflow_path: str = ".github/workflows/ci.yml",
    run_attempt: int = 1,
    repository: str = CANDIDATE_REPOSITORY,
    jobs_ok: bool = True,
    dispatch_response: str = "",
    runs_list: list[dict] | None = None,
    writer_run_id: str = "999001",
    writer_run_attempt: int = 1,
    watch_failure: bool = False,
    dispatch_http_error: bool = False,
    download_failure: bool = False,
    tag_commit: str | None = None,
    tag_is_annotated: bool = True,
    tag_peel_to_tag: bool = False,
) -> dict:
    artifact_name = artifact_name or f"image-{REVISION}"
    jobs_payload = {
        "jobs": [
            {"name": name, "conclusion": "success" if jobs_ok else "failure"}
            for name in ("quality", "test", "exact-wheel", "container", "evidence")
        ],
        "total_count": 5,
    }
    artifacts_payload = {
        "artifacts": [
            {
                "id": int(artifact_id),
                "name": artifact_name,
                "digest": artifact_digest,
                "expired": artifact_expired,
                "size_in_bytes": 1024,
            }
        ],
        "total_count": 1,
    }
    run_payload = {
        "id": int(run_id),
        "head_sha": head_sha,
        "head_branch": "main",
        "event": event,
        "path": workflow_path,
        "run_attempt": run_attempt,
        "conclusion": conclusion,
        "workflow_id": 270090130,
        "repository": {"full_name": repository},
    }
    if runs_list is None:
        runs_list = [
            {
                "id": int(writer_run_id),
                "head_sha": WRITER_PIN,
                "event": "workflow_dispatch",
                "run_attempt": writer_run_attempt,
                "conclusion": "success",
            }
        ]
    runs_list_payload = {"workflow_runs": runs_list, "total_count": len(runs_list)}
    writer_run_payload = {
        "id": int(writer_run_id),
        "head_sha": WRITER_PIN,
        "event": "workflow_dispatch",
        "path": ".github/workflows/quarantine-writer.yml",
        "run_attempt": writer_run_attempt,
        "conclusion": "success",
    }
    store = {
        "writer_run_id": writer_run_id,
        "writer_run_payload": writer_run_payload,
        "run_id": run_id,
        "pin_sha": WRITER_PIN,
        "jobs_payload": jobs_payload,
        "artifacts_payload": artifacts_payload,
        "run_payload": run_payload,
        "runs_list_payload": runs_list_payload,
        "dispatch_response": dispatch_response,
        "tag_commit": tag_commit or WRITER_PIN,
        "tag_is_annotated": tag_is_annotated,
        "tag_peel_to_tag": tag_peel_to_tag,
        "force_failures": {
            "watch_failure": watch_failure,
            "dispatch_http_error": dispatch_http_error,
            "download_failure": download_failure,
        },
    }
    path = provider_store_path(provider_dir)
    path.write_text(json.dumps(store), encoding="utf-8")
    (provider_dir / "mock-gh.log").write_text("", encoding="utf-8")
    dispatch_log = provider_dir / "dispatch-log.jsonl"
    if dispatch_log.exists():
        dispatch_log.write_text("", encoding="utf-8")
    return store


# The qualified writer revision is provisioned per qualification run via
# REHEARSAL_WRITER_REVISION (embedding a future commit SHA inside its own
# source would be self-referential and unverifiable).
WRITER_PIN = os.environ.get("REHEARSAL_WRITER_REVISION", "").strip()
# The DECLARED writer coordinates in the candidate publisher YAML are a
# separate contract point from the synthetic rehearsal override: before the
# writer-v3 integration the publisher must still declare the historical
# qualified writer-v2 pair; after the PR #54 sync it must declare the new
# exact qualified pair. The rehearsal asserts whichever pair is provisioned.
DECLARED_WRITER_REF = os.environ.get("REHEARSAL_DECLARED_WRITER_REF", "writer-v2")
DECLARED_WRITER_REVISION = os.environ.get(
    "REHEARSAL_DECLARED_WRITER_REVISION",
    "081910a6351471eb59b05906738298c22e703e3d",
)


def assert_declared_writer_coordinates(publish: dict) -> None:
    """The QUALIFIED PUBLISHER workflow must declare the expected writer pair
    in the right steps, consistently.

    Contract (dispatch-only publisher):
      * the dispatch step declares WRITER_REPOSITORY, WRITER_WORKFLOW,
        WRITER_REF and WRITER_REVISION with the exact expected values;
      * the receipt-verification step declares WRITER_REPOSITORY,
        WRITER_WORKFLOW and WRITER_REVISION (it does not use WRITER_REF, so
        requiring it there would be a false constraint);
      * missing declarations, a wrong subject, an empty configuration,
        an inconsistent pin or cross-step discrepancies all fail;
      * synthetic rehearsal overrides never substitute this static check.
    """
    expected_repo = os.environ.get(
        "REHEARSAL_DECLARED_WRITER_REPOSITORY",
        "paulomac1000/local-home-devices-mcp-writer",
    )
    # provisioning is read at CALL time: the pre-sync contract declares the
    # historical writer-v2 pair; after the LHD sync the runner provisions the
    # new writer-v3 pair without any code change
    expected_ref = os.environ.get("REHEARSAL_DECLARED_WRITER_REF", DECLARED_WRITER_REF)
    expected_revision = os.environ.get(
        "REHEARSAL_DECLARED_WRITER_REVISION", DECLARED_WRITER_REVISION
    )
    expected_workflow = "quarantine-writer.yml"
    found = []
    for job_name, job in (publish.get("jobs") or {}).items():
        for step in job.get("steps", []):
            env = step.get("env")
            if isinstance(env, dict) and "WRITER_REVISION" in env:
                found.append((job_name, str(step.get("name", "")), env))
    if not found:
        raise AssertionError(
            "the publisher declares no WRITER_REVISION anywhere: the writer "
            "coordinates are unverifiable (a removed declaration must fail)"
        )
    dispatch = [f for f in found if "Dispatch" in f[1]]
    receipt = [f for f in found if "receipt" in f[1].lower() or "Wait for" in f[1]]
    if not dispatch:
        raise AssertionError(
            "no dispatch step declares WRITER_REVISION: found in steps "
            f"{[f[1] for f in found]}"
        )
    if not receipt:
        raise AssertionError(
            "the receipt-verification step does not declare WRITER_REVISION"
        )
    revisions = {env.get("WRITER_REVISION") for _, _, env in found}
    refs = {env.get("WRITER_REF") for _, _, env in found if "WRITER_REF" in env}
    if len(revisions) != 1:
        raise AssertionError(f"cross-step revision discrepancy: {revisions}")
    if len(refs) > 1:
        raise AssertionError(f"cross-step ref discrepancy: {refs}")
    for job_name, step_name, env in found:
        repo = env.get("WRITER_REPOSITORY")
        workflow = env.get("WRITER_WORKFLOW")
        revision = env.get("WRITER_REVISION")
        if repo != expected_repo:
            raise AssertionError(
                f"{step_name}: declared WRITER_REPOSITORY {repo!r} != "
                f"expected {expected_repo!r}"
            )
        if workflow != expected_workflow:
            raise AssertionError(
                f"{step_name}: declared WRITER_WORKFLOW {workflow!r} != "
                f"expected {expected_workflow!r}"
            )
        if revision != expected_revision:
            raise AssertionError(
                f"{step_name}: declared WRITER_REVISION "
                f"{str(revision)[:12]!r} != expected "
                f"{expected_revision[:12]!r}"
            )
    for _, step_name, env in dispatch:
        if env.get("WRITER_REF") != expected_ref:
            raise AssertionError(
                f"{step_name}: declared WRITER_REF "
                f"{env.get('WRITER_REF')!r} != expected "
                f"{expected_ref!r}"
            )


def assert_detached_writer_checkout(repo: Path, revision: str) -> None:
    """Verify the writer checkout is a DETACHED exact revision, pristine.

    git symbolic-ref -q exits 1 when HEAD is detached (the expected outcome)
    and 0 when HEAD is on a branch. Any OTHER exit code is a git execution
    error and must never be accepted as evidence of detachment.
    """
    head = subprocess.run(["git", "rev-parse", "HEAD"],
                          cwd=repo, capture_output=True, text=True)
    if head.returncode != 0:
        raise AssertionError(f"git rev-parse failed: {head.stderr.strip()[:200]}")
    if head.stdout.strip() != revision:
        raise AssertionError(
            f"checkout HEAD {head.stdout.strip()[:12]} != the provisioned "
            f"revision {revision[:12]}; run the rehearsal from an exact "
            "detached checkout of the qualified writer"
        )
    symbolic = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"],
                              cwd=repo, capture_output=True, text=True)
    if symbolic.returncode == 1:
        pass  # expected: HEAD is detached
    elif symbolic.returncode == 0:
        raise AssertionError(
            "the writer checkout must be a DETACHED exact revision, not a "
            f"branch: {symbolic.stdout.strip()} would move with future commits"
        )
    else:
        raise AssertionError(
            "git symbolic-ref failed (exit "
            f"{symbolic.returncode}); an execution error is NOT evidence of "
            f"detachment: {symbolic.stderr.strip()[:200]}"
        )
    pristine = subprocess.run(["git", "status", "--porcelain"],
                              cwd=repo, capture_output=True, text=True)
    if pristine.returncode != 0:
        raise AssertionError(
            "git status failed; a non-zero returncode with empty stdout is "
            f"NOT proof of a pristine tree: {pristine.stderr.strip()[:200]}"
        )
    if pristine.stdout.strip():
        raise AssertionError(
            "writer checkout is dirty; a qualified rehearsal requires "
            f"pristine source: {pristine.stdout[:200]}"
        )


def assert_writer_revision_provisioned() -> str:
    revision = os.environ.get("REHEARSAL_WRITER_REVISION", "").strip()
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise AssertionError(
            "REHEARSAL_WRITER_REVISION must be provisioned as a full 40-hex "
            "commit SHA for this behavioral rehearsal (tests/REHEARSAL_SETUP.md)"
        )
    return revision
WRITER_REF = "writer-v1"


# --------------------------------------------------------------------------
# candidate image artifact (real bytes)
# --------------------------------------------------------------------------

def _artifact_zip_path(session_dir: Path) -> Path:
    return session_dir / f"{REAL_ARTIFACT_ID}.zip"


@pytest.fixture(scope="session")
def session_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("rehearsal")
    (d / "registries").mkdir()
    return d


CACHE_DIR = Path(os.environ.get("REHEARSAL_CACHE_DIR", "/tmp/opencode/rehearsal-cache"))


@pytest.fixture(scope="session")
def candidate_zip(session_dir: Path) -> Path:
    """Repack the HISTORICAL provider payload for the behavioral rehearsal.

    PROVENANCE — this is SYNTHETIC rehearsal input, not candidate provider
    evidence:
      * payload bytes come from the historical artifact 17461609829 of run
        50856910245 (provider head 70c1f4dc, artifact name image-eccdd033...),
        cached under CACHE_DIR or downloaded with gh on a cold cache;
      * the cached bytes are bound to that source evidence: their sha256 MUST
        equal EXPECTED_HISTORICAL_IMAGE_SHA256 before any repackaging; a
        mismatch or an unavailable payload FAILS the rehearsal (a skipped
        test is not a pass);
      * the repackaged ZIP carries a SYNTHETIC metadata file whose revision
        key is rewritten to the rehearsal revision; explicit provenance lines
        record the historical source so the payload can never be mistaken for
        exact candidate provider evidence;
      * the real candidate qualification (hosted R6) stays bound to the
        exact-main CI artifact after the PR is merged — this helper never
        substitutes it.
    """
    zip_path = _artifact_zip_path(session_dir)
    if zip_path.exists() and zip_path.stat().st_size > 1_000_000:
        return zip_path
    download_dir = CACHE_DIR / "gh-image"
    archive = download_dir / "image.tar.gz"
    if not archive.exists():
        download_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                "gh", "run", "download", REAL_RUN_ID,
                "-R", CANDIDATE_REPOSITORY,
                "-n", REAL_ARTIFACT_NAME,
                "-D", str(download_dir),
            ],
            capture_output=True, text=True, timeout=1200,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "historical provider payload unavailable (run "
                f"{REAL_RUN_ID}, artifact {REAL_ARTIFACT_ID}): "
                f"{result.stderr.strip()[:200]} — a missing payload is a "
                "failed rehearsal, not a skip"
            )
    if not archive.exists():
        raise RuntimeError("downloaded historical artifact lacks image.tar.gz")
    observed = hashlib.sha256(archive.read_bytes()).hexdigest()
    if observed != EXPECTED_HISTORICAL_IMAGE_SHA256:
        raise RuntimeError(
            "cached/downloaded image.tar.gz does not match the pinned digest "
            f"of historical artifact {REAL_ARTIFACT_ID}: observed {observed}, "
            f"expected {EXPECTED_HISTORICAL_IMAGE_SHA256}"
        )
    sha_file = download_dir / "image.tar.gz.sha256"
    if sha_file.exists():
        recorded = sha_file.read_text(encoding="utf-8").strip().split()[0]
        if recorded != EXPECTED_HISTORICAL_IMAGE_SHA256:
            raise RuntimeError(
                "image.tar.gz.sha256 does not match the pinned digest of "
                f"historical artifact {REAL_ARTIFACT_ID}: recorded {recorded}"
            )
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as bundle:
        bundle.write(archive, "image.tar.gz")
        bundle.writestr(
            "image-metadata.txt",
            f"revision={REVISION}\n"
            "provenance=synthetic-repackaged-historical-artifact\n"
            f"source_run_id={REAL_RUN_ID}\n"
            f"source_artifact_id={REAL_ARTIFACT_ID}\n"
            f"source_artifact_name={REAL_ARTIFACT_NAME}\n"
            f"source_provider_head={REVISION}\n"
            f"tested_writer_revision={os.environ.get('REHEARSAL_WRITER_REVISION', '')}\n"
            f"tested_publisher_revision={os.environ.get('REHEARSAL_PUBLISHER_REVISION', '')}\n"
            "synthetic_note=NOT exact candidate provider evidence; hosted R6 "
            "requires the exact-main CI artifact\n",
        )
    return zip_path


def build_candidate_metadata(candidate_zip: Path) -> dict[str, str]:
    zip_digest = sha256_file(candidate_zip)
    import gzip
    import tarfile

    with gzip.open(candidate_zip, "rb") as compressed:
        with zipfile.ZipFile(candidate_zip) as bundle:
            archive_bytes = bundle.read("image.tar.gz")
    import io

    with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes)) as gz:
        with tarfile.open(fileobj=gz, mode="r:") as archive:
            manifest_member = archive.extractfile("manifest.json")
            assert manifest_member is not None
            manifest = json.loads(manifest_member.read())
            config_member = archive.extractfile(manifest[0]["Config"])
            assert config_member is not None
            config_digest = "sha256:" + hashlib.sha256(config_member.read()).hexdigest()
    content_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
    return {
        "zip_digest": zip_digest,
        "content_digest": content_digest,
        "config_digest": config_digest,
    }


# --------------------------------------------------------------------------
# controlled provider HTTP server for the canonical materializer
# --------------------------------------------------------------------------

def build_candidate_zip(session_dir: Path, candidate_zip: Path, metadata: dict[str, str]) -> tuple[Path, str]:
    """Synthetic provider artifact: real image bytes + contract-conformant name."""
    zip_path = session_dir / "provider" / f"image-{REVISION}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if not zip_path.exists():
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as bundle:
            with zipfile.ZipFile(candidate_zip) as source:
                bundle.writestr("image.tar.gz", source.read("image.tar.gz"))
            bundle.writestr("image-metadata.txt", f"revision={REVISION}\n")
    return zip_path, sha256_file(zip_path)


class MaterializerProvider:
    """Serves the canonical materializer the controlled provider responses."""

    def __init__(self, base_dir: Path, artifacts_payload: dict, zip_path: Path, artifact_id: str):
        import http.server
        import threading

        self.zip_path = zip_path
        self.artifact_id = artifact_id

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if "/artifacts?per_page" in self.path:
                    body = json.dumps(artifacts_payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if f"/actions/artifacts/{artifact_id}/zip" in self.path:
                    payload = zip_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_error(404)

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def materializer_loader(target: Path) -> None:
    """Stand-in for the ai-skills checkout that loads the CANONICAL module and
    points it at the rehearsal provider. No behavior is reimplemented."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.environ['REHEARSAL_STANDARDS_SRC'])\n"
        "import materialize_exact_artifacts as canonical\n"
        "canonical.API_ROOT = os.environ['REHEARSAL_API_ROOT']\n"
        "raise SystemExit(canonical.main())\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------
# disposable registries
# --------------------------------------------------------------------------

def _register_session_ports(state: dict, ports: list[int]) -> Path:
    """Maintain ONE session drop-in file covering every registry port used.

    The quarantine and promotion fixtures share the session state; each new
    port is appended and the file is rewritten. The file is removed by the
    state fixture teardown.
    """
    conf_dir = Path.home() / ".config" / "containers" / "registries.conf.d"
    conf_dir.mkdir(parents=True, exist_ok=True)
    state["ports"] = sorted(set(state.get("ports", [])) | set(ports))
    conf = conf_dir / f"zz-rehearsal-{state['suffix']}.conf"
    entries = "".join(
        f'[[registry]]\nlocation = "127.0.0.1:{port}"\ninsecure = true\n'
        for port in state["ports"]
    )
    if conf.exists():
        # ownership is proven by content, not by path identity: only a file
        # whose bytes are exactly this session's last-written policy may be
        # rewritten; anything else (a foreign file, a truncated file) refuses
        existing = conf.read_text(encoding="utf-8", errors="replace")
        if existing != state.get("content"):
            raise RuntimeError(
                f"refusing to overwrite an existing drop-in: {conf}"
            )
    conf.write_text(entries, encoding="utf-8")
    state["content"] = entries
    state["path"] = conf
    return conf





def _remove_session_dropin(conf: Path | None, expected_content: str | None = None) -> None:
    """Remove the session drop-in ONLY if it still holds the session's bytes.

    A file that was replaced or edited after this session wrote it no longer
    belongs to the session and is left on disk untouched.
    """
    if conf is None or not conf.exists():
        return
    if expected_content is not None:
        current = conf.read_text(encoding="utf-8", errors="replace")
        if current != expected_content:
            return  # ownership lost: someone else owns the file now
    conf.unlink()


def _allocated_loopback_port(container: str) -> int:
    """Read the loopback host port the docker runtime actually allocated.

    ``docker run -p 127.0.0.1::5000`` atomically binds an ephemeral host port
    at container start, so the free-port probe (which releases its socket
    before docker runs and therefore proves nothing about collisions) is not
    needed.
    """
    result = docker("port", container, "5000")
    loopback = []
    for line in result.stdout.splitlines():
        host, _, port = line.rpartition(":")
        if host.strip() in ("127.0.0.1", "localhost"):
            loopback.append(int(port))
    assert loopback, f"registry {container} is not exposed on loopback only"
    return loopback[0]


def _wait_registry(port: int) -> None:
    import urllib.error
    import urllib.request

    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v2/", timeout=2) as response:
                if response.status == 200:
                    return
        except urllib.error.HTTPError as error:
            if error.code == 401:
                return
            time.sleep(0.5)
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"registry on port {port} did not become ready")


def _session_suffix_value() -> str:
    """Unique per pytest session: parallel sessions never share resources."""
    return uuid.uuid4().hex[:10]


@pytest.fixture(scope="session")
def session_dropin_state(session_suffix) -> dict:
    """One drop-in file per session covering all registry ports; removed at
    session teardown (parallel sessions keep their own files)."""
    state = {"suffix": session_suffix, "path": None, "ports": [], "content": ""}
    try:
        yield state
    finally:
        _remove_session_dropin(state["path"], state["content"])


@pytest.fixture(scope="session")
def foreign_image(session_suffix: str, session_dir: Path) -> str:
    """A controlled foreign image for the registry-conflict fixture.

    Built locally from a minimal label-only Dockerfile; the conflict test must
    not depend on unrelated images left in the local store by other work.
    """
    build_dir = session_dir / "foreign-image"
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "Dockerfile").write_text(
        'FROM scratch\nLABEL org.rehearsal.foreign="controlled"\n',
        encoding="utf-8",
    )
    tag = f"rehearsal-foreign-{session_suffix}:local"
    docker("build", "-q", "-t", tag, str(build_dir))
    yield tag
    docker("rmi", tag, check=False)


@pytest.fixture(scope="session")
def quarantine_registry(session_dropin_state: dict, session_dir: Path) -> dict:
    """Disposable quarantine-like registry with htpasswd authentication.

    Session-unique container name, a free loopback-only host port and a
    session-scoped registry configuration. Readiness and yield run inside
    try, resource cleanup runs in finally, so a readiness timeout cannot
    leak the container or the configuration.
    """
    session_suffix = session_dropin_state["suffix"]
    name = f"rehearsal-registry-a-{session_suffix}"
    auth_dir = session_dir / "registries" / "a-auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    htpasswd = auth_dir / "htpasswd"
    try:
        import bcrypt
    except ImportError:
        pytest.skip("python bcrypt is required to generate the registry htpasswd")
    hashed = bcrypt.hashpw(REGISTRY_PASSWORD.encode(), bcrypt.gensalt()).decode()
    htpasswd.write_text(f"{REGISTRY_USER}:{hashed}\n", encoding="utf-8")
    run = subprocess.run(
        ["docker", "run", "-d", "--name", name,
         "-p", "127.0.0.1::5000",
         "-v", f"{htpasswd}:/auth/htpasswd:Z",
         "-e", "REGISTRY_AUTH=htpasswd",
         "-e", "REGISTRY_AUTH_HTPASSWD_REALM=rehearsal",
         "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd",
         "registry:2"],
        capture_output=True, text=True, timeout=300,
    )
    if run.returncode != 0:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        pytest.skip(f"cannot start disposable registry: {run.stderr.strip()[:200]}")
    try:
        port = _allocated_loopback_port(name)
        dropin = _register_session_ports(session_dropin_state, [port])
        _wait_registry(port)
        yield {"name": name, "registry": f"127.0.0.1:{port}",
               "repository": QUARANTINE_REPOSITORY,
               "username": REGISTRY_USER, "password": REGISTRY_PASSWORD,
               "registry_dropin": dropin}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


@pytest.fixture(scope="session")
def promotion_registry(session_dropin_state: dict, session_dir: Path) -> dict:
    """Disposable production-like registry (anonymous) for the promotion."""
    session_suffix = session_dropin_state["suffix"]
    name = f"rehearsal-registry-b-{session_suffix}"
    run = subprocess.run(
        ["docker", "run", "-d", "--name", name,
         "-p", "127.0.0.1::5000", "registry:2"],
        capture_output=True, text=True, timeout=300,
    )
    if run.returncode != 0:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        pytest.skip(f"cannot start disposable promotion registry: {run.stderr.strip()[:200]}")
    try:
        port = _allocated_loopback_port(name)
        dropin = _register_session_ports(session_dropin_state, [port])
        _wait_registry(port)
        yield {"name": name, "registry": f"127.0.0.1:{port}", "registry_dropin": dropin}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def registry_catalog_digest(registry: str, repository: str, tag: str) -> str | None:
    result = docker("buildx", "imagetools", "inspect", f"{registry}/{repository}:{tag}",
                    "--format", "{{.Manifest.Digest}}", check=False)
    return result.stdout.strip() or None


def docker_login(registry: str, username: str, password: str) -> None:
    proc = subprocess.run(
        ["docker", "login", registry, "-u", username, "--password-stdin"],
        input=password, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr


def docker_logout(registry: str) -> None:
    subprocess.run(["docker", "logout", registry], capture_output=True, text=True, timeout=60)


@pytest.fixture(scope="session")
def candidate_metadata(candidate_zip: Path) -> dict[str, str]:
    return build_candidate_metadata(candidate_zip)
