import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Annotated
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import APIRouter, Body, Cookie, HTTPException
from fastapi import Request as ClientRequest
from fastapi.responses import JSONResponse, RedirectResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.redis import redis_client

router = APIRouter(prefix="/auth")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
STATE_COOKIE = "google_oauth_state"
ACCESS_COOKIE = "timecode_access"
REFRESH_COOKIE = "timecode_refresh"
CONSENT_COOKIE = "timecode_consent"
JWT_HEADER = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
ROTATE_SESSION = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end
redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
redis.call('DEL', KEYS[1])
return 1
"""


class NoTokenEndpointRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_google_redirect_uri() -> str:
    return getattr(get_settings(), "google_redirect_uri", "")


@router.get("/google")
def google() -> RedirectResponse:
    settings = get_settings()
    redirect_uri = get_google_redirect_uri()

    if not settings.google_client_id or not settings.google_client_secret or not redirect_uri:
        raise HTTPException(
            status_code=503,
            detail="Google 로그인 설정이 아직 준비되지 않았습니다.",
        )

    state = secrets.token_urlsafe(32)
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": state,
        }
    )

    response = RedirectResponse(
        url=f"{GOOGLE_AUTH_URL}?{query}",
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )
    response.set_cookie(
        key=STATE_COOKIE,
        value=state,
        max_age=600,
        httponly=True,
        secure=redirect_uri.startswith("https://"),
        samesite="lax",
    )
    return response


def exchange_google_code(code: str, redirect_uri: str) -> str:
    settings = get_settings()

    if not settings.google_client_id or not settings.google_client_secret or not redirect_uri:
        raise HTTPException(
            status_code=503,
            detail="Google 로그인 설정이 아직 준비되지 않았습니다.",
        )

    body = urlencode(
        {
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")

    request = Request(
        GOOGLE_TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )

    try:
        with build_opener(NoTokenEndpointRedirect()).open(request, timeout=10) as response:
            tokens = json.load(response)
    except (URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Google 인증 코드를 교환하지 못했습니다.",
        ) from exc

    id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
    if not isinstance(id_token, str) or not id_token:
        raise HTTPException(
            status_code=502,
            detail="Google 응답에 ID 토큰이 없습니다.",
        )

    return id_token


def decode_segment(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def encode_segment(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def google_identity(id_token: str, nonce: str) -> dict:
    # The ID token comes directly from Google's token endpoint over server-side TLS.
    # OIDC permits relying on that channel for token provenance in this flow.
    try:
        _, payload, _ = id_token.split(".")
        claims = json.loads(decode_segment(payload))
    except (UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Google 계정을 확인할 수 없습니다.") from exc

    if not isinstance(claims, dict):
        raise HTTPException(status_code=401, detail="Google 계정을 확인할 수 없습니다.")

    email = claims.get("email")
    subject = claims.get("sub")
    expires = claims.get("exp")
    if (
        claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
        or claims.get("aud") != get_settings().google_client_id
        or type(expires) is not int
        or expires <= time.time()
        or claims.get("nonce") != nonce
        or claims.get("email_verified") is not True
        or not isinstance(subject, str)
        or not subject
        or not isinstance(email, str)
        or email.count("@") != 1
    ):
        raise HTTPException(status_code=401, detail="Google 계정을 확인할 수 없습니다.")

    return {"email": email.strip().lower(), "hd": claims.get("hd"), "subject": subject}


def load_account(
    identity: dict, *, accept_consent: bool = False, sync_profile: bool = False
) -> dict:
    settings = get_settings()
    subject = identity.get("subject")
    if not subject:
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    email = identity["email"]
    is_root = email in settings.root_admins
    domain = settings.allowed_domain.strip().lower()
    if identity.get("hd") != domain or email.rpartition("@")[2] != domain:
        raise HTTPException(status_code=403, detail="학교 교직원 계정만 로그인할 수 있습니다.")

    try:
        with SessionLocal.begin() as db:
            # TCB-2 expects roster and users from the project's database migrations.
            roster = (
                db.execute(
                    text("SELECT id, name, kind FROM rosters WHERE lower(email) = :email"),
                    {"email": email},
                )
                .mappings()
                .one_or_none()
            )
            if not is_root and (roster is None or roster["kind"] not in ("teacher", "staff")):
                raise HTTPException(status_code=403, detail="교직원 명단에 등록되지 않았습니다.")

            if accept_consent:
                db.execute(
                    text("""
                        INSERT INTO users
                            (google_subject, email, name, roster_id, consented_at, roles)
                        VALUES
                            (:subject, :email, :name, :roster_id, CURRENT_TIMESTAMP,
                             ARRAY[]::varchar[])
                        ON CONFLICT (google_subject) DO UPDATE
                        SET email = EXCLUDED.email, name = EXCLUDED.name,
                            roster_id = EXCLUDED.roster_id,
                            consented_at = COALESCE(users.consented_at, EXCLUDED.consented_at)
                        """),
                    {
                        "subject": subject,
                        "email": email,
                        "name": roster["name"] if roster else email,
                        "roster_id": roster["id"] if roster else None,
                    },
                )

            if sync_profile:
                db.execute(
                    text("""
                        UPDATE users SET email = :email, name = :name, roster_id = :roster_id
                        WHERE google_subject = :subject
                        """),
                    {
                        "subject": subject,
                        "email": email,
                        "name": roster["name"] if roster else email,
                        "roster_id": roster["id"] if roster else None,
                    },
                )

            user = (
                db.execute(
                    text(
                        "SELECT id, email, name, roles, consented_at FROM users "
                        "WHERE google_subject = :subject"
                    ),
                    {"subject": subject},
                )
                .mappings()
                .one_or_none()
            )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="이 이메일의 계정 연결을 확인하세요.") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="교직원 계정 정보를 읽을 수 없습니다.") from exc

    if user and user["email"] != email:
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")

    roles = {role for role in (user["roles"] if user else []) if role in ("admin", "super_admin")}
    if roster and roster["kind"] in ("teacher", "staff"):
        roles.add(roster["kind"])
    if is_root:
        roles.add("super_admin")

    return {
        "id": user["id"] if user else None,
        "email": email,
        "name": roster["name"] if roster else user["name"] if user else email,
        "roles": sorted(roles),
        "consent_required": not user or user["consented_at"] is None,
    }


def session_key(kind: str, token: str | None) -> str:
    if not token:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    return f"auth:{kind}:{digest}"


def store_session(kind: str, value: dict, seconds: int, *, replace_key: str | None = None) -> str:
    token = secrets.token_urlsafe(32)
    try:
        key = session_key(kind, token)
        payload = json.dumps(value)
        if replace_key:
            replaced = redis_client.eval(ROTATE_SESSION, 2, replace_key, key, payload, seconds)
            if not replaced:
                raise HTTPException(status_code=401, detail="로그인 세션이 이미 종료되었습니다.")
        else:
            redis_client.set(key, payload, ex=seconds)
    except RedisError as exc:
        raise HTTPException(
            status_code=503, detail="로그인 세션 저장소를 사용할 수 없습니다."
        ) from exc
    return token


def read_session(kind: str, token: str | None) -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    key = session_key(kind, token)
    try:
        raw = redis_client.get(key)
    except RedisError as exc:
        raise HTTPException(
            status_code=503, detail="로그인 세션 저장소를 사용할 수 없습니다."
        ) from exc
    if raw is None:
        raise HTTPException(status_code=401, detail="로그인 세션이 만료되었거나 종료되었습니다.")
    try:
        session = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="유효하지 않은 로그인 세션입니다.") from exc
    if not isinstance(session, dict):
        raise HTTPException(status_code=401, detail="유효하지 않은 로그인 세션입니다.")
    return session


def jwt_signature(message: str) -> str:
    secret = get_settings().jwt_secret
    if secret in ("change-me", "change-me-to-a-long-random-string") or len(secret.encode()) < 32:
        raise HTTPException(status_code=503, detail="JWT 서명 키를 설정해야 합니다.")
    return encode_segment(hmac.digest(secret.encode(), message.encode(), "sha256"))


def issue_access(session_id: str, user_id: int, expires: int) -> str:
    claims = {"sub": str(user_id), "sid": session_id, "aud": "app", "exp": expires}
    payload = encode_segment(json.dumps(claims).encode())
    message = f"{JWT_HEADER}.{payload}"
    return f"{message}.{jwt_signature(message)}"


def read_access(token: str | None, session_id: str | None) -> dict:
    if not token or not session_id:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    try:
        header, payload, signature = token.split(".")
        expected = jwt_signature(f"{header}.{payload}")
        if header != JWT_HEADER or not hmac.compare_digest(signature.encode(), expected.encode()):
            raise ValueError
        claims = json.loads(decode_segment(payload))
        if (
            claims["aud"] != "app"
            or type(claims["exp"]) is not int
            or claims["exp"] <= time.time()
            or claims["sid"] != session_id
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="유효하지 않은 access 토큰입니다.") from exc
    return claims


def session_cookie(response: JSONResponse, name: str, value: str, seconds: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=seconds,
        httponly=True,
        samesite="strict",
        secure=get_google_redirect_uri().startswith("https://"),
    )


def clear_cookie(response: JSONResponse, name: str, *, samesite: str = "strict") -> None:
    response.delete_cookie(
        name,
        httponly=True,
        samesite=samesite,
        secure=get_google_redirect_uri().startswith("https://"),
    )


def login_response(
    identity: dict,
    account: dict,
    deadline: int | None = None,
    *,
    replace_key: str | None = None,
) -> JSONResponse:
    settings = get_settings()
    now = int(time.time())
    deadline = deadline if deadline is not None else now + settings.refresh_token_days * 86400
    remaining = deadline - now
    if remaining <= 0:
        raise HTTPException(status_code=401, detail="로그인 세션이 만료되었습니다.")

    access_seconds = min(settings.access_token_minutes * 60, remaining)
    jwt_signature("")
    session_id = store_session(
        "refresh",
        {"identity": identity, "user_id": account["id"], "deadline": deadline},
        remaining,
        replace_key=replace_key,
    )
    # Bind the access token to a hash of the session ID without embedding the refresh secret.
    access_token = issue_access(
        session_key("refresh", session_id), account["id"], now + access_seconds
    )
    response = JSONResponse(account, headers={"Cache-Control": "no-store"})
    session_cookie(response, ACCESS_COOKIE, access_token, access_seconds)
    session_cookie(response, REFRESH_COOKIE, session_id, remaining)
    return response


def verify_origin(request: ClientRequest) -> None:
    origin = request.headers.get("origin")
    callback = urlsplit(get_google_redirect_uri())
    api_origin = f"{callback.scheme}://{callback.netloc}"
    if origin and origin not in (*get_settings().cors_origins, api_origin):
        raise HTTPException(status_code=403, detail="허용되지 않은 요청 출처입니다.")


def revoke_browser_sessions(refresh_token: str | None, pending: str | None) -> None:
    keys = [
        session_key(kind, value)
        for kind, value in (("refresh", refresh_token), ("consent", pending))
        if value
    ]
    if keys:
        try:
            redis_client.delete(*keys)
        except RedisError as exc:
            raise HTTPException(
                status_code=503, detail="로그인 세션을 종료할 수 없습니다."
            ) from exc


@router.get("/google/callback")
def google_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    cookie_state: Annotated[str | None, Cookie(alias=STATE_COOKIE)] = None,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
    pending: Annotated[str | None, Cookie(alias=CONSENT_COOKIE)] = None,
) -> JSONResponse:
    if not state or not cookie_state:
        raise HTTPException(status_code=400, detail="로그인 확인 정보가 없습니다.")
    if not hmac.compare_digest(state.encode(), cookie_state.encode()):
        raise HTTPException(status_code=400, detail="로그인 확인 정보가 일치하지 않습니다.")

    switched_account = False
    try:
        if error or not code:
            raise HTTPException(
                status_code=400, detail="Google 로그인이 취소되었거나 실패했습니다."
            )
        identity = google_identity(exchange_google_code(code, get_google_redirect_uri()), state)
        account = load_account(identity, sync_profile=True)
        revoke_browser_sessions(refresh_token, pending)
        switched_account = True
        if account["consent_required"]:
            token = store_session("consent", identity, 600)
            response = JSONResponse(
                {"consent_required": True}, headers={"Cache-Control": "no-store"}
            )
            session_cookie(response, CONSENT_COOKIE, token, 600)
        else:
            response = login_response(identity, account)
    except HTTPException as exc:
        response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    if switched_account:
        replaced_cookies = (ACCESS_COOKIE, REFRESH_COOKIE, CONSENT_COOKIE)
        if response.status_code == 200:
            replaced_cookies = (
                (ACCESS_COOKIE, REFRESH_COOKIE)
                if account["consent_required"]
                else (CONSENT_COOKIE,)
            )
        for name in replaced_cookies:
            clear_cookie(response, name)
    clear_cookie(response, STATE_COOKIE, samesite="lax")
    return response


@router.post("/refresh")
def refresh(
    request: ClientRequest,
    token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> JSONResponse:
    verify_origin(request)
    session = read_session("refresh", token)
    account = load_account(session["identity"])
    if account["id"] != session["user_id"] or account["consent_required"]:
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    return login_response(
        session["identity"],
        account,
        session["deadline"],
        replace_key=session_key("refresh", token),
    )


@router.post("/logout")
def logout(
    request: ClientRequest,
    token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
    pending: Annotated[str | None, Cookie(alias=CONSENT_COOKIE)] = None,
) -> JSONResponse:
    verify_origin(request)
    revoke_browser_sessions(token, pending)
    response = JSONResponse({"logged_out": True})
    for name in (ACCESS_COOKIE, REFRESH_COOKIE, CONSENT_COOKIE):
        clear_cookie(response, name)
    return response


@router.post("/consent")
def consent(
    request: ClientRequest,
    accepted: Annotated[bool, Body(embed=True)],
    pending: Annotated[str | None, Cookie(alias=CONSENT_COOKIE)] = None,
) -> JSONResponse:
    verify_origin(request)
    if not accepted:
        raise HTTPException(status_code=400, detail="개인정보 수집·이용에 동의해야 합니다.")
    jwt_signature("")
    identity = read_session("consent", pending)
    account = load_account(identity, accept_consent=True)
    response = login_response(identity, account, replace_key=session_key("consent", pending))
    clear_cookie(response, CONSENT_COOKIE)
    return response


def authenticated_account(access: str | None, refresh_token: str | None) -> dict:
    session_id = session_key("refresh", refresh_token) if refresh_token else None
    claims = read_access(access, session_id)
    session = read_session("refresh", refresh_token)
    identity = session.get("identity")
    if not isinstance(identity, dict) or not isinstance(identity.get("email"), str):
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    account = load_account(identity)
    if (
        account["id"] != session.get("user_id")
        or str(account["id"]) != claims["sub"]
        or account["consent_required"]
    ):
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    return account


@router.get("/me")
def info(
    access: Annotated[str | None, Cookie(alias=ACCESS_COOKIE)] = None,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> JSONResponse:
    account = authenticated_account(access, refresh_token)
    return JSONResponse(account, headers={"Cache-Control": "no-store"})
