"""Sign-up, login, logout, and the check that protects the other routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from services import auth_service

COOKIE_NAME = "voyage_session"
LOCAL_HOSTS = {"localhost", "127.0.0.1"}

router = APIRouter(prefix="/api/auth")


class Credentials(BaseModel):
    email: str
    password: str


def current_user(request: Request) -> dict[str, str]:
    """FastAPI dependency: the logged-in user, or 401."""
    user = auth_service.user_for_token(request.cookies.get(COOKIE_NAME))
    if user is None:
        raise HTTPException(status_code=401, detail="Please log in first.")
    return user


CurrentUser = Annotated[dict[str, str], Depends(current_user)]


def _cookie_options(request: Request) -> dict:
    return {
        "httponly": True,  # JavaScript can't read it
        "samesite": "lax",  # other sites can't send POSTs with it
        # HTTPS only, except on your own machine.
        "secure": request.url.hostname not in LOCAL_HOSTS,
    }


def _logged_in(request: Request, response: Response, user: dict, token: str) -> dict:
    # Logging in replaces the old session of this browser.
    auth_service.log_out(request.cookies.get(COOKIE_NAME))
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=auth_service.SESSION_DAYS * 24 * 3600,
        **_cookie_options(request),
    )
    return {"success": True, "user": user}


@router.post("/signup", status_code=201)
def sign_up(credentials: Credentials, request: Request, response: Response):
    user, token = auth_service.sign_up(credentials.email, credentials.password)
    return _logged_in(request, response, user, token)


@router.post("/login")
def log_in(credentials: Credentials, request: Request, response: Response):
    user, token = auth_service.log_in(credentials.email, credentials.password)
    return _logged_in(request, response, user, token)


@router.post("/logout")
def log_out(request: Request, response: Response):
    auth_service.log_out(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME, **_cookie_options(request))
    return {"success": True}


@router.get("/me")
def me(user: CurrentUser):
    return {"success": True, "user": user}
