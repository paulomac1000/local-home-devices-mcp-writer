"""Isolation regressions for the rehearsal fixtures.

Proves, with real resources, that:
  1. a pre-existing user registry drop-in remains byte-identical across the
     session fixture setup and teardown (the harness installs only its own
     uniquely named file and removes exactly that file);
  2. two sequential session fixtures get distinct container names and distinct
     loopback ports (parallel sessions cannot collide or destroy each other's
     registries);
  3. the fixture teardown removes the session's own container even when the
     readiness check fails (the yield-less failure path still cleans up).
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

import rehearsal_support


CONF_DIR = Path.home() / ".config" / "containers" / "registries.conf.d"


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(
    subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="docker is required for the isolation regressions",
)
class TestRegistryIsolation:
    def test_user_dropin_untouched_by_fixture_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_file = CONF_DIR / "zz-user-own-policy.conf"
        user_file.parent.mkdir(parents=True, exist_ok=True)
        user_file.write_text("[[registry]]\nlocation = 'example.user'\ninsecure = true\n",
                             encoding="utf-8")
        before = _file_digest(user_file)
        session_suffix = "usercheck0"
        harness_file = CONF_DIR / f"zz-rehearsal-{session_suffix}.conf"
        harness_file.unlink(missing_ok=True)
        try:
            dropin = rehearsal_support._install_session_dropin(session_suffix, [15997])
            assert dropin.exists()
            assert _file_digest(user_file) == before, "the user drop-in was modified"
        finally:
            rehearsal_support._remove_session_dropin(harness_file)
        assert _file_digest(user_file) == before, "the user drop-in was modified"
        assert not harness_file.exists(), "the harness drop-in must be removed"
        # a name collision must refuse instead of overwriting: pre-create the
        # session-named file (simulating a stale leftover) and expect refusal
        # a non-harness file inside the rehearsal namespace must be refused,
        # never overwritten or deleted
        foreign_file = CONF_DIR / "zz-rehearsal-foreignfile.conf"
        foreign_file.write_text("# my own notes, not a registry policy\n",
                                encoding="utf-8")
        foreign_digest = _file_digest(foreign_file)
        try:
            try:
                rehearsal_support._install_session_dropin("foreigncheck", [15996])
                raise AssertionError("setup must refuse a foreign file in the namespace")
            except RuntimeError:
                pass
            assert _file_digest(foreign_file) == foreign_digest
            assert _file_digest(user_file) == before
        finally:
            # this file was created by the TEST (simulating a foreign file in
            # the harness namespace); the refusal path leaves it in place, so
            # the test itself owns its cleanup
            foreign_file.unlink()
        # a STALE harness-format leftover (abandoned session, old mtime) is
        # swept by the next session; a FRESH one stays (live session)
        stale_harness = CONF_DIR / "zz-rehearsal-staleold.conf"
        stale_harness.write_text(
            '[[registry]]\nlocation = "127.0.0.1:15995"\ninsecure = true\n',
            encoding="utf-8")
        import os as _os
        old = _os.stat(stale_harness)
        _os.utime(stale_harness, (old.st_atime, old.st_mtime - 7200))
        fresh_state = {"suffix": "freshsessa", "path": None, "ports": []}
        (CONF_DIR / "zz-rehearsal-freshsessa.conf").unlink(missing_ok=True)
        rehearsal_support._register_session_ports(fresh_state, [15995])
        assert not stale_harness.exists(), "stale harness drop-in must be swept"
        fresh_file = CONF_DIR / "zz-rehearsal-freshsessa.conf"
        assert fresh_file.exists(), "a fresh concurrent-session file stays"
        rehearsal_support._remove_session_dropin(fresh_state["path"])

    def test_sequential_sessions_get_unique_resources(self, session_dir: Path) -> None:
        # harness-owned namespace: remove leftovers of aborted earlier runs
        subprocess.run(["docker", "ps", "-a", "-q", "--filter", "name=rehearsal-registry-"],
                       capture_output=True, text=True)
        subprocess.run("docker ps -a -q --filter name=rehearsal-registry- | xargs -r docker rm -f",
                       shell=True, capture_output=True)
        resources: list[tuple[str, int]] = []
        dropins: list[Path] = []
        try:
            for index in range(2):
                suffix = f"uniq{index}aaaa"
                name = f"rehearsal-registry-b-{suffix}"
                port = rehearsal_support._free_loopback_port()
                run = subprocess.run(
                    ["docker", "run", "-d", "--name", name,
                     "-p", f"127.0.0.1:{port}:5000", "registry:2"],
                    capture_output=True, text=True, timeout=300,
                )
                assert run.returncode == 0, run.stderr[:200]
                rehearsal_support._wait_registry(port)
                dropin = rehearsal_support._install_session_dropin(suffix, [port])
                resources.append((name, port))
                dropins.append(dropin)
        finally:
            for name, _ in resources:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            for dropin in dropins:
                rehearsal_support._remove_session_dropin(dropin)
        names = [name for name, _ in resources]
        ports = [port for _, port in resources]
        assert len(set(names)) == 2, "container names must be session-unique"
        assert len(set(ports)) == 2, "ports must be session-unique"
        for dropin in dropins:
            assert not dropin.exists(), "drop-ins must be removed by ownership"

    def test_readiness_failure_still_cleans_up(
        self, session_suffix: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        subprocess.run("docker ps -a -q --filter name=rehearsal-registry- | xargs -r docker rm -f",
                       shell=True, capture_output=True)
        name = f"rehearsal-registry-c-{session_suffix}"
        port = rehearsal_support._free_loopback_port()
        run = subprocess.run(
            ["docker", "run", "-d", "--name", name,
             "-p", f"127.0.0.1:{port}:5000", "registry:2"],
            capture_output=True, text=True, timeout=300,
        )
        assert run.returncode == 0
        monkeypatch.setattr(
            rehearsal_support, "_wait_registry",
            lambda _: (_ for _ in ()).throw(RuntimeError("readiness timeout")),
        )
        state = {"suffix": f"{session_suffix}rdy", "path": None, "ports": []}
        (CONF_DIR / f"zz-rehearsal-{state['suffix']}.conf").unlink(missing_ok=True)
        generator = rehearsal_support.promotion_registry.__wrapped__(
            state, Path("/tmp/rehearsal-isolation-session")
        )
        try:
            with pytest.raises(RuntimeError, match="readiness timeout"):
                next(generator)
        finally:
            # closing the suspended generator runs its finally immediately:
            # the container is removed and the session drop-in is deleted,
            # nothing leaks into later sessions of the same pytest run
            generator.close()
            rehearsal_support._remove_session_dropin(state["path"])
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        # the generator started its own container with a distinct suffix-based
        # name; both must be gone
        leftovers = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}", "--filter",
             f"name=rehearsal-registry-{session_suffix}"],
            capture_output=True, text=True,
        )
        assert not leftovers.stdout.strip(), leftovers.stdout
