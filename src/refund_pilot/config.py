"""全局配置：从环境变量或 .env 读取，支持本地开箱即跑与飞书生产模式切换。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _detect_root_dir() -> Path:
    """兼容三种运行方式定位项目根目录：
    1. 源码目录直接运行（src/refund_pilot/config.py）；
    2. 非可编辑安装（pip install . 装进 site-packages）但在项目根目录执行；
    3. 环境变量显式指定 REFUND_PILOT_ROOT。
    """
    import os
    env_root = os.environ.get("REFUND_PILOT_ROOT")
    if env_root:
        return Path(env_root).resolve()
    candidates = [Path(__file__).resolve().parents[2], Path.cwd()]
    for c in candidates:
        if (c / "config" / "after_sales_policy.md").exists():
            return c
    # 兜底使用当前工作目录（保证 data/ 等运行产物落在可写目录，而非 site-packages 上级目录）
    return Path.cwd()


ROOT_DIR = _detect_root_dir()


def _default_policy_file() -> str:
    """优先使用项目根目录 config/ 下的政策手册（方便业务方直接改文件），
    非源码目录安装时回退到打包进 wheel 的内置政策文件。"""
    repo_policy = ROOT_DIR / "config" / "after_sales_policy.md"
    if repo_policy.exists():
        return str(repo_policy)
    return str(Path(__file__).resolve().parent / "policy_data" / "after_sales_policy.md")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM（默认 DeepSeek，兼容任意 OpenAI 协议的模型）
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.0

    # Embedding（可选；不配置时自动退化为纯 BM25 关键词检索，仍可离线运行）
    # 阿里云百炼兼容模式：base_url=https://dashscope.aliyuncs.com/compatible-mode/v1, model=text-embedding-v4
    embedding_api_key: str = ""
    embedding_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    embedding_model: str = "text-embedding-v4"

    # 可选 Rerank（阿里云百炼 DashScope 原生接口，或兼容 /rerank 的服务）
    rerank_api_key: str = ""
    rerank_base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    rerank_model: str = "gte-rerank-v2"

    # Agent 运行与风控参数
    auto_approve_limit: float = 200.0        # 超过该金额必须主管审批
    max_tool_steps: int = 12                 # 单次任务最大工具执行步数，防止死循环烧钱
    tool_timeout_seconds: float = 15.0       # 单次工具调用超时
    session_idle_hours: int = 24             # 会话空闲过期时间

    # 资源治理：MCP 常驻会话池与 Checkpoint / 日志磁盘上限
    mcp_session_pool_size: int = 4           # HTTP 模式下常驻 MCP 会话池大小（1~16），消除每次调用重复握手
    checkpoint_cleanup_enabled: bool = True  # 后台定期清理超期旧 checkpoint（绝不删最新快照与挂起会话）
    checkpoint_retention_days: float = 7.0   # 旧 checkpoint 保留天数（最新 keep_last 条始终保留）
    checkpoint_keep_last: int = 8            # 每个会话至少保留的最新快照数（保底保护 HITL 挂起恢复链）
    checkpoint_gc_interval_seconds: float = 3600.0  # 后台清理周期（秒）
    trace_log_max_bytes: int = 10 * 1024 * 1024     # 单个 trace JSONL 日志文件上限（默认 10MB）
    trace_log_backup_count: int = 3                 # trace 轮转备份份数
    mcp_log_max_bytes: int = 10 * 1024 * 1024       # MCP 子进程日志单文件上限（默认 10MB）
    mcp_log_backup_count: int = 2                   # MCP 子进程日志轮转备份份数
    docker_mem_limit: str = "1g"                    # Docker Compose 容器内存限额（仅容器编排读取）
    docker_cpus: str = "2.0"                        # Docker Compose 容器 CPU 核数限额

    # 存储与运行模式：sqlite（本地默认，开箱即跑） / bitable（飞书多维表格）
    storage_backend: str = "sqlite"
    sqlite_path: str = str(ROOT_DIR / "data" / "refund_pilot.db")
    checkpoint_db_path: str = str(ROOT_DIR / "data" / "checkpoints.db")
    policy_file_path: str = _default_policy_file()
    trace_log_path: str = str(ROOT_DIR / "data" / "traces.jsonl")

    # 飞书配置
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    # 审批主管白名单（飞书 open_id，多个用英文逗号分隔）。写操作权限只认这里的真实身份！
    supervisor_open_ids: str = ""
    # 飞书多维表格参数（storage_backend=bitable 时使用）
    feishu_bitable_app_token: str = ""
    feishu_table_orders: str = ""
    feishu_table_tickets: str = ""
    # 审批卡片结果是否同步到指定的飞书群/人（主管私聊机器人时自动推给主管本人）
    feishu_admin_chat_id: str = ""
    # 机器人自身 open_id（可选；留空则启动时自动调用飞书 /open-apis/bot/v3/info 获取，用于群聊准确识别 @机器人）
    feishu_bot_open_id: str = ""

    # Web 演示台安全选项（本地默认零配置；部署公网给面试官体验时建议配置）
    # 设置 web_demo_token 后，除 /api/health 外的所有 /api/* 接口均需携带 X-Demo-Token 或 Bearer Token
    web_demo_token: str = ""
    # 单客户端 IP 每分钟允许的聊天请求上限（防刷爆 LLM 额度），0 表示不限流
    web_rate_limit_per_minute: int = 20
    # 是否自动把内置模拟主管 boss_demo/boss_001 加入白名单：
    # None（默认）= 仅在未设置 web_demo_token 的本地模式下自动加入；公网令牌模式下需显式设为 True 才开启
    web_allow_builtin_boss: bool | None = None

    @property
    def supervisor_id_set(self) -> set[str]:
        return {x.strip() for x in self.supervisor_open_ids.split(",") if x.strip()}

    def ensure_dirs(self) -> None:
        Path(self.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.checkpoint_db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.trace_log_path).parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
