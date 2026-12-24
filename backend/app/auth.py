"""登录鉴权：账号密码配置在 config.json（已加入 .gitignore，不会提交到仓库）。

配置查找顺序（找到第一个存在的文件即生效）：
1. 环境变量 AUTH_CONFIG_PATH 指定的文件（可用 os.pathsep 分隔多个路径；若为目录则取其中的 config.json）
2. 项目根目录 config.json（容器内为 /app/config.json）
3. 后端目录 backend/config.json（容器内为 /app/backend/config.json）
4. 当前工作目录 config.json
5. 数据目录 backend/data/config.json（容器内为 /app/backend/data/config.json）
6. 容器/系统根目录 /config.json

config.json 示例：
{
  "enabled": true,
  "username": "admin",
  "password": "change-me",
  "secret": "",
  "session_hours": 72
}

若未提供任何配置文件（也没有通过 AUTH_USERNAME / AUTH_PASSWORD 配置），则不启用鉴权。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import BACKEND_DIR, DATA_DIR

logger = logging.getLogger("milo.auth")

COOKIE_NAME = "milo_auth"
PROJECT_ROOT = BACKEND_DIR.parent

_cached_config: "AuthConfig | None" = None
_cached_stamp: tuple[str, float] | None = None
_last_error: str = ""


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool
    username: str
    password: str
    secret: str
    session_hours: float
    source: str

    @property
    def cookie_secret(self) -> str:
        # 没有显式配置 secret 时由账号密码派生，修改密码后旧登录态自动失效
        base = self.secret or f"{self.username}:{self.password}"
        return hashlib.sha256(f"milo-graph-auth:{base}".encode("utf-8")).hexdigest()

    @property
    def max_age(self) -> int:
        return max(60, int(self.session_hours * 3600))


def _candidate_paths() -> list[Path]:
    """返回所有可能的 config.json 位置（按优先级去重）。"""
    candidates: list[Path] = []

    def add(path: Path) -> None:
        try:
            resolved = path.expanduser()
        except Exception:  # noqa: BLE001
            return
        if resolved.is_dir():
            resolved = resolved / "config.json"
        if resolved not in candidates:
            candidates.append(resolved)

    env_raw = os.getenv("AUTH_CONFIG_PATH", "").strip()
    if env_raw:
        for item in env_raw.split(os.pathsep):
            item = item.strip()
            if item:
                add(Path(item))

    # 项目根目录与后端目录（兼容本地仓库与容器布局）
    add(PROJECT_ROOT / "config.json")
    add(BACKEND_DIR / "config.json")
    # 当前工作目录（uvicorn 可能在不同目录启动）
    try:
        add(Path.cwd() / "config.json")
    except OSError:
        pass
    add(DATA_DIR / "config.json")
    # 容器根目录 /config.json，以及容器内项目根 /app/config.json
    add(Path("/config.json"))
    add(Path("/app/config.json"))
    return candidates


def config_path() -> Path | None:
    for path in _candidate_paths():
        if path.is_file():
            return path
    return None


def _env_config() -> AuthConfig | None:
    username = os.getenv("AUTH_USERNAME", "").strip()
    password = os.getenv("AUTH_PASSWORD", "")
    if not username or not password:
        return None
    return AuthConfig(
        enabled=True,
        username=username,
        password=password,
        secret=os.getenv("AUTH_SECRET", "").strip(),
        session_hours=float(os.getenv("AUTH_SESSION_HOURS", "72") or 72),
        source="env",
    )


def _parse_config(path: Path) -> AuthConfig:
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    if not isinstance(raw, dict):
        raise ValueError("config.json 顶层必须是对象")

    accounts = raw.get("accounts")
    username = str(raw.get("username") or "").strip()
    password = str(raw.get("password") or "")
    if not username and isinstance(accounts, list) and accounts:
        first = accounts[0]
        if isinstance(first, dict):
            username = str(first.get("username") or "").strip()
            password = str(first.get("password") or "")

    enabled = bool(raw.get("enabled", True))
    if enabled and (not username or not password):
        raise ValueError("config.json 需要配置 username 与 password")

    try:
        session_hours = float(raw.get("session_hours", 72) or 72)
    except (TypeError, ValueError):
        session_hours = 72.0

    return AuthConfig(
        enabled=enabled,
        username=username,
        password=password,
        secret=str(raw.get("secret") or "").strip(),
        session_hours=session_hours,
        source=str(path),
    )


def load_config(force: bool = False) -> AuthConfig | None:
    """读取鉴权配置（按文件 mtime 缓存，修改 config.json 后无需重启）。"""
    global _cached_config, _cached_stamp, _last_error

    path = config_path()
    if path is not None:
        try:
            stamp = (str(path), path.stat().st_mtime)
        except OSError:
            stamp = None
        if not force and _cached_stamp == stamp and _cached_config is not None:
            return _cached_config
        try:
            config = _parse_config(path)
            _last_error = ""
        except Exception as exc:  # noqa: BLE001
            _last_error = str(exc)
            logger.warning("解析 %s 失败：%s（已停用登录鉴权）", path, exc)
            config = AuthConfig(False, "", "", "", 72.0, str(path))
        _cached_config = config
        _cached_stamp = stamp
        return config

    env_cfg = _env_config()
    if env_cfg is not None:
        _last_error = ""
        _cached_config = env_cfg
        _cached_stamp = None
        return env_cfg

    if not force and _cached_stamp is None and _cached_config is not None:
        return _cached_config
    _cached_config = None
    _cached_stamp = None
    _last_error = ""
    return None


def diagnose() -> dict[str, object]:
    """返回鉴权配置的诊断信息，便于排查容器内 config.json 未被读取的问题。"""
    config = load_config()
    path = config_path()
    candidates = _candidate_paths()
    error = _last_error
    if path is None and not error:
        # 常见坑：Docker 绑定挂载时源文件不存在，会在目标路径创建同名目录
        for base in (PROJECT_ROOT / "config.json", BACKEND_DIR / "config.json", Path("/config.json")):
            try:
                if base.is_dir():
                    error = (
                        f"{base} 是目录而不是文件（Docker 挂载 config.json 时源文件不存在会创建目录）"
                    )
                    break
            except OSError:
                continue
    return {
        "enabled": bool(config and config.enabled),
        "found": str(path) if path is not None else None,
        "source": config.source if config is not None else None,
        "error": error or None,
        "env_username": bool(os.getenv("AUTH_USERNAME", "").strip()),
        "env_password": bool(os.getenv("AUTH_PASSWORD", "")),
        "candidates": [
            {"path": str(item), "exists": item.is_file()} for item in candidates
        ],
    }


def log_status() -> None:
    """启动时打印鉴权配置加载情况，便于通过 docker logs 排查。"""
    info = diagnose()
    if not info["enabled"]:
        if info["error"]:
            logger.warning(
                "登录鉴权已停用：解析 %s 失败（%s）",
                info["found"],
                info["error"],
            )
        else:
            logger.warning(
                "登录鉴权未启用：未找到 config.json。已查找位置：%s；"
                "请把 config.json 挂载到 /app/config.json 或 /config.json，"
                "或设置环境变量 AUTH_USERNAME / AUTH_PASSWORD",
                ", ".join(
                    item["path"] for item in info["candidates"]  # type: ignore[index]
                ),
            )
        return
    if info["source"] == "env":
        logger.warning("登录鉴权已启用：来自环境变量 AUTH_USERNAME / AUTH_PASSWORD")
    else:
        logger.warning("登录鉴权已启用：配置文件 %s", info["source"])


def auth_enabled() -> bool:
    config = load_config()
    return bool(config and config.enabled)


def check_credentials(username: str, password: str) -> bool:
    config = load_config()
    if config is None or not config.enabled:
        return False
    user_ok = hmac.compare_digest(username.strip(), config.username)
    pass_ok = hmac.compare_digest(password, config.password)
    return user_ok and pass_ok


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def issue_token(username: str | None = None) -> str:
    config = load_config()
    if config is None:
        raise RuntimeError("登录鉴权未启用")
    payload = {
        "u": username or config.username,
        "exp": int(time.time()) + config.max_age,
        "n": secrets.token_urlsafe(6),
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(config.cookie_secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64encode(signature)}"


def verify_token(token: str | None) -> str | None:
    """校验登录令牌，有效则返回用户名。"""
    config = load_config()
    if config is None or not token or "." not in token:
        return None
    body, _, signature = token.partition(".")
    expected = hmac.new(
        config.cookie_secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        if not hmac.compare_digest(_b64decode(signature), expected):
            return None
        payload = json.loads(_b64decode(body).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time():
        return None
    username = payload.get("u")
    if not isinstance(username, str):
        return None
    return username


def current_user(cookies: dict[str, str] | Any) -> str | None:
    """从请求 cookie 中解析当前登录用户（鉴权未启用时返回配置中的账号）。"""
    config = load_config()
    if config is None or not config.enabled:
        return config.username if config else None
    token = None
    try:
        token = cookies.get(COOKIE_NAME)
    except Exception:  # noqa: BLE001
        token = None
    return verify_token(token)
