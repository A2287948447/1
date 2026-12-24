import hashlib
from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import DATA_DIR, settings

DATA_DIR.mkdir(parents=True, exist_ok=True)

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}

engine = create_engine(settings.database_url, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from . import models  # noqa: F401  确保模型已注册

    Base.metadata.create_all(engine)
    if settings.database_url.startswith("sqlite"):
        _add_missing_columns()


def _add_missing_columns() -> None:
    """create_all 不会给已有表加列，这里补上新增字段（轻量迁移）。"""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(messages)")}
        if "memory_path" not in columns:
            conn.exec_driver_sql("ALTER TABLE messages ADD COLUMN memory_path TEXT DEFAULT ''")

        session_columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chat_sessions)")
        }
        if "external_key" not in session_columns:
            conn.exec_driver_sql(
                "ALTER TABLE chat_sessions ADD COLUMN external_key VARCHAR(160)"
            )
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_chat_sessions_external_key "
            "ON chat_sessions (external_key)"
        )
        if "channel" not in session_columns:
            conn.exec_driver_sql(
                "ALTER TABLE chat_sessions ADD COLUMN channel VARCHAR(32) DEFAULT 'web'"
            )
        if "summary" not in session_columns:
            conn.exec_driver_sql(
                "ALTER TABLE chat_sessions ADD COLUMN summary TEXT DEFAULT ''"
            )
        if "auto_title" not in session_columns:
            conn.exec_driver_sql(
                "ALTER TABLE chat_sessions ADD COLUMN auto_title BOOLEAN DEFAULT 1"
            )
        # 旧数据回填来源端：QQ 来源按 external_key 推断
        conn.exec_driver_sql(
            "UPDATE chat_sessions SET channel = CASE "
            "WHEN external_key LIKE 'qq:c2c:%' THEN 'qq_c2c' "
            "WHEN external_key LIKE 'qq:group:%' THEN 'qq_group' "
            "ELSE channel END "
            "WHERE external_key IS NOT NULL AND (channel IS NULL OR channel = 'web')"
        )

        node_columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(memory_nodes)")
        }
        if "session_title" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN session_title VARCHAR(200)"
            )
        if "session_channel" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN session_channel VARCHAR(32)"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_memory_nodes_session_channel "
                "ON memory_nodes (session_channel)"
            )
        # 本地 embedding 向量相关列（旧库自动补列）
        if "embedding" not in node_columns:
            conn.exec_driver_sql("ALTER TABLE memory_nodes ADD COLUMN embedding BLOB")
        if "embedding_model" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN embedding_model VARCHAR(160)"
            )
        if "embedding_dim" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN embedding_dim INTEGER"
            )
        if "embedding_text_hash" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN embedding_text_hash VARCHAR(64)"
            )
        if "embedded_at" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN embedded_at DATETIME"
            )
        # 记忆节点是否启用（旧数据默认启用）
        if "enabled" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT 1"
            )
            conn.exec_driver_sql(
                "UPDATE memory_nodes SET enabled = 1 WHERE enabled IS NULL"
            )
        # 主题去重 / 内容去重 / 版本替代 / 写入来源等去重治理字段
        if "topic_key" not in node_columns:
            conn.exec_driver_sql("ALTER TABLE memory_nodes ADD COLUMN topic_key VARCHAR(120)")
        if "content_hash" not in node_columns:
            conn.exec_driver_sql("ALTER TABLE memory_nodes ADD COLUMN content_hash VARCHAR(64)")
        if "supersedes" not in node_columns:
            conn.exec_driver_sql("ALTER TABLE memory_nodes ADD COLUMN supersedes VARCHAR(32)")
        if "superseded_by" not in node_columns:
            conn.exec_driver_sql("ALTER TABLE memory_nodes ADD COLUMN superseded_by VARCHAR(32)")
        if "write_path" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN write_path VARCHAR(16) DEFAULT 'extract'"
            )
        if "source_message_ids" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN source_message_ids TEXT"
            )
        if "recall_count" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0"
            )
        if "last_recalled_at" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN last_recalled_at DATETIME"
            )
        if "last_accessed_at" not in node_columns:
            conn.exec_driver_sql(
                "ALTER TABLE memory_nodes ADD COLUMN last_accessed_at DATETIME"
            )
            # 旧库把历史召回时间迁移到独立的访问时间字段
            conn.exec_driver_sql(
                "UPDATE memory_nodes SET last_accessed_at = last_recalled_at "
                "WHERE last_accessed_at IS NULL AND last_recalled_at IS NOT NULL"
            )
            # 修复旧数据：此前召回计数更新会通过 onupdate 把 updated_at 刷成 last_recalled_at，
            # 这里仅在两次时间几乎一致的明确污染场景下恢复为创建时间（一次性迁移）。
            conn.exec_driver_sql(
                "UPDATE memory_nodes SET updated_at = created_at "
                "WHERE last_recalled_at IS NOT NULL AND updated_at IS NOT NULL "
                "AND created_at IS NOT NULL "
                "AND ABS(julianday(updated_at) - julianday(last_recalled_at)) * 86400 <= 5 "
                "AND julianday(updated_at) > julianday(created_at)"
            )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memory_nodes_topic_key ON memory_nodes (topic_key)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memory_nodes_content_hash "
            "ON memory_nodes (content_hash)"
        )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memory_nodes_superseded_by "
            "ON memory_nodes (superseded_by)"
        )
        conn.exec_driver_sql(
            "UPDATE memory_nodes SET write_path = 'extract' WHERE write_path IS NULL"
        )
        # 旧库历史节点补全 content_hash（规范化正文的 sha1），用于内容级去重兜底
        rows = list(
            conn.exec_driver_sql(
                "SELECT id, content FROM memory_nodes "
                "WHERE content_hash IS NULL AND content IS NOT NULL AND content != ''"
            ).fetchall()
        )
        for row in rows:
            node_id, content = row[0], row[1]
            normalized = "".join(ch for ch in str(content or "").lower() if ch.isalnum())
            if not normalized:
                continue
            digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:32]
            conn.exec_driver_sql(
                "UPDATE memory_nodes SET content_hash = ? WHERE id = ?", (digest, node_id)
            )
