# AI 短剧 · M0 基础设施骨架

本阶段只有服务编排、数据库结构、配置校验、统一错误响应和健康检查。
没有剧本生成、生图、语音、渲染、模型调用、预算扣费或 n8n 业务工作流。

## 快速启动

需要 Docker Engine / Docker Desktop、Docker Compose v2（支持 `up --wait`）及 GNU Make。
在 Linux、macOS、Windows WSL2 或 GitHub Codespaces 的终端中执行：

```sh
cp .env.example .env
make up
```

复制配置后，日常只需一条 `make up`。Windows PowerShell 可先用
`Copy-Item .env.example .env`，没有 Make 时直接运行
`docker compose up --build --detach --wait --wait-timeout 300`。

示例里的密码与 n8n 加密串都是公开的本地占位值，不是真实密钥。
DeepSeek / Gemini key 在 M0 可留空，不影响启动。公开部署前自行替换占位值；
真实值只放 `.env` 或部署环境的秘密变量中。修改数据库密码不会自动修改已有数据卷中的账号密码。

## 在 GitHub 上使用

GitHub 仓库存储代码，Actions 运行临时验收环境；它们不提供常驻 Docker 服务托管。
推送后打开 **Actions → M0 infrastructure**，流水线会执行 lint、单元测试、启动四个服务、
真实数据库结构/约束检查，以及 API 重启后的幂等初始化检查。CI 仅使用示例占位值，无需模型密钥。
工作流结束后服务与数据会清理。

要在浏览器内试运行，可打开 **Code → Codespaces → Create codespace**，在终端执行上面的
两条命令，并在 Ports 面板转发 8000、5678、9000、9001（保持 Private）。
长期运行请在自己的 Linux 服务器上克隆仓库并执行同样的命令。

## 服务与端口

所有端口默认只监听宿主机 `127.0.0.1`，可用 `.env` 改宿主机端口。
Compose 网络名为 `drama`，容器通过服务名互通；容器内端口固定。

| 服务 | 宿主机默认端口 | 容器内地址 | 用途 |
| --- | --- | --- | --- |
| drama-api | 8000 | `http://drama-api:8000` | `/health`、`/docs` |
| n8n | 5678 | `http://n8n:5678` | 工作流编辑器，首次打开创建 owner 账号 |
| postgres | 5432 | `postgres:5432` | PostgreSQL 16 |
| minio | 9000 / 9001 | `http://minio:9000` | S3 API / 管理控制台 |

n8n 使用普通模式 `EXECUTIONS_MODE=regular`，没有 Redis 或队列服务。
它与 API 共用 PostgreSQL 实例，n8n 表放在独立的 `n8n` schema，M0 表放在 `public`。
MinIO 本阶段只启动服务，`MINIO_BUCKET` 为预留配置，不会自动创建桶或上传资产。
MinIO 官方预构建社区镜像已无法公开拉取，因此从官方仓库
[`RELEASE.2025-09-07T16-13-09Z` 对应提交](https://github.com/minio/minio/commit/07c3a429bfed433e49018cb0f78a52145d4bedeb)
构建，遵循其 AGPLv3 许可；首次 `make up` 会下载 Go 依赖并编译，可能需数分钟。

## 确认服务正常

```sh
docker compose ps
curl --fail http://localhost:8000/health
# {"status":"ok","database":"ok"}
curl --fail http://localhost:5678/healthz/readiness
curl --fail http://localhost:9000/minio/health/live
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt public.*"'
```

`make up` 等待四个服务的健康检查通过。API 在启动时事务化执行 `db/schema.sql`，
初始化失败则进程退出，不会报告健康。`GET /health` 每次实际执行数据库 `SELECT 1`，
数据库不可用时返回 HTTP 503：

```json
{"error":{"code":"HTTP_503","message":"Database unavailable."}}
```

404、405、请求校验错误和未处理异常使用同样的 `error.code` / `error.message` 格式，
内部异常及凭据不返回客户端。缺失或空的必填配置会终止启动，错误说明环境变量名。

## 初始化与数据持久化

六张 M0 表均有 UUID 主键、`created_at` / `updated_at`，数据库触发器自动更新时间。
外键采用父记录删除时级联删除；集数、镜头号有联合唯一约束；镜头枚举、非负金额和重试次数
均由数据库约束。金额字段保留六位小数，预留统一使用美元。

启动初始化可重复执行，使用事务和 advisory lock 避免并发启动竞争。
也可以手动运行相同初始化命令：

```sh
docker compose run --rm drama-api python -m app.database
```

这是 M0 初始建表器，**不是后续结构变更迁移引擎**；后续改表应引入版本化迁移。
数据库、MinIO、n8n 分别持久化到 `postgres_data`、`minio_data`、`n8n_data` 命名卷。
`make down` 保留这些卷。只有主动执行 `docker compose down --volumes` 才会删除数据。
n8n 的 `N8N_ENCRYPTION_KEY` 需固定保存并随数据库一起备份。

## 测试与代码检查

```sh
make test
make lint
# 启动后，另行运行真实数据库验收（测试数据会回滚）：
docker compose exec -T drama-api python -m pytest tests/integration_schema.py
```

`make test` 使用模拟数据库测试健康检查、数据库故障和必填配置缺失，独立于运行中的服务。
GitHub CI 额外连接真实 PostgreSQL 检查建表、重复初始化、外键、唯一约束、枚举和更新时间触发器。
`make lint` 执行 Ruff 规则与格式检查。测试工具包含在 M0 镜像中。

2026-12-03 验收记录：代码提交 `a846a74` 的
[GitHub Actions 验收](https://github.com/wxyskd-a11y/-AI-/actions/runs/46997559355)
已通过，包括 Compose 校验、`make lint`、26 项单元测试、四服务健康启动、
真实数据库集成测试，以及 API 重启后的健康检查和重复初始化。本记录之后仅修改文档。

没有 Docker 时，可安装 Python 3.11 和 uv，在 `services/drama-api` 目录执行：

```sh
uv sync --frozen --extra dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Python 依赖由 `uv.lock` 锁定；镜像使用从锁文件导出的 `requirements.txt`，
更新依赖后应同步运行 `uv export --frozen --extra dev --no-emit-project --no-hashes --output-file requirements.txt`。

## 目录

```text
.github/workflows/ci.yml       GitHub 自动验收
.env.example                  带说明的配置模板
AGENTS.md                     项目约定和工作方式
docs/spec.md                  M0 范围、接口、数据约束和验收说明
docker-compose.yml            四个服务、网络、持久化及健康检查
db/schema.sql                 M0 表、索引、约束、更新时间触发器
services/drama-api/
  Dockerfile                  API 镜像
  pyproject.toml / uv.lock     项目配置与依赖锁
  requirements.txt            镜像安装依赖清单
  app/
    main.py                   启动生命周期和错误处理
    config.py                 统一环境配置
    database.py               SQLAlchemy 2.x / psycopg 连接和初始化命令
    routers/health.py         健康检查
    providers/                预留，只有 .gitkeep
    prompts/                  预留，只有 .gitkeep
    models/                   预留，只有 .gitkeep
  tests/                      单元测试和真实数据库验收
services/minio/Dockerfile     从固定版本官方源码构建 MinIO
Makefile                      up / down / test / lint
```

编排启动顺序依据 [Docker Compose 健康依赖机制](https://docs.docker.com/compose/how-tos/startup-order/)，
API 初始化使用 [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/)。
