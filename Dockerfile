# RefundPilot 一键容器镜像（内置 Web 演示工作台，支持挂载 .env 运行真实模型或飞书模式）
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    REFUND_PILOT_ROOT=/app \
    POLICY_FILE_PATH=/app/config/after_sales_policy.md \
    SQLITE_PATH=/app/data/refund_pilot.db \
    CHECKPOINT_DB_PATH=/app/data/checkpoints.db \
    TRACE_LOG_PATH=/app/data/traces.jsonl \
    REFUND_PILOT_MOCK_LLM=0

WORKDIR /app

# 先拷贝依赖清单与打包必需的政策源文件（pyproject force-include 在构建 wheel 时读取它）
# 通过 constraints.lock 锁定全量传递依赖版本（含 Linux/py3.12 标记），保证同一源码每次构建镜像依赖完全一致
COPY pyproject.toml README.md ./
COPY docker/constraints.lock ./docker/constraints.lock
COPY src ./src
COPY config ./config
RUN pip install --no-cache-dir -c ./docker/constraints.lock .

# 拷贝评测脚本与离线评测集（容器内可直接运行 python scripts/run_eval.py --mock-llm）
COPY scripts ./scripts
COPY evals ./evals

# 非 root 用户运行（最小权限原则）；命名卷首次挂载会继承 /app/data 的所有者权限
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:7860/api/health', timeout=3)" || exit 1

# 默认启动 Web 演示工作台；如需运行飞书机器人，覆盖 command 为 ["refund-pilot-feishu"]
CMD ["refund-pilot-web", "--host", "0.0.0.0", "--port", "7860"]
