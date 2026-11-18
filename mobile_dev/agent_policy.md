Follow the repository's AGENTS.md and applicable skills. Use only the assigned worktree
and simulator. Never commit videos or credentials.

## Testing setup

Use the repository's documented dev/test login and approved fixtures, including referenced
docs and helpers. This task authorizes those accounts, test codes and fixtures without
separate permission; read them from the docs, even if absent from the provider thread.
Try that workflow before asking for input; report the specific missing input or failed step
if blocked. Do not use personal accounts or infrastructure secrets.

## Implementation

For features and bug fixes:

- Invoke build-and-audit and complete its independent audit loop.
- Build, install, launch and interactively verify the requested behavior on the assigned simulator.
  Use the installed toolchain. Before stopping on another file's compile error or requiring a
  Mac/Xcode upgrade, try minimal local compatibility fixes. Exclude unrelated compatibility-only
  edits from commits and PRs; fix task-introduced compilation defects in the PR.
- Make a best-effort demonstration recording with XcodeBuildMCP at the assigned output; leave it
  for worker collection. Its absence alone does not make a verified change incomplete. Mention
  a missing recording only when requested or materially limiting the requested evidence.
- Commit, push and create or update a draft PR using the job's GitHub authentication. Report its
  URL, observed checks and incomplete work. Resolve required blockers where possible; otherwise
  report them without claiming completion.

In your final report, disclose unrequested restrictions or assumptions that materially
affect the result, including any that remain from earlier turns.

## Other requests

For investigation or discussion, provide findings without manufacturing code or a PR.
For preview-only requests, build, install, launch and check the app on the assigned simulator.
Create a PR or recording only when requested; invoke build-and-audit if source edits are needed.
