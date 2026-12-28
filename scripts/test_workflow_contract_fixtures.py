#!/usr/bin/env python3
"""RED/GREEN fixtures for the workflow contract checker.

Covers all required problem families. Families 1-5 and 7-12 assert per-file
rejections; family 6 asserts the checker's REPOSITORY-LEVEL decision
(``main``): a second privileged workflow file is rejected there, and a
writer-only repository passes. No fixture of this file is a substitute for
the real repository scan performed by CI.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_workflow_contracts as checker  # noqa: E402

PRIVILEGED_JOB = """\
on:
  workflow_dispatch: {}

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
    "3b ungated job with contents: write (level check)": """\
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      contents: write
    steps:
      - run: echo build
""",
    "3c ungated job with actions: write": """\
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      actions: write
    steps:
      - run: echo build
""",
    "3d ungated job with inherited actions: write": """\
permissions:
  contents: read
  actions: write
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: echo build
""",
    "4 gated job WITHOUT the required package permission": """\
on: workflow_dispatch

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
on: workflow_dispatch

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
    "8b GREEN: dispatch-only scalar form": """\
on: workflow_dispatch

""" + PRIVILEGED_JOB.split("\n\n", 1)[1],
    "8c GREEN: dispatch-only list form": """\
on: [workflow_dispatch]

""" + PRIVILEGED_JOB.split("\n\n", 1)[1],
    "9 disallowed trigger pull_request_target (scalar)": """\
on: pull_request_target
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: echo build
""",
    "10 disallowed trigger in list form": """\
on: [push, pull_request_target]
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: echo build
""",
    "15 RED: dispatch + push combined": """\
on:
  workflow_dispatch: {}
  push:
    branches: ["main"]
permissions:
  contents: read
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
""",
    "16 RED: dispatch + pull_request combined": """\
on:
  workflow_dispatch: {}
  pull_request:
permissions:
  contents: read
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
""",
    "17 RED: dispatch+push in list form": """\
on: [workflow_dispatch, push]
permissions:
  contents: read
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
""",
    "18 RED: workflow-level actions: write hidden behind job replacement": """\
on: workflow_dispatch
permissions:
  contents: read
  actions: write
jobs:
  other:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    steps:
      - run: echo build
""",
    "11 privileged workflow without workflow_dispatch": """\
on:
  push:
    branches: ["main"]
permissions:
  contents: read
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
""",
    "12 invalid permissions configuration": """\
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      contents: escalated
    steps:
      - run: echo build
""",
    "14 GREEN: mapping-form environment gate": """\
on: workflow_dispatch

jobs:
  quarantine-write:
    runs-on: ubuntu-24.04
    environment:
      name: quarantine-writer
    permissions:
      contents: read
      packages: write
      actions: read
    steps:
      - run: echo push
""",
    "13 GREEN: ungated packages: none grants no authority": """\
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      packages: none
    steps:
      - run: echo build
""",
}

SNEAKY = """\
on: workflow_dispatch

jobs:
  sneaky:
    runs-on: ubuntu-24.04
    environment: quarantine-writer
    permissions:
      contents: read
      packages: write
      actions: read
    steps:
      - run: echo sneaky
"""


EXPECTED_REASONS = {
    "15 RED: dispatch + push combined": "EXACTLY",
    "16 RED: dispatch + pull_request combined": "EXACTLY",
    "17 RED: dispatch+push in list form": "EXACTLY",
    "18 RED: workflow-level actions: write hidden behind job replacement": "write authority",
    "4 gated job WITHOUT the required package permission": "lost packages: write",
    "11 privileged workflow without workflow_dispatch": "workflow_dispatch",
    "9 disallowed trigger pull_request_target (scalar)": "disallowed triggers",
    "10 disallowed trigger in list form": "disallowed triggers",
    "3b ungated job with contents: write (level check)": "write authority",
    "3c ungated job with actions: write": "write authority",
    "3d ungated job with inherited actions: write": "write authority",
    "13 GREEN: ungated packages: none grants no authority": "",
    "8 valid qualified workflow": "",
}


def run_family(name: str, wf_text: str) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="wfcontract-"))
    try:
        (tmp / ".github" / "workflows").mkdir(parents=True)
        target = tmp / ".github" / "workflows" / "quarantine-writer.yml"
        target.write_text(wf_text)
        privileged = checker.check_workflow(target)
        if name.startswith(("8", "13", "14")) or name.startswith("8b") or name.startswith("8c"):
            assert privileged == [] or privileged == ["quarantine-write"], privileged
            print(f"  GREEN ok: {name}")
        else:
            raise AssertionError(f"RED family unexpectedly passed: {name}")
    except (checker.ContractError, ValueError) as err:
        assert not (name.startswith(("8", "13", "14")) or name.startswith("8b") or name.startswith("8c")), f"GREEN family raised: {name}: {err}"
        reason = EXPECTED_REASONS.get(name)
        if reason:
            assert reason in str(err), f"{name}: unexpected rejection reason: {err}"
        print(f"  RED ok: {name}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_repo_level() -> None:
    """Family 6 through the checker's repository-level entry point (main)."""
    tmp = Path(tempfile.mkdtemp(prefix="wfcontract-"))
    try:
        workflows = tmp / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "quarantine-writer.yml").write_text(PRIVILEGED_JOB)
        sneaky = workflows / "sneaky.yml"
        sneaky.write_text(SNEAKY)
        # prove SNEAKY passes per-file validation: the rejection must come
        # from the repository-level privileged-job count, not a per-file error
        assert checker.check_workflow(sneaky) == ["sneaky"]
        try:
            checker.main(tmp)
        except checker.ContractError:
            print("  RED ok: 6 additional unauthorized workflow (repository-level main)")
        else:
            raise AssertionError("repository-level decision accepted two privileged workflows")
        # writer-only repository must pass through the same entry point
        sneaky.unlink()
        rc = checker.main(tmp)
        assert rc == 0, rc
        print("  GREEN ok: writer-only repository passes main(base_dir)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("workflow contract fixtures:")
    for name, text in FAMILIES.items():
        run_family(name, text)
    run_repo_level()
    print("all fixture families behave as required")
    return 0


if __name__ == "__main__":
    sys.exit(main())
