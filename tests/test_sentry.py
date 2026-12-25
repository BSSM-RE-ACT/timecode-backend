from app.core.config import Settings
from app.core.sentry import init_sentry


def test_sentry_disabled_without_dsn() -> None:
    assert init_sentry(Settings(sentry_dsn="")) is False
