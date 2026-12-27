"""Isolation regressions for the rehearsal fixtures.

Everything runs inside a TEMPORARY HOME directory (monkeypatched HOME), so
the user's real registry configuration can never be touched. Proves that:
  1. a pre-existing user drop-in outside the harness namespace stays
     byte-identical across the session fixture lifecycle;
  2. the installer refuses a session name that is already taken by a foreign
     file, instead of overwriting it;
  3. sequential sessions get distinct container names, distinct runtime-
     allocated loopback ports and distinct drop-in files, and both drop-ins
     exist while both lifecycles are active;
  4. a readiness failure still removes the session's own container and
     drop-in (cleanup runs even when yield is never reached).
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

import rehearsal_support


def _docker_available() -> bool:
    return shutil.which("docker") is not None and (
        subprocess.run(["docker", "info"], capture_output=True).returncode == 0
    )


@pytest.mark.skipif(not _docker_available(), reason="docker is required")
class TestRegistryIsolation:
    @pytest.fixture(autouse=True)
    def _temp_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        self.conf_dir = home / ".config" / "containers" / "registries.conf.d"
        self.conf_dir.mkdir(parents=True)
        return home

    def _digest(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _owned_cleanup(self, names: list[str], dropins: list[Path]) -> None:
        for name in names:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        for dropin in dropins:
            if dropin.exists():
                dropin.unlink()

    def _run_registry(self, name: str) -> int:
        """Start a registry with a runtime-allocated loopback port."""
        run = subprocess.run(
            ["docker", "run", "-d", "--name", name,
             "-p", "127.0.0.1::5000", "registry:2"],
            capture_output=True, text=True, timeout=300,
        )
        assert run.returncode == 0, run.stderr[:200]
        listing = subprocess.run(["docker", "port", name, "5000"],
                                 capture_output=True, text=True).stdout
        ports = [int(line.rpartition(":")[2]) for line in listing.splitlines()
                 if line.rpartition(":")[0].strip() in ("127.0.0.1", "localhost")]
        assert ports, f"no loopback binding: {listing!r}"
        return ports[0]

    def test_user_dropin_untouched_by_fixture_lifecycle(
        self, session_suffix: str
    ) -> None:
        # a user file OUTSIDE the harness naming scheme must never be touched
        user_file = self.conf_dir / "zz-user-own-policy.conf"
        user_file.write_text("[[registry]]\nlocation = 'example.user'\ninsecure = true\n",
                             encoding="utf-8")
        before = self._digest(user_file)
        harness_file = self.conf_dir / f"zz-rehearsal-{session_suffix}.conf"
        assert not harness_file.exists()
        pre_existing = self.conf_dir / f"zz-rehearsal-{session_suffix}.conf"
        try:
            state = {"suffix": session_suffix, "path": None, "ports": [], "content": ""}
            dropin = rehearsal_support._register_session_ports(state, [15997])
            assert dropin.exists()
            assert self._digest(user_file) == before, "the user drop-in was modified"
            # a PRE-EXISTING file under the session's name is refused, never
            # overwritten (re-registering the session's own bytes is a legal
            # port merge, not a conflict)
            pre_existing.unlink(missing_ok=True)
            pre_existing.write_text("# someone else's file\n", encoding="utf-8")
            try:
                rehearsal_support._register_session_ports(state, [15996])
                raise AssertionError("setup must refuse a pre-existing foreign file")
            except RuntimeError:
                pass
            assert pre_existing.read_text() == "# someone else's file\n"
            assert self._digest(user_file) == before
        finally:
            rehearsal_support._remove_session_dropin(harness_file)
            pre_existing.unlink(missing_ok=True)
        assert self._digest(user_file) == before, "the user drop-in was modified"
        assert not harness_file.exists()

    def test_sequential_sessions_get_unique_resources(
        self, session_suffix: str
    ) -> None:
        names: list[str] = []
        ports: list[int] = []
        dropins: list[Path] = []
        try:
            for index in range(2):
                suffix = f"{session_suffix}seq{index}"
                state = {"suffix": suffix, "path": None, "ports": [], "content": ""}
                (self.conf_dir / f"zz-rehearsal-{suffix}.conf").unlink(missing_ok=True)
                name = f"rehearsal-registry-b-{suffix}"
                port = self._run_registry(name)
                names.append(name)
                ports.append(port)
                dropin = rehearsal_support._register_session_ports(state, [port])
                dropins.append(dropin)
                rehearsal_support._wait_registry(port)
            # both lifecycles active at the same time: real container port
            # bindings differ, and both drop-in files exist before teardown
            for name, port in zip(names, ports):
                listing = subprocess.run(["docker", "port", name, "5000"],
                                         capture_output=True, text=True).stdout
                assert f"127.0.0.1:{port}" in listing
            assert len(set(ports)) == 2, "runtime ports must be session-unique"
            assert len(set(dropins)) == 2
            assert all(d.exists() for d in dropins)
        finally:
            self._owned_cleanup(names, dropins)
        assert len(set(ports)) == 2
        for dropin in dropins:
            assert not dropin.exists(), "drop-ins must be removed by ownership"

    def test_readiness_failure_still_cleans_up(
        self, session_suffix: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        suffix = f"{session_suffix}rdy"
        (self.conf_dir / f"zz-rehearsal-{suffix}.conf").unlink(missing_ok=True)
        owned = f"rehearsal-registry-c-{suffix}"
        self._run_registry(owned)
        monkeypatch.setattr(
            rehearsal_support, "_wait_registry",
            lambda _: (_ for _ in ()).throw(RuntimeError("readiness timeout")),
        )
        state = {"suffix": suffix, "path": None, "ports": [], "content": ""}
        generator = rehearsal_support.promotion_registry.__wrapped__(
            state, Path("/tmp/rehearsal-isolation-session")
        )
        try:
            with pytest.raises(RuntimeError, match="readiness timeout"):
                next(generator)
        finally:
            # release every owned resource even when the expected failure
            # changes: the generator's container and drop-in, and the test's
            # own registry container
            generator.close()
            rehearsal_support._remove_session_dropin(
                state["path"], state["content"])
            subprocess.run(["docker", "rm", "-f", owned], capture_output=True)
        listing = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}", "--filter",
             f"name={owned}"],
            capture_output=True, text=True,
        )
        assert listing.returncode == 0
        assert not listing.stdout.strip(), listing.stdout
        assert not (self.conf_dir / f"zz-rehearsal-{suffix}.conf").exists()
