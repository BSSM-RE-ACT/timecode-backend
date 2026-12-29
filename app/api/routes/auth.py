import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import timedelta
from ipaddress import ip_address
from typing import Annotated, Literal
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from fastapi import Request as ClientRequest
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, StrictBool
from redis.exceptions import RedisError
from sqlalchemy import delete, func, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.redis import redis_client
from app.models.tables import LoginLog, TokenAudience

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth")
Audience = Literal["app", "admin"]
ADMIN_ROLES = {"admin", "super_admin"}

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
STATE_COOKIE = "google_oauth_state"
ACCESS_COOKIE = "timecode_access"
REFRESH_COOKIE = "timecode_refresh"
CONSENT_COOKIE = "timecode_consent"
LOGIN_LOG_KEEP = timedelta(days=90)
JWT_HEADER = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
ROTATE_SESSION = """
local old = redis.call('GET', KEYS[1])
if not old then return 0 end
if KEYS[1] == KEYS[2] then
    local fingerprint = cjson.decode(old).refresh_hash
    if fingerprint and fingerprint ~= ARGV[3] then return 0 end
else
    redis.call('DEL', KEYS[1])
end
redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
return 1
"""


class LoginError(HTTPException):
    """로그인 화면이 ?error= 로 구분해서 안내하는 실패."""

    def __init__(self, code: str, detail: str):
        super().__init__(status_code=403, detail=detail)
        self.code = code


class ConsentStatus(BaseModel):
    consent_required: bool


class NoTokenEndpointRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_google_redirect_uri(audience: Audience = "app") -> str:
    settings = get_settings()
    return (
        settings.admin_google_redirect_uri if audience == "admin" else settings.google_redirect_uri
    )


def cookie_name(name: str, audience: Audience) -> str:
    return f"admin_{name}" if audience == "admin" else name


def verify_admin_host(request: ClientRequest) -> None:
    settings = get_settings()
    callback = urlsplit(settings.admin_google_redirect_uri)
    origin = urlsplit(settings.admin_origin)
    if (
        not callback.hostname
        or callback.path != "/api/admin/auth/google/callback"
        or (
            settings.env in ("prod", "dev")
            and (
                callback.scheme != "https"
                or (callback.scheme, callback.netloc) != (origin.scheme, origin.netloc)
            )
        )
    ):
        raise HTTPException(503, "관리자 Google 로그인 설정을 확인하세요.")
    if request.url.netloc.lower() != callback.netloc.lower():
        raise HTTPException(403, "관리자 API 호스트가 필요합니다.")


def use_admin_audience(request: ClientRequest) -> None:
    verify_admin_host(request)
    request.state.auth_audience = "admin"


admin_router = APIRouter(prefix="/admin/auth", dependencies=[Depends(use_admin_audience)])


def authentication_audience(request: ClientRequest) -> Audience:
    return getattr(request.state, "auth_audience", "app")


def require_audience_role(account: dict, audience: Audience) -> None:
    if audience == "admin" and ADMIN_ROLES.isdisjoint(account["roles"]):
        raise LoginError("forbidden", "관리자 권한이 필요합니다.")


@router.get("/google")
@admin_router.get("/google")
def google(request: ClientRequest) -> RedirectResponse:
    audience = authentication_audience(request)
    settings = get_settings()
    redirect_uri = get_google_redirect_uri(audience)

    if not settings.google_client_id or not settings.google_client_secret or not redirect_uri:
        raise HTTPException(
            status_code=503,
            detail="Google 로그인 설정이 아직 준비되지 않았습니다.",
        )

    # Strict cookies can be absent on the browser's return from Google.
    state = store_session(
        "oauth", {"previous_keys": browser_session_keys(request, audience)}, 600, audience=audience
    )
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
        key=cookie_name(STATE_COOKIE, audience),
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


def claim_pending_user(db: Session, email: str, subject: str) -> None:
    """첫 로그인 전에 권한만 지정해 둔 사용자(google_subject 없음)를 지금 로그인한 계정에 잇는다."""
    pending = db.execute(
        text(
            "SELECT id, roles FROM users "
            "WHERE google_subject IS NULL AND lower(email) = :email FOR UPDATE"
        ),
        {"email": email},
    ).one_or_none()
    if pending is None:
        return
    # 학교 이메일이 바뀐 사람은 이미 계정이 있다. 새 이메일에 지정한 권한만 옮긴다.
    moved = db.execute(
        text("UPDATE users SET roles = :roles WHERE google_subject = :subject RETURNING id"),
        {"roles": pending.roles, "subject": subject},
    ).one_or_none()
    if moved is None:
        query = "UPDATE users SET google_subject = :subject WHERE id = :id"
        db.execute(text(query), {"subject": subject, "id": pending.id})
    else:
        db.execute(text("DELETE FROM users WHERE id = :id"), {"id": pending.id})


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
    # 루트 관리자(env)는 학교 도메인·명단에 없어도 로그인할 수 있다 (명세 10장)
    if not is_root and (identity.get("hd") != domain or email.rpartition("@")[2] != domain):
        raise LoginError("domain", "학교 교직원 계정만 로그인할 수 있습니다.")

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
                raise LoginError("not_in_roster", "교직원 명단에 등록되지 않았습니다.")

            if sync_profile:
                claim_pending_user(db, email, subject)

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


def session_key(kind: str, token: str | None, audience: Audience = "app") -> str:
    if not token:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    prefix = "auth:admin" if audience == "admin" else "auth"
    return f"{prefix}:{kind}:{digest}"


def storage_key(kind: str, token: str, audience: Audience) -> str:
    # Legacy opaque tokens use their hash as both session id and family id.
    if kind == "refresh" and token.count(".") == 2:
        family, nonce, signature = token.split(".")
        expected = jwt_signature(f"refresh.{audience}.{family}.{nonce}")
        if hmac.compare_digest(signature.encode(), expected.encode()):
            prefix = "auth:admin" if audience == "admin" else "auth"
            return f"{prefix}:refresh:{family}"
    return session_key(kind, token, audience)


def store_session(
    kind: str,
    value: dict,
    seconds: int,
    *,
    audience: Audience = "app",
    replace_key: str | None = None,
    previous_refresh: str | None = None,
) -> str:
    token = secrets.token_urlsafe(32)
    try:
        key = session_key(kind, token, audience)
        expected_hash = ""
        if previous_refresh:
            key = storage_key("refresh", previous_refresh, audience)
            replace_key = key
            family = key.rsplit(":", 1)[1]
            signature = jwt_signature(f"refresh.{audience}.{family}.{token}")
            token = f"{family}.{token}.{signature}"
            expected_hash = hashlib.sha256(previous_refresh.encode()).hexdigest()
        if kind == "refresh":
            value = {**value, "refresh_hash": hashlib.sha256(token.encode()).hexdigest()}
        payload = json.dumps({**value, "aud": audience})
        if replace_key:
            replaced = redis_client.eval(
                ROTATE_SESSION, 2, replace_key, key, payload, seconds, expected_hash
            )
            if not replaced:
                raise HTTPException(status_code=401, detail="로그인 세션이 이미 종료되었습니다.")
        else:
            redis_client.set(key, payload, ex=seconds)
    except RedisError as exc:
        raise HTTPException(
            status_code=503, detail="로그인 세션 저장소를 사용할 수 없습니다."
        ) from exc
    return token


def read_session(kind: str, token: str | None, audience: Audience = "app") -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    key = storage_key(kind, token, audience)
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
    if not isinstance(session, dict) or session.get("aud", "app") != audience:
        raise HTTPException(status_code=401, detail="유효하지 않은 로그인 세션입니다.")
    if (
        kind == "refresh"
        and "refresh_hash" in session
        and not hmac.compare_digest(
            session["refresh_hash"], hashlib.sha256(token.encode()).hexdigest()
        )
    ):
        raise HTTPException(status_code=401, detail="이미 갱신된 세션입니다.")
    return session


def jwt_signature(message: str) -> str:
    secret = get_settings().jwt_secret
    if secret in ("change-me", "change-me-to-a-long-random-string") or len(secret.encode()) < 32:
        raise HTTPException(status_code=503, detail="JWT 서명 키를 설정해야 합니다.")
    return encode_segment(hmac.digest(secret.encode(), message.encode(), "sha256"))


def issue_access(session_id: str, user_id: int, expires: int, audience: Audience = "app") -> str:
    claims = {"sub": str(user_id), "sid": session_id, "aud": audience, "exp": expires}
    payload = encode_segment(json.dumps(claims).encode())
    message = f"{JWT_HEADER}.{payload}"
    return f"{message}.{jwt_signature(message)}"


def read_access(token: str | None, session_id: str | None, audience: Audience = "app") -> dict:
    if not token or not session_id:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    try:
        header, payload, signature = token.split(".")
        expected = jwt_signature(f"{header}.{payload}")
        if header != JWT_HEADER or not hmac.compare_digest(signature.encode(), expected.encode()):
            raise ValueError
        claims = json.loads(decode_segment(payload))
        if (
            claims["aud"] != audience
            or type(claims["exp"]) is not int
            or claims["exp"] <= time.time()
            or claims["sid"] != session_id
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="유효하지 않은 access 토큰입니다.") from exc
    return claims


def session_cookie(
    response: Response, name: str, value: str, seconds: int, audience: Audience
) -> None:
    response.set_cookie(
        cookie_name(name, audience),
        value,
        max_age=seconds,
        httponly=True,
        samesite="strict",
        secure=get_google_redirect_uri(audience).startswith("https://"),
    )


def clear_cookie(
    response: Response, name: str, audience: Audience, *, samesite: str = "strict"
) -> None:
    response.delete_cookie(
        cookie_name(name, audience),
        httponly=True,
        samesite=samesite,
        secure=get_google_redirect_uri(audience).startswith("https://"),
    )


def login_response(
    identity: dict,
    account: dict,
    deadline: int | None = None,
    *,
    audience: Audience = "app",
    replace_key: str | None = None,
    previous_refresh: str | None = None,
    response: Response | None = None,
) -> Response:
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
        audience=audience,
        replace_key=replace_key,
        previous_refresh=previous_refresh,
    )
    # Bind the access token to a hash of the session ID without embedding the refresh secret.
    access_token = issue_access(
        session_key("refresh", session_id, audience), account["id"], now + access_seconds, audience
    )
    if response is None:
        response = JSONResponse(account, headers={"Cache-Control": "no-store"})
    session_cookie(response, ACCESS_COOKIE, access_token, access_seconds, audience)
    session_cookie(response, REFRESH_COOKIE, session_id, remaining, audience)
    return response


def verify_origin(request: ClientRequest, audience: Audience = "app") -> None:
    origin = request.headers.get("origin")
    callback = urlsplit(get_google_redirect_uri(audience))
    api_origin = f"{callback.scheme}://{callback.netloc}"
    settings = get_settings()
    allowed = (
        (settings.admin_origin, api_origin)
        if audience == "admin"
        else (*settings.cors_origins, api_origin)
    )
    if origin and origin not in allowed:
        raise HTTPException(status_code=403, detail="허용되지 않은 요청 출처입니다.")


def browser_session_keys(request: ClientRequest, audience: Audience) -> list[str]:
    return [
        storage_key(kind, token, audience)
        for kind, name in (("refresh", REFRESH_COOKIE), ("consent", CONSENT_COOKIE))
        if (token := request_cookie(request, name, audience))
    ]


def revoke_sessions(keys: list[str]) -> None:
    if keys:
        try:
            redis_client.delete(*keys)
        except RedisError as exc:
            raise HTTPException(
                status_code=503, detail="로그인 세션을 종료할 수 없습니다."
            ) from exc


def request_cookie(request: ClientRequest, name: str, audience: Audience) -> str | None:
    return request.cookies.get(cookie_name(name, audience))


def login_page(audience: Audience, **params: str) -> RedirectResponse:
    """로그인 결과를 보여 줄 화면으로 이동. params가 없으면 로그인된 첫 화면."""
    settings = get_settings()
    origin, path = (
        (settings.admin_origin, "/login")
        if audience == "admin"
        else (settings.web_origin, "/teacher/login")
    )
    url = f"{origin.rstrip('/')}{path}?{urlencode(params)}" if params else f"{origin.rstrip('/')}/"
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def record_login(
    request: ClientRequest, audience: Audience, *, success: bool, user_id: int | None = None
) -> None:
    """로그인 기록 (90일 보관). 기록에 실패해도 로그인은 막지 않는다."""
    try:
        ip = str(ip_address(request.client.host)) if request.client else None
    except ValueError:
        ip = None
    try:
        with SessionLocal.begin() as db:
            db.execute(delete(LoginLog).where(LoginLog.created_at < func.now() - LOGIN_LOG_KEEP))
            db.add(
                LoginLog(
                    user_id=user_id,
                    audience=TokenAudience(audience),
                    ip=ip,
                    user_agent=(request.headers.get("user-agent") or "")[:300] or None,
                    success=success,
                )
            )
    except SQLAlchemyError:
        logger.exception("로그인 기록을 저장하지 못했습니다")


def pop_login_request(request: ClientRequest, state: str | None, audience: Audience) -> list[str]:
    """state를 확인하고, 로그인 시작 때 저장한 이전 세션 키를 돌려준다."""
    cookie_state = request_cookie(request, STATE_COOKIE, audience)
    if not state or not cookie_state:
        raise HTTPException(status_code=400, detail="로그인 확인 정보가 없습니다.")
    if not hmac.compare_digest(state.encode(), cookie_state.encode()):
        raise HTTPException(status_code=400, detail="로그인 확인 정보가 일치하지 않습니다.")
    try:
        raw = redis_client.getdel(session_key("oauth", state, audience))
    except RedisError as exc:
        raise HTTPException(503, "로그인 요청을 확인할 수 없습니다.") from exc
    if raw is None:
        raise HTTPException(400, "로그인 요청이 종료되었습니다.")
    try:
        pending = json.loads(raw)
        previous_keys = pending["previous_keys"]
        prefix = "auth:admin" if audience == "admin" else "auth"
        allowed_key = re.compile(prefix + r":(?:refresh|consent):[0-9a-f]{64}")
        if (
            pending.get("aud", "app") != audience
            or not isinstance(previous_keys, list)
            or len(previous_keys) > 2
            or not all(isinstance(key, str) and allowed_key.fullmatch(key) for key in previous_keys)
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, "로그인 요청을 다시 시작하세요.") from exc
    return previous_keys


@router.get("/google/callback", status_code=302, response_class=RedirectResponse)
@admin_router.get("/google/callback", status_code=302, response_class=RedirectResponse)
def google_callback(
    request: ClientRequest,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Response:
    """브라우저가 Google에서 돌아오는 주소라 결과를 JSON이 아니라 화면 이동으로 알린다.

    성공 → 첫 화면, 동의 필요 → 로그인 화면 ?consent=1, 실패 → 로그인 화면 ?error=<코드>
    """
    audience = authentication_audience(request)
    stale_cookies: tuple[str, ...] = ()
    try:
        previous_keys = pop_login_request(request, state, audience)
        if error or not code:
            raise HTTPException(400, "Google 로그인이 취소되었거나 실패했습니다.")
        identity = google_identity(
            exchange_google_code(code, get_google_redirect_uri(audience)), state
        )
        stale_cookies = (ACCESS_COOKIE, REFRESH_COOKIE, CONSENT_COOKIE)
        revoke_sessions(previous_keys + browser_session_keys(request, audience))
        account = load_account(identity, sync_profile=True)
        require_audience_role(account, audience)
        if account["consent_required"]:
            token = store_session("consent", identity, 600, audience=audience)
            response = login_page(audience, consent="1")
            session_cookie(response, CONSENT_COOKIE, token, 600, audience)
            stale_cookies = (ACCESS_COOKIE, REFRESH_COOKIE)
        else:
            response = login_response(
                identity, account, audience=audience, response=login_page(audience)
            )
            stale_cookies = (CONSENT_COOKIE,)
            record_login(request, audience, success=True, user_id=account["id"])
    except HTTPException as exc:
        response = login_page(audience, error=getattr(exc, "code", "failed"))
        if stale_cookies:
            record_login(request, audience, success=False)

    for name in stale_cookies:
        clear_cookie(response, name, audience)
    clear_cookie(response, STATE_COOKIE, audience, samesite="lax")
    return response


def session_account(session: dict, audience: Audience) -> tuple[dict, dict]:
    identity = session.get("identity")
    if not isinstance(identity, dict) or not isinstance(identity.get("email"), str):
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    account = load_account(identity)
    if account["id"] != session.get("user_id") or account["consent_required"]:
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    require_audience_role(account, audience)
    return identity, account


@router.post("/refresh")
@admin_router.post("/refresh")
def refresh(request: ClientRequest) -> Response:
    audience = authentication_audience(request)
    verify_origin(request, audience)
    token = request_cookie(request, REFRESH_COOKIE, audience)
    session = read_session("refresh", token, audience)
    identity, account = session_account(session, audience)
    return login_response(
        identity,
        account,
        session["deadline"],
        audience=audience,
        previous_refresh=token,
    )


@router.post("/logout")
@admin_router.post("/logout")
def logout(request: ClientRequest) -> JSONResponse:
    audience = authentication_audience(request)
    verify_origin(request, audience)
    keys = browser_session_keys(request, audience)
    state = request_cookie(request, STATE_COOKIE, audience)
    if state:
        keys.append(session_key("oauth", state, audience))
    revoke_sessions(keys)
    response = JSONResponse({"logged_out": True}, headers={"Cache-Control": "no-store"})
    clear_cookie(response, STATE_COOKIE, audience, samesite="lax")
    for name in (ACCESS_COOKIE, REFRESH_COOKIE, CONSENT_COOKIE):
        clear_cookie(response, name, audience)
    return response


@router.get("/consent", responses={401: {"description": "동의 세션이 없거나 만료됨"}})
@admin_router.get("/consent", responses={401: {"description": "동의 세션이 없거나 만료됨"}})
def consent_status(request: ClientRequest, response: Response) -> ConsentStatus:
    audience = authentication_audience(request)
    verify_origin(request, audience)
    identity = read_session("consent", request_cookie(request, CONSENT_COOKIE, audience), audience)
    account = load_account(identity)
    require_audience_role(account, audience)
    response.headers["Cache-Control"] = "no-store"
    return ConsentStatus(consent_required=account["consent_required"])


@router.post("/consent")
@admin_router.post("/consent")
def consent(
    request: ClientRequest,
    accepted: Annotated[StrictBool, Body(embed=True)],
) -> Response:
    audience = authentication_audience(request)
    verify_origin(request, audience)
    if not accepted:
        raise HTTPException(status_code=400, detail="개인정보 수집·이용에 동의해야 합니다.")
    jwt_signature("")
    pending = request_cookie(request, CONSENT_COOKIE, audience)
    identity = read_session("consent", pending, audience)
    require_audience_role(load_account(identity), audience)
    account = load_account(identity, accept_consent=True)
    require_audience_role(account, audience)
    response = login_response(
        identity,
        account,
        audience=audience,
        replace_key=session_key("consent", pending, audience),
    )
    clear_cookie(response, CONSENT_COOKIE, audience)
    record_login(request, audience, success=True, user_id=account["id"])
    return response


def authenticated_account(
    access: str | None, refresh_token: str | None, audience: Audience = "app"
) -> dict:
    session_id = session_key("refresh", refresh_token, audience) if refresh_token else None
    claims = read_access(access, session_id, audience)
    session = read_session("refresh", refresh_token, audience)
    _, account = session_account(session, audience)
    if str(account["id"]) != claims["sub"]:
        raise HTTPException(status_code=401, detail="다시 로그인해야 합니다.")
    return account


@router.get("/me")
@admin_router.get("/me")
def info(request: ClientRequest) -> JSONResponse:
    audience = authentication_audience(request)
    verify_origin(request, audience)
    account = authenticated_account(
        request_cookie(request, ACCESS_COOKIE, audience),
        request_cookie(request, REFRESH_COOKIE, audience),
        audience,
    )
    return JSONResponse(account, headers={"Cache-Control": "no-store"})
