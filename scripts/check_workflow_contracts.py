#!/usr/bin/env python3
"""Workflow contract checker for this execution repository.

Models GitHub Actions effective permissions exactly:
  * a job that declares no permissions inherits the workflow-level declaration;
  * an explicit job declaration REPLACES the workflow-level declaration;
  * ``permissions: {}`` means no permissions at all;
  * ``read-all`` / ``write-all`` are special (broad) forms;
  * anything else that is not a mapping, ``read-all``, ``write-all`` or ``none``
    is invalid configuration and must fail.

Contract enforced over EVERY workflow in ``.github/workflows``:
  1. Effective ``packages: write`` is allowed only in the single privileged
     job gated by the ``quarantine-writer`` environment.
  2. That gated job MUST carry effective ``packages: write`` (the writer must
     be able to push) and MUST NOT use the broad ``write-all`` form.
  3. Workflow-level declarations must never grant ``packages: write`` (no
     inheritance hazards by construction).
  4. Non-gated jobs may only hold ``contents: read`` and ``actions: read``.
  5. Allowed triggers: push, pull_request, workflow_dispatch.
  6. Every external ``uses:`` reference (job or step level) is pinned to a
     full 40-hex commit SHA. Local (``./``) and ``docker://`` refs are exempt.

The checker itself parses YAML with PyYAML provided by the runner image; this
job is validation-only and holds no authority.
"""
from __future__ import annotations

import fnmatch
import re
import sys
from pathlib import Path

import yaml

WORKFLOW_DIR = Path(".github/workflows")
PRIVILEGED_ENV = "quarantine-writer"
ALLOWED_TRIGGERS = {"push", "pull_request", "workflow_dispatch"}
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
NON_GATED_ALLOWED = {"contents", "actions"}


class ContractError(SystemExit):
    pass


def fail(location: str, message: str) -> "ContractError":
    return ContractError(f"CONTRACT VIOLATION [{location}]: {message}")


def _scope(decl) -> dict | str:
    """Normalize a permissions declaration to a scope mapping.

    Returns a dict for mapping declarations and the two special forms, or the
    literal string for invalid configurations (never silently accepted).
    """
    if decl is None:
        return {}  # nothing declared at this level; caller resolves inheritance
    if isinstance(decl, dict):
        return {str(k): str(v) for k, v in decl.items()}
    if decl in ("read-all", "write-all", "none"):
        return decl
    return "<invalid>"


def effective_permissions(workflow: dict, job: dict) -> dict | str:
    """Effective permission scope of a job under GitHub Actions semantics."""
    if "permissions" in job:
        scope = _scope(job["permissions"])
    elif "permissions" in workflow:
        scope = _scope(workflow["permissions"])
    else:
        scope = {}  # repository default (read-only here); nothing granted
    return scope


def iter_uses(node, path: str, hits: list) -> None:
    """Collect every ``uses:`` reference at any depth (steps, jobs, ...)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                hits.append((path, value))
            else:
                iter_uses(value, path, hits)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            iter_uses(item, f"{path}[{index}]", hits)


def normalize_triggers(decl):
    """Normalize an ``on:`` declaration to a set of event names.

    Handles the scalar (``on: push``), list (``on: [push, pull_request]``) and
    mapping (``on: {push: ...}``) forms, plus the PyYAML 1.1 quirk that reads
    the bare ``on`` key as the boolean ``True``. Invalid declarations raise.
    """
    if decl is None:
        return set()
    if isinstance(decl, str):
        return {decl}
    if isinstance(decl, list):
        return {item for item in decl}
    if isinstance(decl, dict):
        return {str(key) for key in decl}
    raise ValueError(f"invalid trigger declaration: {decl!r}")


def environment_name(job: dict) -> str | None:
    """Return the environment name from either string or mapping form."""
    env = job.get("environment")
    if isinstance(env, str):
        return env
    if isinstance(env, dict):
        name = env.get("name")
        return name if isinstance(name, str) else None
    return None


def check_workflow(path: Path) -> list:
    """Return the list of privileged (packages: write) job names or raise."""
    doc = yaml.safe_load(path.read_text())
    if doc is None:
        return []
    location = str(path)
    triggers = normalize_triggers(doc.get(True, doc.get("on", {})))
    disallowed = triggers - ALLOWED_TRIGGERS
    if disallowed:
        raise fail(location, f"disallowed triggers: {sorted(disallowed)}")
    wf_scope = _scope(doc.get("permissions"))
    if isinstance(wf_scope, str):
        if wf_scope == "write-all":
            raise fail(location, "workflow-level write-all is forbidden")
        if wf_scope in ("read-all", "none"):
            wf_scope = {}
        else:
            raise fail(location, "invalid workflow-level permissions configuration")
    leaked = [scope for scope, level in wf_scope.items() if level == "write"]
    if leaked:
        raise fail(location, f"workflow-level write authority is forbidden "
                             f"(it would leak to any ungated job through "
                             f"inheritance): {sorted(leaked)}: write")
    privileged_jobs = [
        name for name, job in (doc.get("jobs") or {}).items()
        if environment_name(job) == PRIVILEGED_ENV
    ]
    if privileged_jobs and triggers != {"workflow_dispatch"}:
        raise fail(location,
                   f"the privileged writer workflow must declare EXACTLY the "
                   f"workflow_dispatch trigger (dispatch-only contract; push or "
                   f"pull_request would let unqualified refs execute the "
                   f"privileged file), got: {sorted(triggers) or 'none'}")
    violations_privileged = []
    for job_name, job in (doc.get("jobs") or {}).items():
        scope = effective_permissions(doc, job)
        if isinstance(scope, str):
            if scope == "write-all":
                raise fail(f"{location}#{job_name}", "write-all is forbidden")
            if scope == "none":
                scope = {}
            else:
                raise fail(f"{location}#{job_name}", "invalid permissions configuration")
        gated = environment_name(job) == PRIVILEGED_ENV
        if scope.get("packages") == "write":
            if not gated:
                raise fail(f"{location}#{job_name}",
                           "effective packages: write without the "
                           f"{PRIVILEGED_ENV} environment gate (check "
                           "inheritance, write-all and explicit declarations)")
            required = {"contents": "read", "packages": "write", "actions": "read"}
            if scope != required:
                raise fail(f"{location}#{job_name}",
                           f"privileged job must carry exactly {required}, got {scope}")
            violations_privileged.append(job_name)
        elif gated:
            raise fail(f"{location}#{job_name}",
                       f"the {PRIVILEGED_ENV}-gated job lost packages: write; "
                       "the writer could no longer push to the quarantine registry")
        if not gated:
            # Authority model: level "write" grants authority anywhere, "none"
            # disables a scope entirely (no authority), "read" is the only
            # non-gated level, anything else is invalid configuration.
            for scope_name, level in scope.items():
                if level == "write":
                    raise fail(f"{location}#{job_name}",
                               f"non-gated job holds write authority: "
                               f"{scope_name}: write (check inheritance, "
                               "write-all and explicit declarations)")
                if level == "none":
                    continue
                if level != "read":
                    raise fail(f"{location}#{job_name}",
                               f"invalid permission level: {scope_name}: {level!r}")
            unexpected_scopes = set(scope) - NON_GATED_ALLOWED - {
                name for name, level in scope.items() if level == "none"
            }
            if unexpected_scopes:
                raise fail(f"{location}#{job_name}",
                           f"non-gated job holds unexpected permission scopes: "
                           f"{sorted(unexpected_scopes)}")
    uses: list = []
    iter_uses(doc, location, uses)
    for where, ref in uses:
        if ref.startswith("./") or ref.startswith("docker://"):
            continue
        target, _, version = ref.partition("@")
        if not version:
            raise fail(where, f"unpinned action reference: {ref}")
        if not FULL_SHA.match(version):
            raise fail(where, f"action reference not pinned to a full 40-hex SHA: {ref}")
    return violations_privileged


def main(base_dir: Path | None = None) -> int:
    root = Path(base_dir) if base_dir is not None else Path(".")
    workflows = root / WORKFLOW_DIR
    privileged: list = []
    files = sorted(workflows.glob("*.y*ml")) if workflows.is_dir() else []
    if not files:
        print("no workflows found", file=sys.stderr)
        return 1
    for path in files:
        privileged.extend(check_workflow(path))
    if len(privileged) != 1 or privileged != ["quarantine-write"]:
        raise fail(str(workflows),
                   f"expected exactly one privileged job 'quarantine-write', got {privileged}")
    print(f"workflow contracts OK ({len(files)} workflows, 1 privileged job)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
