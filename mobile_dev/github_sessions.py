"""Explicit repository, branch and PR assignments; branch names never route sessions."""

from mobile_dev import failures, repository_config


def require(connection, session, repository):
    row = connection.execute(
        "SELECT * FROM github_sessions WHERE session=%s", (session,)
    ).fetchone()
    if not row:
        raise failures.InvariantViolation("Session has no explicit GitHub assignment")
    if row["repository"] != repository:
        raise failures.InvariantViolation("Session GitHub repository conflicts with configuration")
    try:
        repository_config.validate_branch(row["branch"])
    except ValueError:
        raise failures.InvariantViolation(
            "Session has an invalid stored branch assignment"
        ) from None
    return dict(row)


def assignment(db, session, repository):
    with db.read() as connection:
        return require(connection, session, repository)


def associate(connection, session, repository, branch, number=None):
    """Record an explicit assignment or verified first publication, never overwrite one."""
    repository_config.validate_branch(branch)
    if number is not None and (type(number) is not int or number <= 0):
        raise ValueError("Invalid GitHub PR number")
    existing = connection.execute(
        "SELECT * FROM github_sessions WHERE session=%s FOR UPDATE", (session,)
    ).fetchone()
    if existing:
        if (existing["repository"], existing["branch"]) != (repository, branch) or (
            existing["pr"] is not None and number != existing["pr"]
        ):
            raise failures.InvariantViolation("Conflicting GitHub session association")
        connection.execute("UPDATE github_sessions SET pr=%s WHERE session=%s", (number, session))
    else:
        connection.execute(
            "INSERT INTO github_sessions(session,repository,branch,pr) VALUES(%s,%s,%s,%s)",
            (session, repository, branch, number),
        )
    return require(connection, session, repository)


def find(connection, repository, number):
    row = connection.execute(
        "SELECT * FROM github_sessions WHERE repository=%s AND pr=%s", (repository, number)
    ).fetchone()
    return dict(row) if row else None


def resolve(connection, repository, number):
    association = find(connection, repository, number)
    if association is None:
        raise failures.InvariantViolation("GitHub PR has no explicit session association")
    return association


def publication(db, session, repository):
    result = assignment(db, session, repository)
    if result["pr"] is None:
        raise failures.InvariantViolation("Session has no explicit GitHub PR association")
    return result
