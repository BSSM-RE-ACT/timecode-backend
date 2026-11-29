"""Sentry 초기화. SENTRY_DSN이 없으면(로컬·테스트) 아무것도 하지 않는다."""

import sentry_sdk

from app.core.config import Settings


def init_sentry(settings: Settings) -> bool:
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.env,
        release=settings.release or None,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        # 학생 개인정보 수집 금지 — IP·쿠키·헤더 같은 기본 PII를 보내지 않음
        send_default_pii=False,
    )
    return True
