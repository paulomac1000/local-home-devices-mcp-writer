"""Direct RED/GREEN for the declared-writer-coordinates invariant.

Builds the qualified publisher workflow and mutates ONE declaration at a
time: every violation must fail assert_declared_writer_coordinates, the
unmodified publisher must pass. Independent of the controlled-provider
rehearsal: removing or changing the real declaration fails here even if the
behavioral steps would run.
"""
from __future__ import annotations

import copy

import pytest

from rehearsal_support import (
    assert_declared_writer_coordinates,
    DECLARED_WRITER_REF,
    DECLARED_WRITER_REVISION,
    provisioned_publisher,
)


def real_publisher() -> dict:
    import yaml
    return yaml.safe_load(provisioned_publisher().read_text(encoding="utf-8"))


def _dispatch_env(doc: dict) -> dict:
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            env = step.get("env")
            if isinstance(env, dict) and "WRITER_REVISION" in env \
                    and "Dispatch" in str(step.get("name")):
                return env
    raise AssertionError("dispatch env not found")


def _receipt_env(doc: dict) -> dict:
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            env = step.get("env")
            if isinstance(env, dict) and "WRITER_REVISION" in env \
                    and ("receipt" in str(step.get("name")).lower()
                         or "Wait for" in str(step.get("name"))):
                return env
    raise AssertionError("receipt env not found")


def test_green_unmodified_publisher() -> None:
    assert_declared_writer_coordinates(real_publisher())


def test_red_missing_dispatch_declaration() -> None:
    doc = real_publisher()
    del _dispatch_env(doc)["WRITER_REVISION"]
    with pytest.raises(AssertionError, match="no dispatch step"):
        assert_declared_writer_coordinates(doc)


def test_red_missing_receipt_declaration() -> None:
    doc = real_publisher()
    del _receipt_env(doc)["WRITER_REVISION"]
    with pytest.raises(AssertionError, match="receipt-verification step"):
        assert_declared_writer_coordinates(doc)


def test_red_no_declaration_at_all() -> None:
    doc = real_publisher()
    del _dispatch_env(doc)["WRITER_REVISION"]
    del _receipt_env(doc)["WRITER_REVISION"]
    with pytest.raises(AssertionError, match="declares no WRITER_REVISION"):
        assert_declared_writer_coordinates(doc)


def test_red_wrong_revision_consistently_declared() -> None:
    """A consistently declared WRONG revision fails the per-step check."""
    doc = real_publisher()
    _dispatch_env(doc)["WRITER_REVISION"] = "b" * 40
    _receipt_env(doc)["WRITER_REVISION"] = "b" * 40
    with pytest.raises(AssertionError, match="WRITER_REVISION"):
        assert_declared_writer_coordinates(doc)


def test_red_cross_step_discrepancy() -> None:
    """Two different declared revisions fail the cross-step check first."""
    doc = real_publisher()
    _dispatch_env(doc)["WRITER_REVISION"] = "b" * 40
    with pytest.raises(AssertionError, match="discrepancy"):
        assert_declared_writer_coordinates(doc)


def test_red_wrong_ref() -> None:
    doc = real_publisher()
    _dispatch_env(doc)["WRITER_REF"] = "writer-v1"
    with pytest.raises(AssertionError, match="WRITER_REF"):
        assert_declared_writer_coordinates(doc)


def test_red_wrong_repository() -> None:
    doc = real_publisher()
    _dispatch_env(doc)["WRITER_REPOSITORY"] = "paulomac1000/local-home-devices-mcp-execution"
    with pytest.raises(AssertionError, match="WRITER_REPOSITORY"):
        assert_declared_writer_coordinates(doc)


def test_red_cross_step_revision_discrepancy() -> None:
    doc = real_publisher()
    _dispatch_env(doc)["WRITER_REVISION"] = DECLARED_WRITER_REVISION
    _receipt_env(doc)["WRITER_REVISION"] = "c" * 40
    with pytest.raises(AssertionError, match="discrepancy"):
        assert_declared_writer_coordinates(doc)


def test_red_empty_configuration() -> None:
    with pytest.raises((AssertionError, TypeError, AttributeError)):
        assert_declared_writer_coordinates({})


def test_green_provisioned_future_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Post-sync provisioning: the expected pair is env-controlled, so the
    future writer-v3 coordinates never need to be embedded in code."""
    doc = real_publisher()
    env = _dispatch_env(doc)
    env["WRITER_REF"] = "writer-v3"
    env["WRITER_REVISION"] = "d" * 40
    _receipt_env(doc)["WRITER_REVISION"] = "d" * 40
    monkeypatch.setenv("REHEARSAL_DECLARED_WRITER_REF", "writer-v3")
    monkeypatch.setenv("REHEARSAL_DECLARED_WRITER_REVISION", "d" * 40)
    assert_declared_writer_coordinates(doc)
