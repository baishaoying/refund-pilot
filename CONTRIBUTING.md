# 参与贡献（Contributing to RefundPilot）

感谢关注 RefundPilot！欢迎提交 Issue 讨论 Bug、新工具场景或评测样本，也欢迎直接提 Pull Request。

## 本地开发环境

要求 Python >= 3.11（推荐 3.11 / 3.12 / 3.13），可选安装 [uv](https://github.com/astral-sh/uv) 加速依赖解析。

```bash
# 方式一：uv（推荐）
uv venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
uv pip install -e ".[dev]"

# 方式二：标准 venv + pip
python -m venv .venv
source .venv/bin/activate   # Windows 使用 .venv\Scripts\activate
pip install -e ".[dev]"
```

复制 `.env.example` 为 `.env` 后按需填入 `LLM_API_KEY`。**离线开发完全不需要任何 API Key**（使用 `--mock-llm`）。

## 提交代码前请运行

```bash
# 0. 静态代码检查（CI 门禁，必须零告警）
python -m ruff check src tests scripts

# 1. 全部单元与集成测试（无需 Key，CI 要求 100% 通过，总覆盖率不低于 68%）
python -m pytest --cov=refund_pilot --cov-report=term-missing --cov-fail-under=68

# 2. 离线评测回归门禁（验证业务状态机、审批与防资损逻辑）
python scripts/run_eval.py --mock-llm --min-pass-rate 100

# 3. 政策检索 Hit@3 门禁（纯 BM25 基线 87.5%，门禁阈值 80%）
python scripts/run_eval.py --rag-only --min-hit3 80
```

## 依赖声明与 Docker 锁定文件

- **唯一依赖声明源**是 `pyproject.toml`（不要新建 `requirements.txt`，避免双轨漂移和 Dependabot 重复 PR）。
- Docker 镜像构建使用 `docker/constraints.lock`（Linux / Python 3.12 全量传递依赖精确版本）通过 `pip install -c` 约束安装，保证同一提交每次构建出的镜像依赖完全一致；单元测试会校验锁文件版本始终满足 `pyproject.toml` 区间。
- 升级依赖后请重新生成锁文件（需本机装有 [uv](https://github.com/astral-sh/uv)）：

```bash
uv pip compile pyproject.toml --python-version 3.12 --python-platform linux --no-header --no-annotate -o docker/constraints.lock
```

## 提交 Pull Request 规范

1. 一个 PR 聚焦一件事：修 Bug 或加一个特性，附带清晰的动机与复现/验证步骤。
2. 涉及资金安全（退款、审批、身份权限）的改动，**必须补充对应的 pytest 用例**，尤其是并发、重放与越权场景。
3. 新增评测样本请编辑 `evals/eval_cases.json`（业务闭环）或 `evals/rag_eval_cases.json`（政策检索），遵循“以数据库真实资金结果为准”的断言原则。
4. 切勿在 PR 中提交 `.env`、API Key、App Secret、个人飞书 `open_id` 或本地数据库文件（`.gitignore` 已默认屏蔽）。
