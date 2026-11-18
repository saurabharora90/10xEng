---
name: build-and-audit
description: Implement a feature or bug fix end to end, run the repository's local quality gates, and repeat fresh context-free code audits until no actionable findings remain. Use when the user asks to build, fix, complete, or hand off a code change with thorough validation; do not use for read-only explanation, diagnosis, or review requests.
---

# Build and Audit

Own the requested change through implementation, local verification, and an independent audit loop. Adapt the mechanics to the repository and risk; do not assume a particular language, build system, platform, or service.

## 1. Establish the contract

- Read every applicable repository instruction file before changing code. Follow nested instructions for each affected directory.
- Inspect the working tree first. Preserve unrelated user changes and determine which existing edits are in scope.
- Inspect the implementation, tests, build configuration, and analogous features. Treat existing patterns as evidence, not proof that they are correct.
- Reproduce the bug or establish the current behavior when practical. For a feature, identify the externally observable contract and likely failure modes.
- Ask only when a missing choice would materially alter the result or require broader authority. Otherwise make a narrow, explicit assumption and proceed.
- Use applicable domain skills for specialized work. This skill coordinates the workflow; it does not replace platform-specific expertise.

## 2. Implement the smallest complete change

- Change every layer required for the behavior to work, such as implementation, wiring, configuration, schema, UI, observability, tests, and maintained documentation.
- Keep the change scoped to the user's request.
- Preserve compatibility unless the user requested a breaking change.
- Cover representative success, failure, fallback, and edge paths. If an enum or closed set maps to a durable contract, cover every case so renamed or regrouped values cannot drift silently.
- When a source change alters documented runtime behavior or a maintained skill, update that documentation in the same change.

## 3. Run the local quality gate

Derive the commands from repository instructions and the affected build graph. Prefer the supported local path and warm caches; do not substitute another build system merely because it is familiar.

Run, as applicable:

1. The repository formatter on changed files.
2. Linters and static/type checks.
3. Focused tests closest to the change.
4. Broader affected-package or subsystem tests when warranted.
5. Compilation, packaging, code generation, or application builds.
6. A runtime smoke test, query dry-run, rendered-artifact inspection, or equivalent boundary validation when static tests cannot prove integration.
7. `git diff HEAD --check`, `git status --short`, and a review of the complete change.

Also verify these invariants:

- Required new files are tracked or otherwise explicitly included in the deliverable. Remember that `git diff HEAD` omits untracked files.
- Generated files are current when the repository expects them, without committing disposable local outputs.
- A validation command blocked by an unsupported host platform or unrelated environment issue is not reported as passed. Use the repository-supported validation path and disclose any residual gap.

Fix failures introduced by the change. Distinguish pre-existing failures with evidence; do not silently ignore them or repair unrelated code without authorization.

### Device builds and installation

When the application targets a device platform:

- Discover connected physical devices appropriate for the target platform before choosing a build destination. Prefer the user's connected device over an emulator or simulator unless the user explicitly requests another destination. If several suitable devices are connected, use the device already identified in the session; ask only if the intended device is ambiguous.
- Use the repository-supported project, build variant/configuration, and existing warm build cache. Pass the configuration explicitly when the build tool's default differs from the project's intended configuration.
- After a successful build, install that build on the selected connected device as part of the build workflow. Do not stop at compilation and leave installation for a separate request. Honor an explicit request to build without installing.
- If no suitable physical device is connected, use the repository-supported emulator or simulator when available. Report build and installation results separately; a successful build does not establish that installation or on-device interaction testing succeeded.

## 4. Run a context-free independent audit

Only begin the audit after the local quality gate passes.

When independent agents are available, selecting this skill is itself the request for this workflow. Always run the audit loop after the local quality gate passes, whether the skill was selected explicitly or automatically; do not wait for a separate user request to audit.

Then:

1. Start a fresh auditor with no inherited conversation (`fork_turns: "none"` or the platform equivalent).
2. Give it the repository location, the user's requested behavior and acceptance criteria (including earlier user clarifications), the complete current change, applicable repository instructions, and the audit remit.
3. User requirements are the review contract, not implementation rationale. Do not provide the implementing agent's solution reasoning, design decisions, suspected problems, earlier audit findings, or thought process.
4. Require read-only observation: the auditor must not edit files. It must also not run builds, tests, formatters, or linters that the local quality gate already ran. List those commands and their pass results in the prompt, and tell it to review by reading code only. If it thinks a check is missing, it reports that as a finding rather than running it.
5. Require it to inspect `git status` and every modified, staged, and untracked file—not only `git diff HEAD`.
6. Ask for actionable findings ordered by severity with exact file and line references, plus an explicit “audit clear” when none remain.
7. Ask it to assess behavior, regressions, tests, build/configuration, runtime integration, deployment ordering, data correctness, and documentation as relevant to the change.
8. Ask it to identify opportunities to simplify the implementation without changing behavior: unnecessary abstractions, duplication, indirection, special cases, or code that can be made easier to understand. Require it to separate concrete simplifications from correctness findings and avoid preference-only rewrites.

The primary agent owns all fixes. Verify each finding and proposed simplification, apply the ones that materially improve the implementation without expanding scope, and rerun the affected local quality gates. Do not add churn for subjective style preferences.

Then start a **new** context-free auditor against the revised change. Do not reuse the previous auditor or tell the new auditor what earlier audits found. Repeat:

```text
fresh audit -> verify findings -> fix -> local validation -> fresh audit
```

Stop only when a fresh audit reports no actionable findings. Any subsequent edit, including a comment or formatting change, requires another fresh audit of the final state before publishing or handoff. If progress requires new authority, unavailable external state, or a user decision, report that blocker instead of weakening the audit standard.

## 5. Hand off the result

Lead with the completed outcome. Include:

- What behavior changed.
- The important files or artifacts.
- Which formatting, linting, tests, builds, installations, and runtime checks passed.
- That the final fresh independent audit was clear.
- Any genuine residual limitation, unsupported validation, rollout dependency, or historical-data caveat.

Do not make the user reconstruct the result from progress updates. Do not claim completion while required files are untracked, checks are still running, or the latest audit has unresolved findings.
