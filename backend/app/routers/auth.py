"""登录 / 退出 / 登录状态查询接口。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from .. import auth as auth_service

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=500)


def _cookie_secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


@router.get("/status")
def auth_status(request: Request) -> dict[str, object]:
    config = auth_service.load_config()
    enabled = bool(config and config.enabled)
    user = auth_service.current_user(request.cookies)
    info = auth_service.diagnose()
    return {
        "enabled": enabled,
        "authenticated": bool(user) or not enabled,
        "username": user or (config.username if config and enabled else ""),
        "configPath": info["found"],
        "configSource": info["source"],
        "configError": info["error"],
        "configCandidates": info["candidates"],
    }


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, object]:
    config = auth_service.load_config()
    if config is None or not config.enabled:
        return {"enabled": False, "authenticated": True, "username": config.username if config else ""}
    if not auth_service.check_credentials(payload.username, payload.password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号或密码错误")
    token = auth_service.issue_token(config.username)
    response.set_cookie(
        key=auth_service.COOKIE_NAME,
        value=token,
        max_age=config.max_age,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        path="/",
    )
    return {"enabled": True, "authenticated": True, "username": config.username}


@router.post("/logout")
def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(key=auth_service.COOKIE_NAME, path="/")
    return {"ok": True}
