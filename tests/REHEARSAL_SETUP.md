# Behavioral rehearsal — reproduction recipe

The rehearsal qualifies the REAL writer workflow and the REAL release
publisher against controlled infrastructure (mock GitHub provider, controlled
HTTP provider for the canonical materializer, real image bytes from the
candidate CI, two disposable loopback registries). It must run from an exact,
pristine checkout of the writer revision under test.

## Dependencies

- Python 3.11+ with `pytest`, `yaml` (PyYAML), `bcrypt`
  (`python -m pip install pytest pyyaml bcrypt`)
- `docker` and `skopeo` on PATH (Docker treats 127.0.0.1 registries as
  insecure by default; skopeo receives a session-scoped insecure-registry
  drop-in that the harness installs under the standard conf.d directory with
  a random 10-hex session suffix. The file is removed at session teardown
  only if its content is still exactly what the session wrote; the user's
  own registry configuration files are never read, written or removed)
- `CONTAINERS_REGISTRIES_CONF` is additionally exported into the executed
  step environments pointing at the same drop-in for tools that honor it
- GitHub CLI (`gh`) authenticated for the candidate repository: on a cold
  cache the fixture downloads the real image artifact with
  `gh run download`; `gh` must be able to read Actions artifacts of
  `paulomac1000/local-home-devices-mcp`
- Pytest writes session files under its own temporary root; override that
  root with `pytest --basetemp=<dir>` if needed (the harness does not use a
  custom session-root variable)

## Provisioned sources

1. **Writer revision under test** — the checkout must be an exact detached
   HEAD of the qualified revision with a pristine tree:

       cd <writer checkout>
       git checkout --detach <qualified-sha>
       git status --porcelain   # must be empty

2. **Candidate publisher** — a checkout of
   `paulomac1000/local-home-devices-mcp`:

       export LHD_PUBLISH_YML=<lhd-checkout>/.github/workflows/publish.yml

3. **Canonical materializer** — the pinned ai-skills authority checkout.
   Clone it OUTSIDE the writer checkout (an untracked directory inside the
   writer tree would fail the pristine-source requirement):

       cd "$WORK"   # a scratch directory outside any repository
       git clone https://github.com/paulomac1000/ai-skills.git
       git -C ai-skills checkout a94d46f13f5ce4b91c1ec43d61211f0045073a70
       export REHEARSAL_STANDARDS_SRC="$WORK/ai-skills/scripts"
       # the harness verifies the checkout HEAD equals the pinned authority
       # (override the pin only with an explicit qualification decision:
       # REHEARSAL_MATERIALIZER_AUTHORITY=<sha>)

4. **Qualified writer revision for this run**:

       export REHEARSAL_WRITER_REVISION=$(git -C <writer checkout> rev-parse HEAD)

5. **Candidate publisher revision and declared writer coordinates**:

       export REHEARSAL_PUBLISHER_REVISION=$(git -C <lhd-checkout> rev-parse HEAD)
       # PRE writer-v3 sync the publisher declares the historical pair:
       export REHEARSAL_DECLARED_WRITER_REF=writer-v2
       export REHEARSAL_DECLARED_WRITER_REVISION=081910a6351471eb59b05906738298c22e703e3d
       # AFTER the LHD sync, provision the NEW qualified pair instead
       # (never a future SHA embedded in code):
       # export REHEARSAL_DECLARED_WRITER_REF=writer-v3
       # export REHEARSAL_DECLARED_WRITER_REVISION=<new-peeled-sha>

## Synthetic rehearsal payload (provenance boundary)

`candidate_zip` repackages the HISTORICAL provider payload (artifact
17461609829 of run 50856910245, provider head 70c1f4dc, artifact name
image-eccdd033...) as synthetic rehearsal input. Its bytes are verified
against the pinned digest of that artifact before any use, and the repackaged
metadata carries explicit provenance lines. It is NOT exact candidate provider
evidence: the hosted R6 qualification requires the exact-main CI artifact of
the merged revision.

## Run

    cd <writer checkout>
    python3 -m pytest tests/ -q

## Isolation guarantees

- Registry containers: session-unique names, free loopback-only host ports
  (`127.0.0.1:<port>:5000`), unconditional teardown in `finally`.
- Registry configuration: session-scoped file injected via
  `CONTAINERS_REGISTRIES_CONF`; the user's global containers config is never
  read, written or deleted.
- `RUNNER_TEMP`: always rehearsal-owned (the work directory's `runner-temp`);
  inherited parent values are stripped.
- Parallel sessions are safe: no shared names, no shared ports, no shared
  configuration paths.
