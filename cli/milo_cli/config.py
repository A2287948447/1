"""CLI 配置：~/.milo/config.json + 环境变量。"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

CONFIG_PATH = Path.home() / ".milo" / "config.json"

ENV_MAP = {
    "server_url": "MILO_SERVER_URL",
    "api_type": "MILO_API_TYPE",
    "base_url": "MILO_API_BASE",
    "api_key": "MILO_API_KEY",
    "model": "MILO_MODEL",
    "auto_approve": "MILO_AUTO_APPROVE",
}


@dataclass
class CliConfig:
    """CLI 运行配置。"""

    server_url: str = ""
    api_type: str = "openai-completions"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    auto_approve: bool = False

    def model_config(self) -> dict[str, str]:
        return {
            "api_type": self.api_type,
            "base_url": self.base_url,
            "model": self.model,
            "api_key": self.api_key,
        }

    def describe(self) -> str:
        return json.dumps(
            {
                **asdict(self),
                "api_key": "***" if self.api_key else "",
            },
            ensure_ascii=False,
            indent=2,
        )


def load_config(path: Path | None = None) -> CliConfig:
    config = CliConfig()
    file_path = path or CONFIG_PATH
    if file_path.is_file():
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"配置文件解析失败：{file_path}：{exc}") from exc
        for field in fields(CliConfig):
            if data.get(field.name) not in (None, ""):
                setattr(config, field.name, data[field.name])

    for name, env_key in ENV_MAP.items():
        raw = os.getenv(env_key)
        if raw is None or raw == "":
            continue
        if name == "auto_approve":
            setattr(config, name, raw.strip().lower() in {"1", "true", "yes", "on"})
        else:
            setattr(config, name, raw)
    return config
