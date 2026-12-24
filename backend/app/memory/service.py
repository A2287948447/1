"""记忆系统与模型配置的粘合层。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from pi_agent.agent_core import Model

from ..agent_runtime import AgentConfigError, build_model
from ..models import ApiSource


def resolve_chat_model(db: Session) -> tuple[Model, str] | None:
    """取当前启用的 API 源（没有启用则用第一个），构造模型与密钥。"""

    source = db.scalars(select(ApiSource).where(ApiSource.is_active)).first()
    if source is None:
        source = db.scalars(select(ApiSource).order_by(ApiSource.created_at)).first()
    if source is None:
        return None

    try:
        model = build_model(
            model_id=source.default_model,
            api_type=source.api_type,
            base_url=source.base_url,
        )
    except AgentConfigError:
        return None
    return model, source.api_key


def model_from_config(db: Session, config: object | None) -> tuple[Model, str] | None:
    """优先使用调用方（本地 CLI）传来的模型配置，否则退回到服务端启用的 API 源。"""

    if config is not None:
        try:
            model = build_model(
                model_id=getattr(config, "model"),
                api_type=getattr(config, "api_type"),
                base_url=getattr(config, "base_url"),
            )
        except AgentConfigError:
            return None
        return model, getattr(config, "api_key", "") or ""
    return resolve_chat_model(db)
