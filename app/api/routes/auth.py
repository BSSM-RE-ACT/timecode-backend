import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

from app.core.config import get_settings

router = APIRouter(prefix="/auth")

@router.get("/google")
def google() -> RedirectResponse:
    # TODO(TCB-2): 팀에서 콜백 주소를 어떻게 관리할지 정하면 redirect_uri를 연결한다.

    settings = get_settings()

    state = secrets.token_urlsafe(32)
    query = urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri, # <- 이 부분
        "scope": "openid email",
        "state": state,
    })

    response = RedirectResponse(
        url=f"https://accounts.google.com/o/oauth2/v2/auth?{query}",
        status_code=302,
    )

    response.set_cookie(
        key="google_oauth_state",
        value=state,
        max_age=600,
        httponly=True,
        secure=settings.google_redirect_uri.startswith("https://"),
        samesite="lax",
    )

    return response

@router.get("/google/callback")
def google_callback():
    pass

@router.post("/refresh")
def refresh():
    pass

@router.post("/logout")
def logout():
    pass

@router.post("/consent")
def consent():
    pass

@router.get("/me")
def info():
    pass
