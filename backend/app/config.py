from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BACKEND_DIR / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Milo Graph API"
    database_url: str = f"sqlite:///{(DATA_DIR / 'app.db').as_posix()}"
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    default_system_prompt: str = "你是一个乐于助人的助手，请用简体中文回答。"
    # 前端构建产物目录；存在时由 FastAPI 直接提供页面（容器部署用单进程）
    frontend_dir: str = str(BACKEND_DIR.parent / "frontend" / "dist")
    # 记忆系统：系统侧注入的设备标识（写入节点/关系的元数据）
    device_name: str = "local"
    memory_enabled: bool = True
    memory_daily_time: str = "23:30"
    memory_max_context_nodes: int = 8
    # 记忆向量（embedding）：默认使用本地 fastembed 中文模型（768 维），不依赖第三方服务
    # 也可在 config.json 的 embedding 段覆盖（优先级更高）；backend: auto | fastembed | hash
    # 可换成更高维度模型，例如 intfloat/multilingual-e5-large（1024 维）
    embedding_enabled: bool = True
    embedding_backend: str = "auto"
    embedding_model: str = "jinaai/jina-embeddings-v2-base-zh"
    embedding_query_prefix: str = ""
    embedding_passage_prefix: str = ""
    embedding_model_dir: str = ""
    embedding_cache_dir: str = str(DATA_DIR / "models")
    embedding_batch_size: int = 8
    # ONNX Runtime 推理线程数，0 表示自动（默认不超过 4，避免占满 CPU 拖慢页面访问）
    embedding_threads: int = 0
    # 对话路径等待模型就绪的最长时间（秒）
    embedding_load_timeout: float = 5.0
    embedding_vector_weight: float = 0.6
    embedding_semantic_threshold: float = 0.6
    # 写入去重：向量余弦相似度达到该阈值视为同一条记忆，走合并（仅真实语义模型生效）
    embedding_dedupe_semantic_threshold: float = 0.88
    embedding_auto_backfill: bool = True
    embedding_backfill_limit: int = 500
    embedding_hash_dim: int = 512
    # 工作区：每个会话一个目录 + 通用公共工作区，位于实体数据目录下
    workspace_dir: str = str(DATA_DIR / "workspaces")
    workspace_exec_timeout: float = 30.0
    workspace_max_file_size: int = 2_000_000
    # 对外可访问的服务地址（用于生成给用户点击的文件预览/下载链接）
    # 留空时按当前请求的域名自动推断
    public_base_url: str = ""
    # 联网搜索工具
    search_provider: str = "duckduckgo"  # duckduckgo | tavily
    search_endpoint: str = "https://html.duckduckgo.com/html/"
    search_timeout: float = 15.0
    search_max_results: int = 5
    tavily_api_key: str = ""
    # QQ 官方机器人（推荐在 config.json 的 qq 段配置，config.json 优先；这里作为环境变量兜底）
    qq_enabled: bool = False
    qq_appid: str = ""
    qq_secret: str = ""
    qq_sandbox: bool = True
    qq_intents: int = 1 << 25
    qq_markdown: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
