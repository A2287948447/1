from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from ..db import get_db
from ..memory.graph import normalize_channel
from ..models import ApiSource, ChatSession, Message, utcnow
from ..workspace import ensure_workspace
from ..schemas import (
    ChatRequest,
    MessageRead,
    MessageSyncRequest,
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionUpdate,
)

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


def get_session_or_404(db: Session, session_id: str) -> ChatSession:
    session = db.get(ChatSession, session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    return session


def resolve_source(db: Session, session: ChatSession) -> ApiSource | None:
    if session.api_source_id:
        source = db.get(ApiSource, session.api_source_id)
        if source is not None:
            return source
    return db.scalars(select(ApiSource).where(ApiSource.is_active)).first()


@router.get("", response_model=list[SessionRead])
def list_sessions(db: Session = Depends(get_db)) -> list[ChatSession]:
    return list(db.scalars(select(ChatSession).order_by(ChatSession.updated_at.desc())).all())


@router.post("", response_model=SessionRead, status_code=status.HTTP_201_CREATED)
def create_session(payload: SessionCreate, db: Session = Depends(get_db)) -> ChatSession:
    session = ChatSession(
        title=(payload.title or "新会话").strip() or "新会话",
        api_source_id=payload.api_source_id,
        model=payload.model,
        system_prompt=payload.system_prompt,
        channel=normalize_channel(payload.channel or "web"),
    )
    db.add(session)
    db.flush()
    # 每个对话在实体数据目录下拥有独立工作区
    ensure_workspace(session.id)
    db.commit()
    db.refresh(session)
    return session


@router.get("/{session_id}", response_model=SessionDetail)
def get_session(session_id: str, db: Session = Depends(get_db)) -> SessionDetail:
    session = db.get(
        ChatSession,
        session_id,
        options=[selectinload(ChatSession.messages)],
    )
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    return SessionDetail(
        id=session.id,
        title=session.title,
        api_source_id=session.api_source_id,
        model=session.model,
        system_prompt=session.system_prompt,
        external_key=session.external_key,
        channel=session.channel,
        summary=session.summary,
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=[MessageRead.model_validate(message) for message in session.messages],
    )


@router.patch("/{session_id}", response_model=SessionRead)
def update_session(
    session_id: str, payload: SessionUpdate, db: Session = Depends(get_db)
) -> ChatSession:
    session = get_session_or_404(db, session_id)

    if payload.title is not None:
        new_title = payload.title.strip()
        if new_title != session.title:
            # 用户手动改名后不再由自动命名覆盖
            session.auto_title = False
        session.title = new_title
    if payload.api_source_id is not None:
        session.api_source_id = payload.api_source_id
    if payload.model is not None:
        session.model = payload.model or None
    if payload.system_prompt is not None:
        session.system_prompt = payload.system_prompt or None

    db.commit()
    db.refresh(session)
    return session


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(session_id: str, db: Session = Depends(get_db)) -> None:
    session = get_session_or_404(db, session_id)
    db.execute(delete(Message).where(Message.session_id == session.id))
    db.delete(session)
    db.commit()


@router.post("/{session_id}/messages/sync", response_model=MessageRead, status_code=201)
def sync_message(
    session_id: str, payload: MessageSyncRequest, db: Session = Depends(get_db)
) -> Message:
    """本地 CLI 把一轮对话同步到服务端（不触发模型调用）。"""

    session = get_session_or_404(db, session_id)
    message = Message(
        session_id=session.id,
        role=payload.role,
        content=payload.content,
        memory_path=payload.memory_path,
    )
    db.add(message)
    if payload.role == "user" and session.title == "新会话":
        session.title = payload.content.strip().splitlines()[0][:30] or "新会话"
    session.updated_at = utcnow()
    db.commit()
    db.refresh(message)
    return message


@router.post("/{session_id}/messages")
def send_message(
    session_id: str, payload: ChatRequest, request: Request, db: Session = Depends(get_db)
):
    """发送一条用户消息，并以 SSE 流式返回助手回复。"""
    from fastapi.responses import StreamingResponse

    from ..agent_runtime import AgentConfigError, build_model
    from ..streaming import stream_session_reply

    session = get_session_or_404(db, session_id)
    source = resolve_source(db, session)
    if source is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "尚未配置可用的 API 源，请先在设置中添加")

    model_id = session.model or source.default_model
    try:
        model = build_model(
            model_id=model_id,
            api_type=source.api_type,
            base_url=source.base_url,
        )
    except AgentConfigError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    api_key = source.api_key
    system_prompt = session.system_prompt
    history = [
        (message.role, message.content)
        for message in db.scalars(
            select(Message).where(Message.session_id == session.id).order_by(Message.id)
        ).all()
    ]

    user_message = Message(session_id=session.id, role="user", content=payload.content)
    db.add(user_message)
    if session.title == "新会话":
        session.title = payload.content.strip().splitlines()[0][:30] or "新会话"
    db.flush()
    user_message_id = user_message.id
    db.commit()

    return StreamingResponse(
        stream_session_reply(
            session_id=session.id,
            model=model,
            api_key=api_key,
            history=history,
            prompt=payload.content,
            system_prompt=system_prompt,
            user_message_id=user_message_id,
            base_url=str(request.base_url),
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
