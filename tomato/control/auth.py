"""Dashboard login. Two roles: admin (everything) and judge (its own three small teams)."""
import hashlib
import hmac
import secrets
from dataclasses import dataclass

from fastapi import Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from ..common import settings
from ..common.errors import ApiError

if not settings.SESSION_SECRET:                  # without it anyone could sign their own admin cookie
    raise RuntimeError("SESSION_SECRET is empty. Run: python scripts/make_env.py")
COOKIE, MAX_AGE = "tomato_session", 7 * 86400
_signer = URLSafeTimedSerializer(settings.SESSION_SECRET, salt="dashboard")


@dataclass(frozen=True)
class User:
    role: str
    sid: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def csrf(self) -> str:
        return hmac.new(settings.SESSION_SECRET.encode(), self.sid.encode(), hashlib.sha256).hexdigest()[:32]


def login(role: str, password: str, response: Response) -> User:
    want = {"admin": settings.ADMIN_PASSWORD, "judge": settings.JUDGE_PASSWORD}.get(role, "")
    if not want or not hmac.compare_digest(want.encode(), str(password).encode()):
        raise ApiError(401, "wrong_password", "Wrong role or password.")
    u = User(role, secrets.token_urlsafe(12))
    response.set_cookie(COOKIE, _signer.dumps([u.role, u.sid]), max_age=MAX_AGE, httponly=True, samesite="lax",
                        secure=settings.PUBLIC_URL.startswith("https"))
    return u


async def current(request: Request) -> User:
    """FastAPI dependency: a valid session, and for any change also the CSRF token."""
    try:
        role, sid = _signer.loads(request.cookies.get(COOKIE, ""), max_age=MAX_AGE)
    except (BadSignature, ValueError, TypeError):
        raise ApiError(401, "login_required", "Please log in.") from None
    u = User(role, sid)
    if request.method not in ("GET", "HEAD") and not hmac.compare_digest(request.headers.get("x-csrf", "").encode(), u.csrf.encode()):
        raise ApiError(403, "bad_csrf_token", "This page is out of date. Reload it and try again.")
    return u


def admin_only(u: User) -> None:
    if not u.is_admin:
        raise ApiError(403, "admin_only", "Only an admin can change this.")
