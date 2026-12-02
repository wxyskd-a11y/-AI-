# M0：基础设施骨架

## 范围

仅提供 n8n（regular 模式）、PostgreSQL、MinIO 和 drama-api 四个服务。
Compose bridge 网络用于服务发现；数据库、对象存储及 n8n 配置分别使用命名卷持久化。
所有宿主机端口默认绑定回环地址，具体端口见 README。

没有剧本、分镜、生图、配音、渲染、外部模型调用、费用扣除、异步任务或业务工作流。
不创建 MinIO 桶，不引入 Redis、queue mode、业务 CRUD、ORM 业务实体或 Alembic。

## 技术与依赖理由

- Python 3.11、FastAPI、Uvicorn：API 与 ASGI 运行环境。
- pydantic v2 / pydantic-settings：响应模型、环境读取和启动时配置校验。
- SQLAlchemy 2.x：数据库连接引擎和安全 URL 构造；M0 不建立 ORM 实体。
- psycopg binary：PostgreSQL 驱动，可事务化执行完整初始化 SQL。
- pytest / httpx：健康接口及配置失败路径的自动化测试。
- Ruff：代码风格和格式检查。

所有 Python 依赖均锁定于 `uv.lock`，镜像使用导出的 `requirements.txt`。
MinIO 官方社区镜像已无法公开拉取，改用固定官方源码提交构建；无第三方镜像替代。

## 配置契约

API 必填：`DB_HOST`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`、
`MINIO_ENDPOINT`、`MINIO_ROOT_USER`、`MINIO_ROOT_PASSWORD`、`MINIO_BUCKET`。
空值视为缺失。端口须在 1–65535，预算上限须为非负有限数。
数据库连接超时为 5 秒，密码通过 SQLAlchemy URL 结构传递，不拼接连接串。
M0 不使用连接池，连接在每次健康检查或初始化后关闭。

`DEEPSEEK_API_KEY` / `GEMINI_API_KEY` 为后续阶段预留，M0 可留空。
`BUDGET_LIMIT_USD` 只读取，不代表已经实现预算控制。n8n 配置及宿主机端口由 Compose 读取。
配置模板中的凭据为公开的本地占位值；真实值不纳入版本控制。

## HTTP 契约

`GET /health` 无请求体，无业务输入；每次请求执行真实数据库 `SELECT 1`。
成功返回 HTTP 200 及 `HealthResponse`：

```json
{"status":"ok","database":"ok"}
```

数据库故障返回 HTTP 503 及 `ErrorResponse`：

```json
{"error":{"code":"HTTP_503","message":"Database unavailable."}}
```

统一错误码：`HTTP_404`、`HTTP_405`、`HTTP_503`、`VALIDATION_ERROR`（422）、
`INTERNAL_ERROR`（500）。内部异常、请求原始值及凭据不包含在错误响应中。
配置错误或数据库初始化错误会使启动失败，不能以健康状态继续运行。
健康检查只确认数据库连通性，MinIO 和 n8n 由各自独立的 Compose 健康检查确认。

## 数据结构

六张表严格包含 M0 指定字段，均有 UUID 主键与带时区的创建/更新时间。
`updated_at` 通过数据库触发器更新。JSON 字段为 JSONB，费用字段为 `NUMERIC(14,6)`。
默认约定费用单位为美元；`llm_calls` 是全局调用日志，不额外添加未要求的项目归属。

- `characters.project_id`、`episodes.project_id`、`assets.project_id` 关联 projects。
- `shots.episode_id` 关联 episodes；所有父子外键采用 `ON DELETE CASCADE`。
- `(project_id, episode_no)`、`(episode_id, shot_no)` 唯一，编号必须大于零。
- 镜头 importance、render_mode、status 限定在需求给出的集合中。
- 重试次数、费用、token 数非负，已填写的镜头时长必须大于零。
- 项目、集的 status 未指定枚举，M0 默认 `draft`，保留文本字段。
- 外键、状态、项目资产类型、调用时间与 provider/model 建有查询索引。

API 启动在一个事务内执行 `db/schema.sql`，使用 advisory lock 串行化并发初始化。
建表和索引可重复执行；n8n 使用独立 schema。手动命令为
`docker compose run --rm drama-api python -m app.database`。
这只处理 M0 初始建表；后续改表需要引入版本化迁移。

## 验收

1. 全新克隆后 `cp .env.example .env && make up`，等待四服务健康。
2. `/health` 返回 200，PostgreSQL 的 public schema 有六张表。
3. `make test`：配置缺失/空值启动失败、健康检查成功/数据库失败、统一错误格式。
4. `make lint`：Ruff 规则与格式检查。
5. 显式集成测试连接真实数据库：重复建表、六表与时间字段、联合唯一、外键、
   镜头检查约束、更新时间触发器和级联删除；测试数据事务回滚。
6. GitHub Actions 自动执行以上检查及 API 重启后再验收。

实际验收：2026-12-03，代码提交 `a846a74` 的
[运行 46997559355](https://github.com/wxyskd-a11y/-AI-/actions/runs/46997559355)
全部成功：Compose 校验、Ruff、26 项单元测试、四服务启动、真实数据库集成测试、
API 重启后初始化和健康检查。验收后仅补充文档记录，不改变运行代码。

默认假设：这是本地开发/私有 Codespaces 的单机环境。GitHub Actions 是临时验收环境，
不承担长期托管；公开服务器的域名、TLS、用户认证、凭据轮换和备份策略另行部署。
