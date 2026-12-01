# 10XEng

Read [README.md](README.md) for setup and [RUNBOOK.md](RUNBOOK.md) for operations.
Keep these docs focused on external prerequisites and operator actions; link to source for
configuration and runtime details.

- Run the [local quality gate](docs/DEVELOPMENT.md#local-development), including the provider
  SDK build/tests and PostgreSQL tests, from this directory.
- Keep the harness independent of its target repository. App commands, test accounts and media
  belong in that repository's guidance. Worker assignments supply resources, not build procedures.
- Execution requirements belong in `mobile_dev/agent_policy.md`; final response instructions
  belong in the Pydantic model's field descriptions in `mobile_dev/agent_response.py`.
  Implementation and audit procedures belong in the bundled
  `.agents/skills/build-and-audit/SKILL.md`.
- Preserve the original user request when assembling agent context. Use the agent's standard tools,
  skills and `auto` approval mode; do not bypass its sandbox or approvals.
- Preserve session affinity and execution ownership. Lease expiry must not replay coding or stop
  an already running command. Recover through the original worker state after its processes stop.
  Occasional duplicate provider comments after uncertain sends are accepted.
- Use official SDK authentication, transport and retry support. Keep database transactions outside
  provider calls. Scope synchronization to its resource; give background work explicit job state
  rather than copying the worker or borrowing the next coding turn's cancellation/logging state.
- Follow the [trust boundary](docs/SETUP.md#access-and-credentials). Keep credentials out of worktrees and
  protect pending recordings and active state from cleanup. Leave unrelated host services alone.
- Keep tool pins and verified digests consistent across bootstrap and runtime checks. Update
  operator docs only when setup or recovery actions change.

## Python development

- Use Python 3.13 through `uv`; run scripts and tools with `uv run`.
- Follow the Google Python Style Guide with a 100-column line limit. Keep imports at module
  scope unless an optional or expensive dependency needs a documented startup exception.
  Resolve circular dependencies by restructuring the modules.
- Follow the development guide's local validation commands. The test suite uses disposable PostgreSQL
  schemas; the official Pub/Sub emulator and packaged-image checks provide integration coverage.
- Keep credentials, runtime state, recordings and private deployment manifests outside Git.
  Cloud data writes require explicit authorization; an authorized deployment may use its
  documented deployment helpers.
