"""QQ 官方机器人通道（WebSocket 模式，支持单聊与群聊 @）。

配置写在 config.json 的 qq 段（与登录鉴权共用同一个 config.json）：

{
  "enabled": true,
  "username": "admin",
  "password": "change-me",
  "qq": {
    "enabled": true,
    "app_id": "你的 AppID",
    "app_secret": "你的 AppSecret",
    "sandbox": true,
    "intents": 33554432
  }
}

也兼容旧写法：顶层 qq_appid / qq_app_secret / qq_sandbox / qq_intents，
以及环境变量 QQ_APPID / QQ_SECRET / QQ_SANDBOX / QQ_INTENTS / QQ_ENABLED。
配置按文件 mtime 缓存，修改 config.json 后无需重启（最多 15 秒内生效）。

说明：
- 走 WebSocket 出站连接，不需要公网域名 / HTTPS 回调地址。
- intents 默认 1<<25 (GROUP_AND_C2C_EVENT)，包含单聊 C2C 与群聊 @ 事件。
- 每个 QQ 用户 / 群聊映射到本项目一个固定会话（ChatSession.external_key），
  直接复用 stream_session_reply 的完整链路，知识图谱、工作区、记忆都会自动记录。
- QQ 官方支持 Markdown 消息（msg_type=2），默认优先以 Markdown 发送；
  若接口拒绝（例如机器人没有 Markdown 权限），会自动回退为纯文本（msg_type=0），
  可用 config.json 里 qq.markdown = false 强制使用纯文本。
- 回复里的图片（Markdown 图片语法或指向工作区图片文件的链接）会先上传到 QQ 富媒体，
  再以富媒体消息（msg_type=7）发送；上传或发送失败时自动退化为文字链接。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import websockets
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import auth as auth_service
from ..agent_runtime import AgentConfigError, build_model
from ..config import settings
from ..db import SessionLocal
from ..models import ChatSession, Message, utcnow
from ..routers.sessions import resolve_source
from .. import workspace as workspace_service
from ..streaming import stream_session_reply
from ..workspace import ensure_workspace

logger = logging.getLogger("milo.qq")

DEFAULT_INTENTS = 1 << 25  # GROUP_AND_C2C_EVENT（单聊 + 群聊 @）
DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_BASE_PROD = "https://api.sgroup.qq.com"
API_BASE_SANDBOX = "https://sandbox.api.sgroup.qq.com"

_reply_text_limit = 1500
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif")
_MIME_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "image/avif": ".avif",
}
_REPLY_LINK_RE = re.compile(
    r"(!?)\[([^\]]*)\]\(\s*(?:<([^>\n]+)>|([^()\s]+(?:\([^()]*\)[^()\s]*)*))"
    r"(?:\s+[\"'][^\"'\n]*[\"'])?\s*\)"
)


@dataclass(frozen=True)
class QQSettings:
    enabled: bool
    app_id: str
    app_secret: str
    sandbox: bool
    intents: int
    api_base: str
    token_url: str
    markdown: bool = True

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.app_id and self.app_secret)

    @property
    def masked_app_id(self) -> str:
        if not self.app_id:
            return ""
        if len(self.app_id) <= 8:
            return self.app_id
        return f"{self.app_id[:4]}****{self.app_id[-4:]}"


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    return default


def _load_raw_config() -> tuple[dict[str, Any], str | None, float | None]:
    path = auth_service.config_path()
    if path is None:
        return {}, None, None
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 QQ 配置失败（%s）：%s", path, exc)
        return {}, str(path), stamp
    if not isinstance(raw, dict):
        return {}, str(path), stamp
    return raw, str(path), stamp


def _parse_qq_settings(raw: dict[str, Any]) -> QQSettings:
    section = raw.get("qq")
    qq = section if isinstance(section, dict) else {}

    def pick(*keys: str, default: Any = "") -> Any:
        for key in keys:
            if key in qq and qq[key] not in (None, ""):
                return qq[key]
        for key in keys:
            if key in raw and raw[key] not in (None, ""):
                return raw[key]
        return default

    app_id = str(
        pick("app_id", "appid", "AppID", "appId", default="") or settings.qq_appid or ""
    ).strip()
    app_secret = str(
        pick("app_secret", "secret", "AppSecret", "appSecret", default="")
        or settings.qq_secret
        or ""
    ).strip()

    raw_enabled = pick("enabled", default=None)
    if raw_enabled is None:
        enabled = bool(app_id and app_secret) or settings.qq_enabled
    else:
        enabled = _as_bool(raw_enabled, True)

    sandbox = _as_bool(pick("sandbox", default=None), settings.qq_sandbox)
    try:
        intents = int(pick("intents", default=DEFAULT_INTENTS) or DEFAULT_INTENTS)
    except (TypeError, ValueError):
        intents = DEFAULT_INTENTS

    api_base = str(pick("api_base", default="") or "").strip().rstrip("/")
    if not api_base:
        api_base = API_BASE_SANDBOX if sandbox else API_BASE_PROD
    token_url = str(pick("token_url", default="") or DEFAULT_TOKEN_URL).strip()
    markdown = _as_bool(pick("markdown", default=None), settings.qq_markdown)

    return QQSettings(
        enabled=enabled,
        app_id=app_id,
        app_secret=app_secret,
        sandbox=sandbox,
        intents=intents if intents > 0 else DEFAULT_INTENTS,
        api_base=api_base,
        token_url=token_url,
        markdown=markdown,
    )


def load_qq_settings() -> QQSettings:
    raw, _, _ = _load_raw_config()
    return _parse_qq_settings(raw)


def log_status() -> None:
    """启动时打印 QQ 配置状态（只打印一次，便于 docker logs 排查）。"""
    cfg = load_qq_settings()
    if cfg.ready:
        logger.warning(
            "QQ 机器人已配置：AppID=%s（%s），intents=%s；将以 WebSocket 模式连接",
            cfg.masked_app_id,
            "沙箱环境" if cfg.sandbox else "正式环境",
            cfg.intents,
        )
    elif cfg.enabled:
        logger.warning(
            "QQ 机器人未启用：请在 config.json 的 qq 段填写 app_id 与 app_secret"
        )
    else:
        logger.info("QQ 机器人未启用（qq.enabled = false）")


# ---------------------------------------------------------------------------
# 消息文本处理
# ---------------------------------------------------------------------------


_MENTION_RE = re.compile(r"<@!?[^>]+>")


def _clean_prompt(content: str) -> str:
    text = _MENTION_RE.sub(" ", content or "")
    text = text.replace("\u00a0", " ")
    return text.strip()


_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_TABLE_MAX_WIDTH = 46


def _split_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    row = row.replace("\\|", "\u0000")
    return [cell.replace("\u0000", "|").strip() for cell in row.split("|")]


def _parse_alignments(line: str, count: int) -> list[str]:
    alignments: list[str] = []
    for cell in _split_row(line)[:count]:
        cell = cell.strip()
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            alignments.append("center")
        elif right:
            alignments.append("right")
        else:
            alignments.append("left")
    while len(alignments) < count:
        alignments.append("left")
    return alignments


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _truncate_to_width(text: str, width: int) -> str:
    if _display_width(text) <= width:
        return text
    if width <= 1:
        return "…"[:width]
    out = ""
    used = 0
    for ch in text:
        w = _display_width(ch)
        if used + w > width - 1:
            break
        out += ch
        used += w
    return out + "…"


def _fit_column_widths(widths: list[int], limit: int = _TABLE_MAX_WIDTH) -> list[int]:
    """在总宽度受限的前提下压缩最宽的列，避免手机端表格被截断。"""
    widths = list(widths)
    if not widths:
        return widths
    separators = 3 * (len(widths) - 1)
    min_width = 4
    while sum(widths) + separators > limit:
        widest = max(range(len(widths)), key=lambda idx: widths[idx])
        if widths[widest] <= min_width:
            break
        over = sum(widths) + separators - limit
        widths[widest] = max(min_width, widths[widest] - max(1, min(over, widths[widest] - min_width)))
    return widths


def _plain_cell(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\[([^\]]*)\]\(([^)\s]+)[^)]*\)",
        lambda m: (m.group(1) if not m.group(1) or m.group(1) == m.group(2) else f"{m.group(1)} ({m.group(2)})"),
        text,
    )
    text = _strip_inline(text)
    return re.sub(r"\s+", " ", text).strip()


def _pad_cell(text: str, width: int, align: str) -> str:
    text = _truncate_to_width(text, width)
    padding = max(0, width - _display_width(text))
    if align == "right":
        return " " * padding + text
    if align == "center":
        left = padding // 2
        return " " * left + text + " " * (padding - left)
    return text + " " * padding


def _render_table_block(headers: list[str], rows: list[list[str]], aligns: list[str]) -> list[str]:
    """把表格渲染成等宽对齐的文本行（放在代码块里由 QQ 原样展示）。"""
    columns = len(headers)
    plain_headers = [_plain_cell(cell) for cell in headers]
    plain_rows = []
    for row in rows:
        cells = [_plain_cell(cell) for cell in row]
        cells = (cells + [""] * columns)[:columns]
        plain_rows.append(cells)
    widths = [
        max([_display_width(plain_headers[col])] + [_display_width(r[col]) for r in plain_rows])
        for col in range(columns)
    ]
    widths = [max(3, w) for w in widths]
    widths = _fit_column_widths(widths)

    def join_cells(cells: list[str]) -> str:
        return " | ".join(_pad_cell(cells[col], widths[col], aligns[col]) for col in range(columns)).rstrip()

    lines = [join_cells(plain_headers)]
    lines.append("-+-".join("-" * widths[col] for col in range(columns)))
    lines.extend(join_cells(cells) for cells in plain_rows)
    return lines


def _flatten_tables(lines: list[str], *, as_code_block: bool = False) -> list[str]:
    """QQ 不支持 Markdown 表格，这里渲染成等宽对齐的文本（默认包进代码块）。"""
    out: list[str] = []
    i = 0
    total = len(lines)
    in_code = False
    while i < total:
        line = lines[i]
        if line.strip().startswith("```"):
            in_code = not in_code
            out.append(line)
            i += 1
            continue
        nxt = lines[i + 1] if i + 1 < total else ""
        if (
            not in_code
            and "|" in line
            and nxt
            and _TABLE_SEP_RE.match(nxt)
        ):
            headers = _split_row(line)
            rows: list[list[str]] = []
            i += 2
            while i < total and "|" in lines[i] and lines[i].strip():
                cells = _split_row(lines[i])
                if any(cells):
                    rows.append(cells)
                i += 1
            if not headers or not any(headers):
                continue
            aligns = _parse_alignments(nxt, len(headers))
            block = _render_table_block(headers, rows, aligns)
            if as_code_block:
                out.append("```text")
                out.extend(block)
                out.append("```")
            else:
                out.extend(block)
            continue
        out.append(line)
        i += 1
    return out


def _strip_inline(line: str) -> str:
    line = re.sub(r"<br\s*/?>", "\n", line, flags=re.IGNORECASE)
    line = re.sub(r"<[^>]+>", "", line)
    line = line.replace("~~", "").replace("**", "").replace("__", "").replace("`", "")
    line = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", line)
    line = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", line)
    return line


def markdown_to_plain(text: str) -> str:
    """把 Markdown 转换成可读的纯文本（用于 msg_type=0 的回退路径）。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)",
        lambda m: f"{m.group(1)} {m.group(2)}".strip(),
        text,
    )
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)",
        lambda m: m.group(1) if m.group(1) == m.group(2) else f"{m.group(1)} {m.group(2)}",
        text,
    )

    lines: list[str] = []
    in_code = False
    for line in _flatten_tables(text.split("\n"), as_code_block=False):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            lines.append(line.rstrip())
            continue
        if re.match(r"^\s*([-*_]\s*){3,}$", line):
            continue
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        line = re.sub(r"^\s*>\s?", "", line)
        line = _strip_inline(line)
        lines.append(line.rstrip())

    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def sanitize_qq_markdown(text: str) -> str:
    """整理成 QQ Markdown 消息（msg_type=2）可渲染的内容。

    QQ 的 Markdown 是子集语法：不渲染 Markdown 表格，这里把表格渲染成等宽对齐的
    文本并包进代码块（QQ 会原样展示代码块，不会像表格那样退化成原始竖线），
    同时把 ``__加粗__`` 归一化为 ``**加粗**``、外链图片转成普通链接。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)",
        lambda m: f"[{m.group(1) or '图片'}]({m.group(2)})",
        text,
    )
    out: list[str] = []
    in_code = False
    for line in _flatten_tables(text.split("\n"), as_code_block=True):
        if line.strip().startswith("```"):
            in_code = not in_code
            out.append(line.rstrip())
            continue
        if in_code:
            out.append(line.rstrip())
            continue
        line = re.sub(r"<br\s*/?>", "\n", line, flags=re.IGNORECASE)
        line = line.replace("__", "**")
        out.append(line.rstrip())
    result = "\n".join(out)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def split_text(text: str, limit: int = _reply_text_limit) -> list[str]:
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text.strip()
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit * 0.4:
            cut = remaining.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        chunk = remaining[:cut].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def split_markdown(text: str, limit: int = _reply_text_limit) -> list[str]:
    """按长度分片，同时保证代码块（含表格）不会在分片处断裂。"""
    chunks = split_text(text, limit)
    if len(chunks) <= 1:
        return chunks
    result: list[str] = []
    carry: str | None = None
    for chunk in chunks:
        lines = chunk.split("\n")
        if carry is not None:
            lines.insert(0, carry)
            carry = None
        marker: str | None = None
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("```"):
                if marker is None:
                    marker = stripped
                else:
                    marker = None
        if marker is not None:
            lines.append("```")
            carry = marker
        result.append("\n".join(lines))
    return result


def _workspace_image_target(url: str) -> tuple[str, str] | None:
    """从工作区相关地址里解析出 (workspace_id, 相对路径)。

    支持：
    - /api/workspaces/{ws}/raw?path=a/b.png（与 /site/a/b.png）
    - /workspace?ws={ws}&file=a/b.png（预览页地址）
    - /raw?path=a/b.png、/site/a/b.png（不带工作区前缀，由调用方补当前会话）
    绝对地址与相对地址都能识别。
    """
    value = (url or "").strip()
    if not value:
        return None
    parts = urlsplit(value)
    path = parts.path or ""
    query = parse_qs(parts.query)

    match = re.match(r"^/api/workspaces/([^/]+)/(raw|site)(?:/(.*))?$", path)
    if match:
        ws = unquote(match.group(1))
        if match.group(2) == "raw":
            candidate = (query.get("path") or query.get("file") or [""])[0]
        else:
            candidate = match.group(3) or ""
        rel = unquote(candidate).lstrip("/")
        return (ws, rel) if rel else None

    if path in ("/workspace", "/workspace/", "/workspace.html"):
        ws = (query.get("ws") or [""])[0]
        candidate = (query.get("file") or [""])[0]
        rel = unquote(candidate).lstrip("/")
        return (unquote(ws), rel) if rel else None

    if path in ("/raw", "/raw/"):
        candidate = (query.get("path") or query.get("file") or [""])[0]
        rel = unquote(candidate).lstrip("/")
        return ("", rel) if rel else None

    if path.startswith("/site/"):
        rel = unquote(path[len("/site/") :]).lstrip("/")
        return ("", rel) if rel else None

    return None


def _looks_like_image_url(url: str) -> bool:
    """判断链接是否指向图片文件（用于把工作区图片链接改成图片消息）。"""
    value = (url or "").strip()
    if not value:
        return False
    lower = value.lower()
    if lower.startswith("data:image/"):
        return True
    if lower.startswith("data:"):
        return False
    target = _workspace_image_target(value)
    if target is not None:
        return target[1].lower().endswith(_IMAGE_SUFFIXES)
    parts = urlsplit(value)
    pathname_lower = unquote(parts.path or "").lower()
    return pathname_lower.endswith(_IMAGE_SUFFIXES)


def split_reply_parts(text: str) -> list[tuple[str, Any]]:
    """把回复拆成文本段与图片段（图片段为 (alt, url)）。"""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    parts: list[tuple[str, Any]] = []
    buffer: list[str] = []
    pos = 0

    def flush() -> None:
        chunk = "".join(buffer)
        buffer.clear()
        if chunk.strip():
            parts.append(("text", chunk))

    for match in _REPLY_LINK_RE.finditer(normalized):
        url = (match.group(3) or match.group(4) or "").strip()
        if not url:
            continue
        if match.group(1) != "!" and not _looks_like_image_url(url):
            continue
        buffer.append(normalized[pos : match.start()])
        flush()
        parts.append(("image", (match.group(2).strip(), url)))
        pos = match.end()
    buffer.append(normalized[pos:])
    flush()
    return parts


def _parse_sse(chunk: str) -> dict[str, Any] | None:
    for line in chunk.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        try:
            data = json.loads(payload)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict):
            return data
    return None


# ---------------------------------------------------------------------------
# QQ 官方机器人客户端
# ---------------------------------------------------------------------------


class QQBotClient:
    def __init__(self, cfg: QQSettings, stop_event: asyncio.Event):
        self.cfg = cfg
        self.stop_event = stop_event
        self._token = ""
        self._token_expires = 0.0
        # Markdown 消息是否可用；接口报错（无权限/不支持）后本次连接内不再尝试
        self._markdown_ok = bool(cfg.markdown)
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )
        self._session_id: str | None = None
        self._last_seq: int | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._reply_sem = asyncio.Semaphore(3)

    # ---- 生命周期 ----

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._http.aclose()

    async def run_until_stop(self) -> None:
        backoff = 3.0
        while not self.stop_event.is_set():
            try:
                await self._run_socket()
                backoff = 3.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self.stop_event.is_set():
                    break
                logger.warning("QQ 机器人连接中断：%s（%.0f 秒后重连）", exc, backoff)
            if self.stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60.0)

    # ---- 鉴权与 HTTP ----

    async def _fetch_token(self, force: bool = False) -> str:
        async with self._token_lock:
            now = time.time()
            if not force and self._token and now < self._token_expires - 60:
                return self._token

            urls = [self.cfg.token_url]
            fallback = f"{API_BASE_PROD}/app/getAppAccessToken"
            if fallback not in urls:
                urls.append(fallback)

            last_error = ""
            for url in urls:
                try:
                    resp = await self._http.post(
                        url,
                        json={
                            "appId": self.cfg.app_id,
                            "clientSecret": self.cfg.app_secret,
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{url} 请求失败：{exc}"
                    continue
                if resp.status_code >= 400:
                    last_error = f"{url} -> HTTP {resp.status_code}: {resp.text[:200]}"
                    continue
                try:
                    data = resp.json()
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{url} 返回非 JSON：{exc}"
                    continue
                token = str(data.get("access_token") or "")
                if not token:
                    last_error = f"{url} 未返回 access_token：{str(data)[:200]}"
                    continue
                try:
                    expires_in = int(data.get("expires_in") or 7200)
                except (TypeError, ValueError):
                    expires_in = 7200
                self._token = token
                self._token_expires = time.time() + max(60, expires_in)
                return token

            raise RuntimeError(f"获取 QQ access_token 失败：{last_error}")

    async def _api(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(2):
            token = await self._fetch_token(force=attempt > 0)
            headers = {
                "Authorization": f"QQBot {token}",
                "X-Union-Appid": self.cfg.app_id,
            }
            resp = await self._http.request(
                method,
                f"{self.cfg.api_base}{path}",
                json=payload,
                headers=headers,
            )
            if resp.status_code == 401 and attempt == 0:
                continue
            if resp.status_code >= 400:
                last_error = RuntimeError(
                    f"QQ API {method} {path} -> HTTP {resp.status_code}: {resp.text[:300]}"
                )
                # 被动回复过期等业务错误不重试 token，直接抛出
                raise last_error
            if not resp.content:
                return {}
            try:
                return resp.json()
            except Exception:  # noqa: BLE001
                return {}
        if last_error is not None:
            raise last_error
        raise RuntimeError("QQ API 请求失败")

    async def _gateway_url(self) -> str:
        data = await self._api("GET", "/gateway")
        url = str(data.get("url") or "").strip()
        if not url:
            raise RuntimeError(f"QQ /gateway 未返回有效地址：{data}")
        return url

    # ---- WebSocket ----

    async def _run_socket(self) -> None:
        token = await self._fetch_token()
        gateway = await self._gateway_url()
        logger.info("QQ 机器人正在连接网关：%s", gateway)
        async with websockets.connect(
            gateway,
            ping_interval=None,
            ping_timeout=None,
            max_size=8 * 1024 * 1024,
            close_timeout=5,
        ) as ws:
            raw_hello = await asyncio.wait_for(ws.recv(), timeout=20)
            hello = json.loads(raw_hello)
            if hello.get("op") != 10:
                raise RuntimeError(f"QQ 网关握手异常：{hello}")
            interval_ms = (hello.get("d") or {}).get("heartbeat_interval") or 30000
            interval = max(5.0, float(interval_ms) / 1000.0)

            heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws, interval))
            try:
                if self._session_id and self._last_seq is not None:
                    await ws.send(
                        json.dumps(
                            {
                                "op": 6,
                                "d": {
                                    "token": f"QQBot {token}",
                                    "session_id": self._session_id,
                                    "seq": self._last_seq,
                                },
                            }
                        )
                    )
                else:
                    await ws.send(
                        json.dumps(
                            {
                                "op": 2,
                                "d": {
                                    "token": f"QQBot {token}",
                                    "intents": self.cfg.intents,
                                    "shard": [0, 1],
                                    "properties": {
                                        "$os": "linux",
                                        "$browser": "milo-graph",
                                        "$device": "milo-graph",
                                    },
                                },
                            }
                        )
                    )

                async for raw in ws:
                    if self.stop_event.is_set():
                        break
                    try:
                        event = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    if not isinstance(event, dict):
                        continue
                    seq = event.get("s")
                    if isinstance(seq, int):
                        self._last_seq = seq
                    op = event.get("op")
                    if op == 0:
                        event_type = str(event.get("t") or "")
                        data = event.get("d") or {}
                        if event_type == "READY":
                            self._session_id = str(data.get("session_id") or "") or None
                            user = data.get("user") or {}
                            logger.warning(
                                "QQ 机器人已上线：%s（会话 %s）",
                                user.get("username") or self.cfg.masked_app_id,
                                self._session_id or "-",
                            )
                        elif event_type == "RESUMED":
                            logger.info("QQ 机器人已恢复会话")
                        else:
                            self._dispatch(event_type, data)
                    elif op == 1:
                        await self._send_heartbeat(ws)
                    elif op == 7:
                        logger.info("QQ 网关要求重连")
                        break
                    elif op == 9:
                        logger.warning("QQ 会话失效，将重新鉴权连接")
                        self._session_id = None
                        self._last_seq = None
                        break
            finally:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)

    async def _heartbeat_loop(self, ws: Any, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await self._send_heartbeat(ws)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("QQ 心跳发送失败：%s", exc)

    async def _send_heartbeat(self, ws: Any) -> None:
        payload: dict[str, Any] = {"op": 1, "d": self._last_seq}
        await ws.send(json.dumps(payload))

    # ---- 事件处理 ----

    def _dedupe(self, msg_id: str) -> bool:
        if not msg_id:
            return True
        if msg_id in self._seen:
            return False
        self._seen[msg_id] = None
        while len(self._seen) > 500:
            self._seen.popitem(last=False)
        return True

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.error("QQ 消息处理失败：%s", exc, exc_info=exc)

        task.add_done_callback(_done)

    def _dispatch(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == "C2C_MESSAGE_CREATE":
            msg_id = str(data.get("id") or "")
            if self._dedupe(msg_id):
                self._spawn(self._handle_message("c2c", data))
            return
        if event_type == "GROUP_AT_MESSAGE_CREATE":
            msg_id = str(data.get("id") or "")
            if self._dedupe(msg_id):
                self._spawn(self._handle_message("group", data))
            return
        if event_type in {"AT_MESSAGE_CREATE", "DIRECT_MESSAGE_CREATE"}:
            logger.info("收到未支持的频道消息事件 %s，已忽略", event_type)
            return
        logger.debug("收到 QQ 事件 %s", event_type)

    async def _handle_message(self, kind: str, data: dict[str, Any]) -> None:
        author = data.get("author") or {}
        msg_id = str(data.get("id") or "")
        content = _clean_prompt(str(data.get("content") or ""))
        if not content:
            return

        if kind == "c2c":
            openid = str(
                author.get("user_openid")
                or author.get("id")
                or data.get("user_openid")
                or ""
            )
            if not openid:
                logger.warning("QQ 单聊消息缺少 user_openid，已忽略")
                return
            external_key = f"qq:c2c:{openid}"
            endpoint = f"/v2/users/{openid}/messages"
            name = str(author.get("username") or author.get("nick") or "").strip()
            title = f"QQ 单聊 · {name or openid[-8:]}"
        else:
            group_openid = str(data.get("group_openid") or "")
            if not group_openid:
                logger.warning("QQ 群聊消息缺少 group_openid，已忽略")
                return
            external_key = f"qq:group:{group_openid}"
            endpoint = f"/v2/groups/{group_openid}/messages"
            title = f"QQ 群聊 · {group_openid[-8:]}"

        async with self._reply_sem:
            session_id: str | None = None
            try:
                reply, session_id = await self._run_conversation(
                    external_key=external_key,
                    title=title,
                    prompt=content,
                    channel="qq_c2c" if kind == "c2c" else "qq_group",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("QQ 消息处理异常")
                reply = f"抱歉，处理消息时出错了：{exc}"
            if reply:
                try:
                    await self._send_reply(
                        endpoint, msg_id, reply, workspace_id=session_id
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error("QQ 回复发送失败：%s", exc)

    def _get_or_create_session(self, external_key: str, title: str, channel: str) -> str:
        with SessionLocal() as db:
            session = db.scalars(
                select(ChatSession).where(ChatSession.external_key == external_key)
            ).first()
            if session is not None:
                if session.channel != channel:
                    session.channel = channel
                    db.commit()
                return session.id
            session = ChatSession(
                title=title[:200] or "QQ 会话", external_key=external_key, channel=channel
            )
            db.add(session)
            try:
                db.flush()
                ensure_workspace(session.id)
                db.commit()
            except IntegrityError:
                db.rollback()
                existing = db.scalars(
                    select(ChatSession).where(ChatSession.external_key == external_key)
                ).first()
                if existing is not None:
                    return existing.id
                raise
            return session.id

    async def _run_conversation(
        self, *, external_key: str, title: str, prompt: str, channel: str = "qq_c2c"
    ) -> tuple[str, str | None]:
        session_id = self._get_or_create_session(external_key, title, channel)

        with SessionLocal() as db:
            session = db.get(ChatSession, session_id)
            if session is None:
                return "会话不存在，请稍后再试。", None
            source = resolve_source(db, session)
            if source is None:
                return (
                    "还没有可用的 API 源，请先在 Milo Graph 的设置页面添加并启用一个。",
                    session_id,
                )

            model_id = session.model or source.default_model
            try:
                model = build_model(
                    model_id=model_id,
                    api_type=source.api_type,
                    base_url=source.base_url,
                )
            except AgentConfigError as exc:
                return f"模型配置有误：{exc}", session_id

            api_key = source.api_key
            system_prompt = session.system_prompt
            history = [
                (message.role, message.content)
                for message in db.scalars(
                    select(Message)
                    .where(Message.session_id == session.id)
                    .order_by(Message.id)
                ).all()
            ]

            user_message = Message(
                session_id=session.id, role="user", content=prompt
            )
            db.add(user_message)
            if session.title == "新会话":
                session.title = prompt.splitlines()[0][:30] or "新会话"
            db.flush()
            user_message_id = user_message.id
            session.updated_at = utcnow()
            db.commit()

        collected = ""
        done_content = ""
        error_message = ""
        async for chunk in stream_session_reply(
            session_id=session_id,
            model=model,
            api_key=api_key,
            history=history,
            prompt=prompt,
            system_prompt=system_prompt,
            user_message_id=user_message_id,
            base_url=settings.public_base_url or "",
        ):
            data = _parse_sse(chunk)
            if not data:
                continue
            event_type = data.get("type")
            if event_type == "delta":
                collected += str(data.get("text") or "")
            elif event_type == "done":
                done_content = str(data.get("content") or "")
            elif event_type == "error":
                error_message = str(data.get("message") or "调用失败")

        reply = done_content or collected
        if not reply.strip() and error_message:
            reply = f"抱歉，处理失败：{error_message}"
        return reply, session_id

    async def _load_image(self, url: str, workspace_id: str | None) -> tuple[bytes, str]:
        """读取图片内容：支持 data URL、工作区文件与公网 http(s) 图片。"""
        value = (url or "").strip()
        if not value:
            raise RuntimeError("图片地址为空")
        lower = value.lower()
        if lower.startswith("data:"):
            header, _, payload = value.partition(",")
            if ";base64" not in header.lower():
                raise RuntimeError("不支持的 data URL")
            mime = header[5:].split(";")[0].strip().lower()
            if not mime.startswith("image/"):
                raise RuntimeError(f"不是图片数据：{mime}")
            data = base64.b64decode(payload)
            if not data:
                raise RuntimeError("图片数据为空")
            if len(data) > _MAX_IMAGE_BYTES:
                raise RuntimeError("图片超过 10 MB 限制")
            return data, f"image{_MIME_SUFFIXES.get(mime, '.png')}"

        parts = urlsplit(value)
        raw_path = (parts.path or "").strip()
        query = parse_qs(parts.query)

        # 1) 工作区路由地址（相对地址在未配置 public_base_url 时很常见）：
        #    /api/workspaces/{ws}/raw?path=...、/site/...、/workspace?ws=&file=...
        #    一律直接本地读取，不依赖公网域名，也不把内部地址交给 QQ 去下载。
        target = _workspace_image_target(value)
        if target is not None:
            target_ws, rel = target
            target_ws = target_ws or (workspace_id or "")
            if target_ws and rel:
                try:
                    return self._read_workspace_image(target_ws, rel)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "按工作区路由读取图片失败（%s -> %s/%s）：%s",
                        value,
                        target_ws,
                        rel,
                        exc,
                    )

        # 2) 公网 http(s) 图片：直接下载
        if parts.scheme in ("http", "https"):
            return await self._download_image(value)

        # 4) 其余当作工作区内的相对路径（例如 output/chart.png）
        rel = unquote(raw_path).lstrip("/")
        if not rel:
            for key in ("path", "file"):
                candidate = (query.get(key) or [""])[0]
                if candidate:
                    rel = unquote(candidate).lstrip("/")
                    break
        if rel:
            rel = rel.split("?", 1)[0]
            errors: list[str] = []
            candidates = [workspace_id] if workspace_id else []
            candidates.append(workspace_service.COMMON_WORKSPACE_ID)
            for ws_id in candidates:
                if not ws_id:
                    continue
                try:
                    return self._read_workspace_image(ws_id, rel)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{ws_id}: {exc}")
            raise RuntimeError(
                f"无法读取图片 {rel}（{'；'.join(errors) or '缺少工作区'}）"
            )
        raise RuntimeError("无法识别的图片地址")

    def _read_workspace_image(self, workspace_id: str, rel: str) -> tuple[bytes, str]:
        _, target, rel_text = workspace_service.resolve_path(workspace_id, rel)
        if not target.exists() or not target.is_file():
            raise RuntimeError(f"图片文件不存在：{rel_text}")
        mime = workspace_service.guess_mime(target) or ""
        if not mime.startswith("image/") and not rel_text.lower().endswith(
            _IMAGE_SUFFIXES
        ):
            raise RuntimeError(f"不是图片文件：{rel_text}")
        size = target.stat().st_size
        if size > _MAX_IMAGE_BYTES:
            raise RuntimeError(f"图片超过 10 MB 限制：{rel_text}")
        return target.read_bytes(), target.name

    async def _download_image(self, url: str) -> tuple[bytes, str]:
        async with self._http.stream("GET", url) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"下载图片失败：HTTP {resp.status_code}")
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                raise RuntimeError(f"远程资源不是图片：{ctype}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > _MAX_IMAGE_BYTES:
                    raise RuntimeError("图片超过 10 MB 限制")
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                raise RuntimeError("图片内容为空")
            filename = urlsplit(url).path.rsplit("/", 1)[-1] or "image.png"
            return data, filename

    async def _upload_image(
        self, files_endpoint: str, data: bytes, filename: str, url: str = ""
    ) -> str:
        if len(data) > _MAX_IMAGE_BYTES:
            raise RuntimeError("图片超过 10 MB 限制")
        payload: dict[str, Any] = {
            "file_type": 1,
            "file_data": base64.b64encode(data).decode("ascii"),
            "srv_send_msg": False,
        }
        try:
            result = await self._api("POST", files_endpoint, payload)
        except Exception as exc:  # noqa: BLE001
            # 某些机器人/接口版本不接受 base64，改用公网 url 上传重试
            if not url.lower().startswith(("http://", "https://")):
                raise
            logger.warning("QQ 图片 base64 上传失败，改用 URL 上传重试：%s", exc)
            result = await self._api(
                "POST",
                files_endpoint,
                {"file_type": 1, "url": url, "srv_send_msg": False},
            )
        file_info = str(result.get("file_info") or "")
        if not file_info:
            raise RuntimeError(f"上传图片未返回 file_info：{str(result)[:200]}")
        return file_info

    async def _send_reply(
        self,
        endpoint: str,
        msg_id: str,
        text: str,
        *,
        workspace_id: str | None = None,
    ) -> None:
        if not (text or "").strip():
            return
        state = {"seq": 0, "passive": bool(msg_id)}
        files_endpoint = (
            endpoint[: -len("/messages")] + "/files"
            if endpoint.endswith("/messages")
            else ""
        )

        async def post(payload: dict[str, Any]) -> None:
            while True:
                state["seq"] += 1
                body = dict(payload)
                if state["passive"]:
                    body["msg_id"] = msg_id
                    body["msg_seq"] = state["seq"]
                try:
                    await self._api("POST", endpoint, body)
                    return
                except Exception as exc:  # noqa: BLE001
                    if state["passive"]:
                        logger.warning(
                            "QQ 被动回复失败，改用主动消息重试：%s", exc
                        )
                        state["passive"] = False
                        continue
                    raise

        async def send_text(segment: str) -> None:
            if not segment.strip():
                return
            md_chunks: list[str] = []
            sent = 0
            if self._markdown_ok:
                md_chunks = split_markdown(sanitize_qq_markdown(segment))
                for index, chunk in enumerate(md_chunks):
                    try:
                        await post({"msg_type": 2, "markdown": {"content": chunk}})
                        sent = index + 1
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "QQ Markdown 消息发送失败（将回退为纯文本，可在 config.json 设置 qq.markdown=false 关闭）：%s",
                            exc,
                        )
                        self._markdown_ok = False
                        break
                    if index < len(md_chunks) - 1:
                        await asyncio.sleep(0.3)
                if md_chunks and sent >= len(md_chunks):
                    return

            remaining = "\n".join(md_chunks[sent:]) if md_chunks else segment
            plain_chunks = split_text(markdown_to_plain(remaining))
            for index, chunk in enumerate(plain_chunks):
                await post({"msg_type": 0, "content": chunk})
                if index < len(plain_chunks) - 1:
                    await asyncio.sleep(0.3)

        async def send_image(alt: str, url: str) -> None:
            if files_endpoint:
                try:
                    data, filename = await self._load_image(url, workspace_id)
                    file_info = await self._upload_image(
                        files_endpoint, data, filename, url=url
                    )
                    try:
                        await post(
                            {
                                "msg_type": 7,
                                "content": " ",
                                "media": {"file_info": file_info},
                            }
                        )
                    except Exception:  # noqa: BLE001
                        # 部分接口版本不接受空 content，去掉 content 再试一次
                        await post({"msg_type": 7, "media": {"file_info": file_info}})
                    await asyncio.sleep(0.3)
                    return
                except Exception as exc:  # noqa: BLE001
                    logger.warning("QQ 图片发送失败（%s），改为链接发送：%s", url, exc)
            label = alt or "图片"
            link = url
            base = (settings.public_base_url or "").strip().rstrip("/")
            if base and url.startswith("/"):
                link = base + url
            await send_text(f"[{label}]({link})")
            await asyncio.sleep(0.3)

        for kind, value in split_reply_parts(text):
            if kind == "image":
                alt, url = value
                await send_image(alt, url)
            else:
                await send_text(str(value))

# ---------------------------------------------------------------------------
# 配置监听与启动入口
# ---------------------------------------------------------------------------

# 当前已连接的机器人客户端，供定时任务等主动推送消息使用
_active_client: QQBotClient | None = None


async def send_proactive_message(
    external_key: str, text: str, *, workspace_id: str | None = None
) -> bool:
    """通过当前已连接的 QQ 机器人主动推送消息（定时任务结果通知）。

    external_key 形如 ``qq:c2c:<openid>`` 或 ``qq:group:<group_openid>``。
    """

    client = _active_client
    key = str(external_key or "").strip()
    if client is None:
        logger.warning("QQ 机器人未连接，无法推送消息：%s", key)
        return False
    if not (text or "").strip():
        return False
    if key.startswith("qq:c2c:"):
        openid = key[len("qq:c2c:") :]
        endpoint = f"/v2/users/{openid}/messages"
    elif key.startswith("qq:group:"):
        group_openid = key[len("qq:group:") :]
        endpoint = f"/v2/groups/{group_openid}/messages"
    else:
        logger.warning("无法识别的 QQ 推送目标：%s", key)
        return False
    await client._send_reply(endpoint, "", text, workspace_id=workspace_id)
    return True


async def run_channel(stop_event: asyncio.Event) -> None:
    """监听 config.json 的 qq 配置并在需要时启动 / 重启机器人连接。"""
    global _active_client
    last_stamp: tuple[str | None, float | None] | None = None
    client: QQBotClient | None = None
    client_task: asyncio.Task[Any] | None = None
    logged_off = False

    async def stop_client() -> None:
        nonlocal client, client_task
        if client_task is not None:
            client_task.cancel()
            await asyncio.gather(client_task, return_exceptions=True)
            client_task = None
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
            if _active_client is client:
                _active_client = None
            client = None

    try:
        while not stop_event.is_set():
            raw, source, mtime = _load_raw_config()
            stamp = (source, mtime)
            cfg = _parse_qq_settings(raw)

            if cfg.ready:
                logged_off = False
                if client_task is None or client_task.done():
                    await stop_client()
                    logger.warning(
                        "QQ 机器人已启用：AppID=%s（%s），intents=%s",
                        cfg.masked_app_id,
                        "沙箱环境" if cfg.sandbox else "正式环境",
                        cfg.intents,
                    )
                    client = QQBotClient(cfg, stop_event)
                    _active_client = client
                    client_task = asyncio.create_task(client.run_until_stop())
                elif last_stamp is not None and stamp != last_stamp:
                    logger.warning("检测到 config.json 中 QQ 配置变更，正在重连机器人")
                    await stop_client()
                    client = QQBotClient(cfg, stop_event)
                    _active_client = client
                    client_task = asyncio.create_task(client.run_until_stop())
                last_stamp = stamp
            else:
                await stop_client()
                last_stamp = stamp
                if not logged_off:
                    if cfg.enabled and (not cfg.app_id or not cfg.app_secret):
                        logger.warning(
                            "QQ 机器人未启用：请在 config.json 的 qq 段填写 app_id 与 app_secret"
                        )
                    elif not cfg.enabled:
                        logger.info("QQ 机器人未启用（qq.enabled = false）")
                    logged_off = True

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
    finally:
        await stop_client()
