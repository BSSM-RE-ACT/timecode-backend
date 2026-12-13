from unittest.mock import patch

from app.api.routes import auth
from app.models.tables import Roster, RosterKind, User


def test_rostered_account_keeps_delegated_super_admin(db):
    email = "delegated@bssm.hs.kr"
    roster = Roster(email=email, name="교직원", kind=RosterKind.staff)
    db.add(roster)
    db.flush()
    db.add(
        User(
            google_subject="delegated-test",
            email=email,
            name="교직원",
            roles=["super_admin"],
            roster_id=roster.id,
        )
    )
    db.flush()
    from sqlalchemy.orm import sessionmaker

    sessions = sessionmaker(bind=db.connection(), join_transaction_mode="create_savepoint")
    with patch.object(auth, "SessionLocal", sessions):
        account = auth.load_account(
            {"email": email, "hd": "bssm.hs.kr", "subject": "delegated-test"}
        )
    assert set(account["roles"]) == {"staff", "super_admin"}
