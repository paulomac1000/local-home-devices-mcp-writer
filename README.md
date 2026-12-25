# local-home-devices-mcp-writer

Dedicated, isolated publication writer for the quarantine package of
[paulomac1000/local-home-devices-mcp](https://github.com/paulomac1000/local-home-devices-mcp).

This repository contains **only** publication mechanics (the qualified writer workflow
and the canonical provenance verification glue). It contains no application code, no
private data and no readable secrets.

## Security model

- **Privileged job gating**: the `quarantine-writer` job runs under the
  `quarantine-writer` environment whose deployment branch policy allows only `main` and
  `writer-*` tags — a dispatch from any other ref cannot obtain package write authority.
- **Execution-context control**: branch protection on `main` requires an independent
  approving review (self-review impossible), blocks force pushes and deletions; `writer-*`
  tags are immutable via rulesets with no bypass actors; creation of unrelated tags is
  denied.
- **Least privilege**: default workflow permissions are read-only; `packages: write` is
  declared only by the writer workflow; the only package authority granted to this
  repository is **Write on the quarantine package** — never the production package.
- **Isolation from candidate code**: this repository holds no application code; it
  downloads the exact tested artifact produced by the candidate repository's CI and
  verifies its provenance against the canonical materializer rules before any push.

## Privileged path

`quarantine-writer.yml` is dispatched by the release publisher of the main repository
with the exact tested revision, the candidate CI run id and the image digest. It
verifies candidate provenance, materializes the exact tested image and pushes it **only**
to the quarantine package, then emits a verification receipt. Retries are idempotent: a
writer run for an already-pushed digest refuses to push twice.
