from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import ApiSource
from ..schemas import (
    ApiSourceCreate,
    ApiSourceRead,
    ApiSourceUpdate,
    mask_key,
)

router = APIRouter(prefix="/api/api-sources", tags=["api-sources"])


def to_read(source: ApiSource) -> ApiSourceRead:
    return ApiSourceRead(
        id=source.id,
        name=source.name,
        api_type=source.api_type,  # type: ignore[arg-type]
        base_url=source.base_url,
        default_model=source.default_model,
        api_key_preview=mask_key(source.api_key),
        is_active=source.is_active,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


def get_source_or_404(db: Session, source_id: str) -> ApiSource:
    source = db.get(ApiSource, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API 源不存在")
    return source


def _deactivate_others(db: Session, keep_id: str) -> None:
    others = db.scalars(select(ApiSource).where(ApiSource.id != keep_id)).all()
    for other in others:
        other.is_active = False


@router.get("", response_model=list[ApiSourceRead])
def list_sources(db: Session = Depends(get_db)) -> list[ApiSourceRead]:
    sources = db.scalars(select(ApiSource).order_by(ApiSource.created_at)).all()
    return [to_read(source) for source in sources]


@router.post("", response_model=ApiSourceRead, status_code=status.HTTP_201_CREATED)
def create_source(payload: ApiSourceCreate, db: Session = Depends(get_db)) -> ApiSourceRead:
    has_any = db.scalar(select(ApiSource.id).limit(1)) is not None
    source = ApiSource(
        name=payload.name.strip(),
        api_type=payload.api_type,
        base_url=payload.base_url.strip(),
        api_key=payload.api_key.strip(),
        default_model=payload.default_model.strip(),
        is_active=payload.is_active or not has_any,
    )
    db.add(source)
    db.flush()
    if source.is_active:
        _deactivate_others(db, source.id)
    db.commit()
    db.refresh(source)
    return to_read(source)


@router.get("/{source_id}", response_model=ApiSourceRead)
def get_source(source_id: str, db: Session = Depends(get_db)) -> ApiSourceRead:
    return to_read(get_source_or_404(db, source_id))


@router.patch("/{source_id}", response_model=ApiSourceRead)
def update_source(
    source_id: str, payload: ApiSourceUpdate, db: Session = Depends(get_db)
) -> ApiSourceRead:
    source = get_source_or_404(db, source_id)

    if payload.name is not None:
        source.name = payload.name.strip()
    if payload.api_type is not None:
        source.api_type = payload.api_type
    if payload.base_url is not None:
        source.base_url = payload.base_url.strip()
    if payload.default_model is not None:
        source.default_model = payload.default_model.strip()
    if payload.api_key:
        source.api_key = payload.api_key.strip()
    if payload.is_active is not None:
        source.is_active = payload.is_active

    db.flush()
    if source.is_active:
        _deactivate_others(db, source.id)

    db.commit()
    db.refresh(source)
    return to_read(source)


@router.post("/{source_id}/activate", response_model=ApiSourceRead)
def activate_source(source_id: str, db: Session = Depends(get_db)) -> ApiSourceRead:
    source = get_source_or_404(db, source_id)
    source.is_active = True
    db.flush()
    _deactivate_others(db, source.id)
    db.commit()
    db.refresh(source)
    return to_read(source)


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source(source_id: str, db: Session = Depends(get_db)) -> None:
    source = get_source_or_404(db, source_id)
    db.delete(source)
    db.commit()
