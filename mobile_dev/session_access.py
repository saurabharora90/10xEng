"""Shared session grants for verified browser accounts and signed provider actors."""


class ForbiddenRequest(Exception):
    """A verified actor lacks write access to the requested session action."""


def require_actor_submission(connection, session, actor):
    """Allow adapter-approved participation unless an explicit account grant restricts it."""
    grant = connection.execute(
        "SELECT g.access FROM identity_bindings b JOIN session_grants g ON g.email=b.email "
        "WHERE b.alias=%s AND g.session=%s",
        (actor, session),
    ).fetchone()
    if grant and grant["access"] != "write":
        raise ForbiddenRequest("Session write access required")


def permissions(connection, account, *, admin=False, actor=None, session=None):
    where = " WHERE s.id=%s" if session is not None else ""
    values = (account or "",) + ((session,) if session is not None else ())
    rows = connection.execute(
        "SELECT s.id,s.owner,g.access FROM session_owners s LEFT JOIN session_grants g "
        "ON g.session=s.id AND g.email=%s" + where,
        values,
    ).fetchall()
    participant_where = " AND p.session=%s" if session is not None else ""
    participants = {
        row["session"]
        for row in connection.execute(
            "SELECT p.session FROM session_participants p LEFT JOIN identity_bindings b "
            "ON b.alias=p.alias WHERE (b.email=%s OR p.alias=%s)" + participant_where,
            (account or "", actor) + ((session,) if session is not None else ()),
        )
    }
    owner = "user:" + account if account else actor
    result = {}
    for row in rows:
        if admin:
            result[row["id"]] = True
        elif row["access"]:
            if row["access"] != "deny":
                result[row["id"]] = row["access"] == "write"
        elif row["owner"] == owner or row["id"] in participants:
            result[row["id"]] = True
    return result


def actor_can_write(connection, session, actor):
    binding = connection.execute(
        "SELECT email FROM identity_bindings WHERE alias=%s", (actor,)
    ).fetchone()
    account = binding["email"] if binding else None
    return permissions(connection, account, actor=actor, session=session).get(session) is True
