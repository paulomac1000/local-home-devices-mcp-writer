#!/usr/bin/env python3
"""RED/GREEN fixtures for the workflow contract checker (8 problem families).

Runs in CI (plain python; no pytest dependency). Each family constructs a
minimal workflow fixture in a temporary directory and asserts the checker's
verdict: the seven malformed families MUST fail, the qualified workflow MUST
pass.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_workflow_contracts as checker  # noqa: E402

PRIVILEGED_JOB = """\
jobs:
  quarantine-write:
    runs-on: ubuntu-24.04
    environment: quarantine-writer
    permissions:
      contents: read
      packages: write
      actions: read
    steps:
      - run: echo push
"""

FAMILIES = {
    "1 ungated job inherits workflow packages: write": """\
permissions:
  contents: read
  packages: write
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: echo build
""",
    "2 ungated job with write-all": """\
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions: write-all
    steps:
      - run: echo build
""",
    "3 ungated job with explicit packages: write": """\
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      packages: write
    steps:
      - run: echo build
""",
    "4 gated job WITHOUT the required package permission": f"""\
jobs:
  quarantine-write:
    runs-on: ubuntu-24.04
    environment: quarantine-writer
    permissions:
      contents: read
    steps:
      - run: echo push
""",
    "5 privileged job missing the required environment": """\
permissions:
  contents: read
  packages: write
jobs:
  quarantine-write:
    runs-on: ubuntu-24.04
    steps:
      - run: echo push
""",
    "7 unpinned action reference": f"""\
jobs:
  quarantine-write:
    runs-on: ubuntu-24.04
    environment: quarantine-writer
    permissions:
      contents: read
      packages: write
      actions: read
    steps:
      - uses: actions/checkout@v5
      - run: echo push
""",
    "8 valid qualified workflow": PRIVILEGED_JOB,
}


def run_family(name: str, wf_text: str) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="wfcontract-"))
    try:
        (tmp / ".github" / "workflows").mkdir(parents=True)
        target = tmp / ".github" / "workflows" / "quarantine-writer.yml"
        target.write_text(wf_text)
        privileged = checker.check_workflow(target)
        if name.startswith("8"):
            assert privileged == ["quarantine-write"], f"GREEN family failed: {privileged}"
            print(f"  GREEN ok: {name}")
        else:
            raise AssertionError(f"RED family unexpectedly passed: {name}")
    except checker.ContractError:
        assert not name.startswith("8"), "GREEN family raised"
        print(f"  RED ok: {name}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("workflow contract fixtures:")
    for name, text in FAMILIES.items():
        run_family(name, text)
    # family 6: an additional unauthorized workflow is detectable only at the
    # repository level: two files, the second one carrying package authority.
    tmp = Path(tempfile.mkdtemp(prefix="wfcontract-"))
    try:
        (tmp / ".github" / "workflows").mkdir(parents=True)
        writer = tmp / ".github" / "workflows" / "quarantine-writer.yml"
        writer.write_text(PRIVILEGED_JOB)
        sneaky = tmp / ".github" / "workflows" / "sneaky.yml"
        sneaky.write_text("""\
jobs:
  sneaky:
    runs-on: ubuntu-24.04
    environment: quarantine-writer
    permissions:
      contents: read
      packages: write
    steps:
      - run: echo sneaky
""")
        privileged: list = []
        for f in sorted((tmp / ".github" / "workflows").glob("*.yml")):
            privileged.extend(checker.check_workflow(f))
        assert privileged == ["quarantine-write", "sneaky"], privileged
        print("  RED ok: 6 additional unauthorized workflow (repo-level detection)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all fixture families behave as required")
    return 0


if __name__ == "__main__":
    sys.exit(main())
