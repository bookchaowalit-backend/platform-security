# platform-security

`Security` platform boundary for the Book Platform portfolio.

## Scope

This repository owns the `security` capability: secret references, policy, audit, WAF controls, privacy.
The Railway Security API serves workspace-scoped secret-reference metadata and
append-only audit events from the Python package in this repository. Secret values
stay with their providers. Gateway ingress and WAF rules have their own rollout.

## Boundary

- Owner: `bookchaowalit-backend`
- Repository: `platform-security`
- Target remote: `https://github.com/bookchaowalit-backend/platform-security.git`
- Contract: `book-platform.contract.v1`
- Status: `active`
- Data owner: the platform boundary identified in `contract.json`

Consumers use the versioned HTTP API with workspace-scoped tokens from Identity.
The Security service owns its PostgreSQL schema and audit write permissions.

## Local verification

Run from this repository:

```bash
bash scripts/check.sh
```

The runtime package (`src/platform_security/`) is developed on the locked
environment: `uv sync --frozen --all-extras`, then `ruff check .`, `mypy` and
`python -m pytest` (set `PLATFORM_TEST_DSN` to a disposable PostgreSQL admin DSN
for the database tests). CI runs the same through the shared `ci-python`
workflow with a coverage gate.

The offline check validates the contract, implementation paths, and security fixtures.
The deployed service exposes `/readyz` for dependency readiness.

## Migration gate

Before changing an ingress route or consumer, add sanitized fixtures for
success, duplicate delivery, timeout and provider failure; prove tenant/privacy
isolation; compare the old and new contract; and rehearse rollback on a
disposable state store. Record the evidence in the parent platform registry.

## Runtime

The Python 3.12+ and PostgreSQL 16+ runtime isolates workspace data with forced
RLS and verified workspace JWTs. The API and operating guide covers startup,
readiness, roles, and recovery. [API and operating guide](docs/runtime.md)
