"""Supply assignment resources; repository guidance owns build and test procedures."""


def assignment(worktree, device, recording, dependency_cache):
    return (
        f"Assigned worktree: {worktree}\n"
        f"Assigned simulator: {device}\n"
        f"Recording output: {recording}\n"
        f"Dependency download cache: {dependency_cache}\n"
        "Session restrictions: edit source only in the assigned worktree; "
        "do not read infrastructure secrets, "
        "deploy, or merge. External effects: documented dev testing and draft PR publication "
        "for the assigned branch only.\n\n"
    )
