"""Local admin CLI. Never pass credentials as MCP arguments."""

import argparse
import hmac
import os
from datetime import UTC, datetime, timedelta

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import CurrentUser
from app.models.tables import ApiToken, Roster, User


def editor(db, user_id):
    user = db.get(User, user_id)
    if not user or not user.consented_at or not user.google_subject:
        raise PermissionError
    email = user.email.lower()
    roles = set(user.roles)
    if email in get_settings().root_admins:
        roles.add("super_admin")
    else:
        roster = db.get(Roster, user.roster_id) if user.roster_id else None
        if (
            not email.endswith("@bssm.hs.kr")
            or not roster
            or roster.email.lower() != email
            or not roles & {"admin", "super_admin"}
        ):
            raise PermissionError
    return CurrentUser(user.id, email, user.name, list(roles))


def signed(token):
    key = os.environ.get("MCP_SIGNING_KEY", "").encode()
    if len(key) < 32:
        raise PermissionError
    data = f"import:{token.id}:{token.user_id}:{token.expires_at.astimezone(UTC).isoformat()}"
    return f"{token.id}." + hmac.digest(key, data.encode(), "sha256").hex()


def issue_record(db, user_id):
    editor(db, user_id)
    token = ApiToken(
        user_id=user_id, scope="import", expires_at=datetime.now(UTC) + timedelta(days=30)
    )
    db.add(token)
    db.flush()
    if len(os.environ.get("MCP_SIGNING_KEY", "").encode()) < 32:
        raise RuntimeError("MCP signing key missing")
    return token, signed(token)


def issue(db, user_id):
    return issue_record(db, user_id)[1]


def authenticate(db):
    raw = os.environ.get("MCP_API_TOKEN", "")
    prefix = raw.partition(".")[0]
    if not raw.isascii() or not prefix.isdigit() or len(prefix) > 18:
        raise PermissionError
    token = db.get(ApiToken, int(prefix))
    now = datetime.now(UTC)
    if (
        not token
        or token.scope != "import"
        or token.revoked_at
        or not now < token.expires_at <= now + timedelta(days=30)
        or not hmac.compare_digest(raw, signed(token))
    ):
        raise PermissionError
    actor = editor(db, token.user_id)
    token.last_used_at = now
    db.commit()
    return actor, token.id


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["issue", "revoke"])
    parser.add_argument("id", type=int, help="issue: user ID, revoke: token ID")
    args = parser.parse_args()
    from app.services.maintenance import require_writable

    with SessionLocal.begin() as db:
        require_writable(db)
        if args.action == "issue":
            secret = issue(db, args.id)
        else:
            record = db.get(ApiToken, args.id)
            if not record or record.scope != "import":
                parser.error("Unknown import token")
            record.revoked_at = datetime.now(UTC)
    if args.action == "issue":
        print(secret)
