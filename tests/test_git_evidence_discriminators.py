"""Focused failure discriminators for the Git-evidence controls.

A non-zero git exit with EMPTY stdout must never be accepted as proof of a
pristine tree; a detached-HEAD check must distinguish the expected
symbolic-ref exit 1 from a git execution error (exit 2/128).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import rehearsal_support


def _cp(args, rc, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, rc, stdout, stderr)


class TestDetachedWriterCheckout:
    def _patch(self, monkeypatch, *, head_rc=0, head_out="a" * 40,
               sym_rc=1, sym_out="", sym_err="",
               status_rc=0, status_out=""):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if "rev-parse" in args:
                return _cp(args, head_rc, head_out)
            if "symbolic-ref" in args:
                return _cp(args, sym_rc, sym_out, sym_err)
            if "status" in args:
                return _cp(args, status_rc, status_out)
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(rehearsal_support.subprocess, "run", fake_run)
        return calls

    def test_green_detached_exact_pristine(self, monkeypatch) -> None:
        self._patch(monkeypatch)
        rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_on_branch(self, monkeypatch) -> None:
        self._patch(monkeypatch, sym_rc=0, sym_out="refs/heads/main\n")
        with pytest.raises(AssertionError, match="DETACHED exact revision"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_symbolic_ref_execution_error_not_accepted(
        self, monkeypatch
    ) -> None:
        self._patch(monkeypatch, sym_rc=128, sym_err="fatal: not a git repository\n")
        with pytest.raises(AssertionError, match="execution error is NOT evidence"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_head_mismatch(self, monkeypatch) -> None:
        self._patch(monkeypatch, head_out="b" * 40)
        with pytest.raises(AssertionError, match="!= the provisioned"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_head_git_failure(self, monkeypatch) -> None:
        self._patch(monkeypatch, head_rc=128, head_out="")
        with pytest.raises(AssertionError, match="git rev-parse failed"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_status_git_failure_empty_stdout(self, monkeypatch) -> None:
        self._patch(monkeypatch, status_rc=128, status_out="")
        with pytest.raises(AssertionError, match="NOT proof of a pristine tree"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)

    def test_red_dirty_tree(self, monkeypatch) -> None:
        self._patch(monkeypatch, status_out=" M tests/x.py\n")
        with pytest.raises(AssertionError, match="checkout is dirty"):
            rehearsal_support.assert_detached_writer_checkout(Path("/repo"), "a" * 40)


class TestProvisionedPublisherEvidence:
    def _patch(self, monkeypatch, tmp_path: Path, *, status_rc=0, status_out="",
               head_out="a" * 40):
        pub = tmp_path / "repo/.github/workflows/publish.yml"
        pub.parent.mkdir(parents=True)
        pub.write_text("name: publish\n", encoding="utf-8")
        monkeypatch.setenv("LHD_PUBLISH_YML", str(pub))
        monkeypatch.setenv("REHEARSAL_PUBLISHER_REVISION", "a" * 40)

        def fake_run(args, **kwargs):
            if "rev-parse" in args:
                return _cp(args, 0, head_out)
            if "status" in args:
                return _cp(args, status_rc, status_out,
                           "fatal: unable to read repository" if status_rc else "")
            if "show" in args:
                return _cp(args, 0, "name: publish\n")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(rehearsal_support.subprocess, "run", fake_run)
        return pub

    def test_green_pristine_publisher(self, monkeypatch, tmp_path: Path) -> None:
        pub = self._patch(monkeypatch, tmp_path)
        assert rehearsal_support.provisioned_publisher() == pub

    def test_red_status_failure_empty_stdout_is_not_pristine(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        self._patch(monkeypatch, tmp_path, status_rc=128, status_out="")
        with pytest.raises(RuntimeError, match="NOT proof of a pristine tree"):
            rehearsal_support.provisioned_publisher()

    def test_red_dirty_publisher(self, monkeypatch, tmp_path: Path) -> None:
        self._patch(monkeypatch, tmp_path, status_out=" M .github/workflows/publish.yml\n")
        with pytest.raises(RuntimeError, match="publisher checkout is dirty"):
            rehearsal_support.provisioned_publisher()

    def test_red_head_mismatch(self, monkeypatch, tmp_path: Path) -> None:
        self._patch(monkeypatch, tmp_path, head_out="b" * 40)
        with pytest.raises(RuntimeError, match="!= the provisioned revision"):
            rehearsal_support.provisioned_publisher()
