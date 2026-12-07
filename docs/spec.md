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

---

# M1：剧本与分镜

## 范围

新增三个文本接口，把「一句设定」变成可渲染的分镜表：`POST /script/outline`（剧名、梗概、
角色、分集大纲）、`POST /script/episode`（单集剧本）、`POST /storyboard/split`（镜头表）。
另外提供 `GET /projects/{id}` 与 `GET /episodes/{id}/shots` 用于核对产物。

本里程碑不含生图、配音、视频合成、FFmpeg 运镜、对象存储上传、异步任务队列、预算硬拦截。
`render_mode` 只是给下游的**建议值**，M1 不产出任何媒体文件。

## DeepSeek 接入确认（2026-12-03 核对官方文档）

写适配器前先查了 `api-docs.deepseek.com`，以下事实写进代码而不是凭记忆：

| 项 | 确认结果 |
| --- | --- |
| Base URL | `https://api.deepseek.com`（OpenAI 兼容；聊天补全路径 `/chat/completions`） |
| 当前模型名 | `deepseek-flash`（对应 DeepSeek-V4.1-Flash-1017）、`deepseek-v4-pro`（DeepSeek-V4-Pro-0813） |
| 上下文 / 输出 | 1M 上下文，单次输出上限 384K |
| JSON 输出 | 请求体 `response_format: {"type": "json_object"}`；system 或 user 提示里必须出现 “json” 字样并给出结构示例；需同时设足 `max_tokens`，否则被截断后不是合法 JSON |
| JSON 失败兜底 | 若输出无法解析为 JSON，接口会把非 JSON 内容替换成空格（U+0020），`content` 可能只有空白、`finish_reason` 仍是 `stop`；因此空内容必须当失败重试，不能当成功 |
| usage 字段 | `prompt_tokens`、`completion_tokens`、`total_tokens`、`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`、`prompt_tokens_details.cached_tokens`、`completion_tokens_details.reasoning_tokens` |
| 计费 | prompt 实际花费 = 命中缓存的部分 × 命中价 + 未命中部分 × 未命中价；旧模型名（如 `deepseek-v4-flash`）仍可用并自动按 flash 计价 |

价格（元 / 百万 token，格式为「空闲 / 高峰」）：

| 模型 | 缓存命中 | 缓存未命中 | 输出 |
| --- | --- | --- | --- |
| `deepseek-flash` | 0.02 / 0.04 | 1.00 / 2.00 | 4.00 / 8.00 |
| `deepseek-v4-pro` | 0.15 / 0.30 | 4.50 / 9.00 | 13.50 / 27.00 |

高峰时段为北京时间周一至周五 09:00–12:00 与 14:00–18:00，其余（含周末、法定节假日）为空闲价。

对应实现：`app/providers/llm/pricing.py` 保存价格表、模型别名、高峰判定与成本估算；
`app/providers/llm/deepseek.py` 负责请求构造、状态码分类和 usage 解析。

## 架构

```
services/drama-api/app/
├── providers/llm/
│   ├── base.py      LLMProvider 抽象：重试、JSON 提取、pydantic 校验、调用记账
│   ├── deepseek.py  DeepSeek 适配器（OpenAI 兼容）
│   ├── fixture.py   离线回放适配器，测试与 smoke 用
│   └── pricing.py   价格表、模型别名、峰谷判定、CNY→USD
├── prompts/         _system / outline / episode / storyboard 四个模板
├── services/        prompts 渲染、schema 提示、剧本服务、分镜服务
├── models/          tables.py（SQLAlchemy Core）+ script.py（pydantic 契约）
├── rules.py         内容规则：镜头数、high 占比、降级、长度提示
└── routers/         script.py、storyboard.py
```

`LLMProvider.chat_json(prompt, schema, ...)` 是唯一的 LLM 出入口：它负责发请求、抽取 JSON、
用 pydantic 校验、跑额外的业务校验器，并把每次尝试（含失败）写进 `llm_calls`。
换厂商只需要再写一个 `_complete()`。

提示词全部是文件（`app/prompts/*.md`），用 `{{KEY}}` / `{{KEY|json}}` 占位；JSON 结构片段由
`app/services/schema_hint.py` 从 pydantic 模型反射生成，避免提示词和代码各写一份而漂移。

## 数据模型变更

`db/migrations/0002_m1_script.sql`，全部 `ADD COLUMN IF NOT EXISTS`，向后兼容：

- `projects`：`premise`、`episode_count`（>0）、`logline`
- `characters`：`role`、`personality`
- `episodes`：`end_hook`
- `shots`：`tags` JSONB
- `llm_calls`：`attempt`、`ok`、`error`、`prompt_sha`、`episode_id`（→ episodes，SET NULL）
- 新增索引：`ix_shots_importance`、`ix_llm_calls_episode`

`app/database.py` 启动时先跑 `schema.sql`，再按文件名顺序执行 `db/migrations/*.sql`，
用 `schema_migrations` 表记录已应用版本，全程持有 advisory lock。
初始化与迁移 SQL 文件通过 `no_parameters=True` 执行，保留 PostgreSQL 的 `%I` 和字面百分号，
避免 psycopg 将它们解释为参数占位符。带参的迁移版本登记仍使用正常的 SQLAlchemy 参数绑定。

代码侧用 SQLAlchemy Core `Table` 描述同一批表；测试用 SQLite 内存库 `metadata.create_all()`，
`tests/test_schema_parity.py` 逐表比对 SQL 与模型列名，防止两边漂移。

## HTTP 契约

统一错误格式沿用 M0：`{"error": {"code": "...", "message": "..."}}`。

| 接口 | 入参 | 输出 |
| --- | --- | --- |
| `POST /script/outline` | `title?`、`genre`、`premise`、`episode_count`、`style_notes?` | `project_id`、`drama_title`、`logline`、`characters[]`、`episodes[]`、`usage`、`attempts`、`warnings` |
| `POST /script/episode` | `episode_id` | `episode_id`、`episode_no`、`scenes[]`、`usage`、`attempts`、`warnings` |
| `POST /storyboard/split` | `episode_id` | `episode_id`、`shots[]`、`stats`、`usage`、`attempts`、`warnings` |

错误码：`VALIDATION_ERROR`（422）、`NOT_FOUND`（404）、`INVALID_REQUEST`（400，例如还没有剧本
就拆分镜）、`LLM_EXHAUSTED`（502，重试用尽）、`INTERNAL_ERROR`（500）。

`usage` 结构：`model`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`cache_hit_tokens`、
`cache_miss_tokens`、`cost_cny`、`cost_usd`、`calls`。
`stats` 结构：`shot_count`、`high_count`、`high_ratio`、`downgraded_shots`、
`render_modes`、`motion_presets`。

## 内容规则

| 规则 | 落点 |
| --- | --- |
| 画幅与每集目标时长 | projects 配置，默认 `16:9`、180 秒，贯通三个提示词 |
| 动态镜头范围 | `project_config.shot_count_range()`，平均 4～6 秒一镜；超量截断重排，不足触发重试 |
| 开头 3 秒内出钩子 | outline/episode 模板要求前 1–2 个 beat 落钩子 |
| 结尾留悬念 | `episodes.end_hook`，剧本最后一个 beat 回扣 |
| 对白短、口语化，单句 ≤20 字 | 模板硬要求；`rules.dialogue_length_warnings` 记 warning |
| visual_prompt 只写画面 | 模板禁止重复外貌、禁止出现文字、人物不贴边并留 15% 空间 |
| 外貌由 characters 表注入 | `prompts.characters_block(characters, with_appearance=False)` 有意不给外貌 |
| importance=high 才是重点镜头 | 仅高潮/情绪特写/打斗/冲击 |
| high ≤ 20% | `rules.high_limit()`；超限自动降级并写 `upgrade_reason` |
| 其余默认 `still_motion` | `rules.finalize_shots()` 强制 |
| motion_preset 八选一 | `push_in/pull_out/pan_left/pan_right/tilt_up/tilt_down/shake/static` |
| 内容合规 | 模板禁止真实人物、血腥暴力细节、色情内容 |

`finalize_shots()` 的顺序固定为：排序 → 超量截断 → 重排 `shot_no` → high 超限降级 →
非 high 强制 `still_motion` → tags 去重截断。降级和截断都会同时写 `warnings` 与
`shots.upgrade_reason`，便于回溯模型原始输出。

## 重试与失败语义

`chat_json` 最多尝试 `1 + max_retries` 次（默认 3 次）。每次失败都把原因（JSON 解析错误、
pydantic 字段错误、业务规则不满足）写进下一轮 prompt 的 `## 上一次输出不合法` 段落，
而不是原样重发。

- 网络错误、429、5xx：可重试，指数退避 `min(0.4 * 2^(n-1), 3.0)` 秒。
- 400/401/402/403/404/422：不可重试，立即抛 `LLMExhaustedError`。
- 空 `content`（DeepSeek 把非法 JSON 抹成空格）：按响应错误重试。
- 全部失败：路由层返回 502 `LLM_EXHAUSTED`，并带上 `attempts` 与最后一次错误摘要。

## 费用

`llm_calls.cost_estimate` 按 M0 约定存**美元**（`NUMERIC(14,6)`）。估算链路是：
拆分 usage 的命中/未命中 token → 按峰谷价格算 CNY → 除以 `USD_CNY_RATE`（默认 7.2）写库。
同一条记录还保存 `prompt_sha`、`attempt`、`ok`、`error`，便于按 prompt 去重和排查重试成本。

参考量级（离线 fixture，3 次调用）：prompt 8,000 token、completion 5,300 token，
约 ¥0.056（≈ $0.0078）。真实峰值价格随提示词长度线性增长。

## 测试

- `tests/test_llm_core.py`：JSON 提取、重试计数、非法 JSON→重试成功、重试耗尽、schema 错误重试、
  401 不重试、`llm_calls` 记账字段。
- `tests/test_deepseek.py`：`httpx.MockTransport` 断言请求体（URL、Bearer、`response_format`、
  `stream`）、状态码分类、空 content、usage 解析与成本换算。
- `tests/test_pricing.py`：模型别名归一、峰谷边界、混合 token 成本。
- `tests/test_outline.py` / `test_episode.py` / `test_storyboard.py`：落库、幂等、重试、降级、
  截断、字段合法性、视觉提示词不含外貌片段。
- `tests/test_rules.py`：镜头数上限、high 上限、降级原因、tags 清洗、枚举归一化。
- `tests/test_prompts.py` / `test_schema_parity.py`：模板占位符齐全、SQL 与模型列名一致。
- `tests/test_api.py`：三个接口的端到端链路与错误码。

`scripts/smoke_m1.py` 默认回放 `tests/fixtures/deepseek/*.json`，不联网；
`RUN_LIVE=1` 且设置 `DEEPSEEK_API_KEY` 时才真实调用，并打印 token 总量与费用估算。

## 假设与已知限制

1. 三个接口是同步的：单次调用通常 10–60 秒，未采用 M0 约定的 `task_id` 异步模型。
   等 M3 接入生图、单集耗时分秒级上升时再统一改成异步任务表。
2. 费用只记账不拦截。`BUDGET_LIMIT_USD` 目前未参与判断。
3. 提示词是中文的，模型输出也用中文；多语言短剧不在本里程碑。
4. SQLite 只用于测试与本地 smoke；生产路径仍要求 Postgres（JSONB、`gen_random_uuid()`、
   advisory lock 都依赖它）。
5. `shots.tags`、`dialogue_json` 的结构由 pydantic 定义，SQL 层不做结构校验。

## 验收

1. `make test` 全绿（本地等价命令：`python -m pytest`）。
2. `make lint` 通过（`ruff check .` + `ruff format --check .`）。
3. `python scripts/smoke_m1.py` 后库里应有：1 个 project、≥3 个 characters、3 个 episodes、
   第 1 集 shots 数在按目标时长推算的范围内，high 占比 ≤ 20%，`llm_calls` ≥ 3 条。
4. smoke 会打印本次 token 总量与费用估算（CNY 与 USD）。

2026-12-03 修复检查：139 项本地测试、服务代码与 smoke 脚本的 Ruff 规则和格式检查、
`uv lock --check`、SQLite 离线 smoke 均通过。离线产物为 1 项目、4 角色、3 集、15 镜头，
high 为 3/15；费用显示来自 fixture，不是真实账单。
真实 PostgreSQL 集成测试额外覆盖含 `%I`、`%s` 与字面百分号的迁移，验证只登记一次；
结构对照测试与应用共用 SQL 文件定位方式，兼容仓库和容器目录。
`test_smoke.py` 在同一数据库保留数据并连续运行两次，确认每轮验收只统计新项目及新增调用记录；
CI 同样在真实 PostgreSQL 上连续运行两次 smoke，保留已有产物。

完整容器验收：代码提交 `26218e9` 的
[GitHub Actions 47018451981](https://github.com/wxyskd-a11y/-AI-/actions/runs/47018451981)
全部通过，包含 139 项测试、2 项 PostgreSQL 集成测试、四服务健康启动、
连续两次 PostgreSQL 离线 smoke 和 API 重启后的健康检查。
本次未执行真实 DeepSeek 调用，未验证真实输出质量或实际账单；验收后仅补充文档记录。

## M1 补丁：画幅与时长配置

- 迁移 `0003_project_format.sql` 为 projects 新增非空字段：`aspect_ratio`（16:9/9:16，默认16:9）、
  `target_duration_sec`（正整数，默认180）、`content_mode`（original/fan，默认original）。
  已有行获得默认值，已有剧本、分镜和主外键保留。初始化重复执行仍由迁移版本表保护。
- `/script/outline` 允许省略这三个入参，写入项目；非法枚举、非正整数或 null 返回统一422。
  `/projects/{id}` 回显配置；`content_mode` 只作为标记存储，不改变提示词或增加发布功能。
- 大纲、剧本、分镜提示词共用项目配置；系统提示词中去掉固定画幅，样例构图也随画幅变化。
  16:9：横构图，主体可偏三分线，左右留出平移空间，上下留少量边距。
  9:16：竖构图，主体居中偏上，上下留出推拉和摇镜空间。
- 镜头范围下界为 `ceil(target_duration_sec / 6)`，上界为 `floor(target_duration_sec / 4)`。
  极短时长下至少一镜，上界不小于下界；这是文本规划估计，不校验或合成实际媒体时长。
  180秒为30～45镜，120秒为20～30镜；取消旧的固定60镜输出模型上限，校验、重试与截断均用项目范围。
  分镜输出 token 额度随镜头范围扩大，至少12000，按上界每镜500 token预留。
- high占比仍严格不超过20%，向下取整（不足5镜时可为0）；其余运镜枚举、无画面文字、短句口语对白等规则不变。
- 离线 smoke 可使用 `--aspect-ratio`、`--target-duration-sec`、`--content-mode`，使用按配置构造的
  合成 mock 响应（复用样例镜头、重排编号并替换构图描述），并断言三个提示词包含构图与动态镜头范围。
  mock usage沿用样例，不是当前文本的真实 token 数或账单。

本地验收：165项测试、Ruff与依赖锁检查通过。16:9/180秒 smoke为36镜，9:16/120秒为24镜，
二者构图、镜头范围与high占比检查通过。CI同样依次运行两种画幅的PostgreSQL smoke，
并新增旧项目迁移保留数据、默认值回填、枚举及非空约束的真实数据库回归检查。
未接入生图、配音、视频、发布或其他媒体能力，未执行付费模型请求。

完整验收记录：代码提交 `9092165` 的
[GitHub Actions 47023589614](https://github.com/wxyskd-a11y/-AI-/actions/runs/47023589614)
全部成功：165项测试、3项PostgreSQL集成测试（含旧记录回填与约束）、两种画幅的PostgreSQL
离线smoke、四服务健康启动和API重启。验收之后仅补充本记录，不改变运行代码。

# M2：配音与对象存储

M2 为 M1 已生成的分镜配音，上传私有 MinIO，并回写镜头时长、资产 URL、句级时间轴和调用成本。
配音默认使用确定性的 mock 音调，既不联网，也不产生费用。生图、视频、FFmpeg、字幕烧录、
真实人声服务和预算硬拦截不在本阶段。

## HTTP 契约

| 接口 | 入参 | 成功结果 |
| --- | --- | --- |
| `POST /voice/assign` | `project_id`、可选 `voices`（角色名到音色 ID） | 200，保留已有分配，支持手动覆盖 |
| `POST /voice/synthesize` | `episode_id` | 202，返回 `task_id`、当前状态和查询地址（`Location`） |
| `GET /voice/tasks/{task_id}` | UUID | 200，返回状态、结果、错误码和时间戳 |
| `GET /episodes/{id}/shots` | UUID | 200，保留原有分镜字段，并回显 `audio_url`、`duration_sec` 和 `status` |

错误采用统一结构。不存在的项目、剧集、任务返回 404 `NOT_FOUND`，缺少分镜、角色或音色
不合法时返回 400 `INVALID_REQUEST`，模型校验失败返回 422 `VALIDATION_ERROR`。

## 任务与存储

- `0004_voice_tasks.sql` 创建任务表。状态为 `queued`、`running`、`completed`、
  `partial_failed` 或 `failed`。同一集只允许一个排队中或运行中的任务。
- API 内的单个 Postgres worker 以创建时间顺序执行任务。数据库锁防止多个 API 进程同时消费。
  异常退出后，排队任务继续执行，运行中的任务标记 `VOICE_TASK_INTERRUPTED`。可手动重提，
  已成功保存的镜头仍可使用。全部镜头失败时任务记 `VOICE_SYNTHESIS_FAILED`，部分失败则仍返回已完成的镜头。
- 每个有声镜头输出一份 16 位 PCM WAV。先旁白，再对白，句间默认留 0.25 秒静音。
  镜头时长是音频时长加 0.5 秒，最低 2 秒。无声镜头默认 4 秒，无音频 URL。
- MinIO 使用路径式请求和 SigV4 认证，首次遇到桶不存在时建桶并重试上传。
  对象键包含项目、集号和镜号，重跑会复用相同键。数据库存 `s3://桶/键`，以及 `shot_audio`
  资产的句级时间轴。该地址由有权限的对象存储客户端读取。
- 每次 TTS 尝试写入 `llm_calls`，使用文本字数和美元费用估算。单句最多尝试 3 次。
  单次重配音失败时保留该镜头原有音频和下游状态，把失败写入任务结果并增加镜头重试计数。
  显式重跑会再次合成和记账。

## 验收

- `make test` 覆盖音色分配、拼接时间、SigV4、任务提交与查询、失败状态和恢复。外部调用使用 mock。
- `make smoke-m2` 需要运行中的 Compose，使用离线剧本数据与 mock 配音，实测 Postgres 排队、
  HTTP 查询、计费记录、MinIO 上传和 WAV 读回。GitHub Actions 会运行此检查。
- 后续补充真实免费人声适配器（`app/providers/tts/edge.py`，`TTS_PROVIDER=edge`）：
  - 新增依赖理由：`edge-tts`（`7.4.2`），提供免费的 Microsoft Edge 中文神经语音流，免 API Key、零计费，适合个人二创动态漫。
  - 2026-12-04 通过 `edge-tts --list-voices` 实测核对并内置 8 个中文音色（优先自动分配 6 个标准普通话音色：`zh-CN-XiaoxiaoNeural`、`zh-CN-YunxiNeural`、`zh-CN-XiaoyiNeural`、`zh-CN-YunjianNeural`、`zh-CN-YunxiaNeural`、`zh-CN-YunyangNeural`（默认旁白），另含 `zh-CN-shaanxi-XiaoniNeural`、`zh-CN-liaoning-XiaobeiNeural` 供手动覆盖）。
  - 支持常见中文情绪标签映射微调 `rate`/`pitch`，并通过容器内 FFmpeg 将 MP3 转为 16 位单声道 24 kHz PCM WAV，与 `concat_wav` 和 M4 无缝兼容；单元测试全量 mock，不依赖外网，`.env.example` 默认仍保持 `TTS_PROVIDER=mock`。

---

# M3：角色参考图与分镜生图

M3 为项目角色提供「参考图上传 + AI 定妆图生成」双轨能力，并为 M1 分镜异步生成静态画面上传至 MinIO，回写 `characters.ref_image_url`、`shots.image_url`、`shots.status`、`assets` 与 `llm_calls`。
本阶段支持二创动态漫工作流（如明日方舟二创，通过 `content_mode="fan"`、立绘上传、多图参考与 `style_notes` 通用机制承载，不在代码内硬编码特定版权 IP）。
FFmpeg 运镜、字幕烧录、单集成片导出、AI 视频生成与预算硬拦截不在本阶段。

## Gemini 生图接入确认（2026-12-03 核对官方文档）

写 `app/providers/image/gemini.py` 前核对 `ai.google.dev` Gemini API 文档与定价页：

| 项 | 确认结果 |
| --- | --- |
| REST 端点 | `POST {GEMINI_BASE_URL}/v1beta/models/{GEMINI_IMAGE_MODEL}:generateContent`（默认 `https://generativelanguage.googleapis.com`） |
| 鉴权头 | `x-goog-api-key: <GEMINI_API_KEY>` |
| 默认模型 | `gemini-2.5-flash-image`（可通过环境变量 `GEMINI_IMAGE_MODEL` 切换至更新版本） |
| 多图参考输入 | `contents[0].parts[]` 交替传入文本说明与 `{"inlineData": {"mimeType": "...", "data": "<base64>"}}` |
| 输出与画幅配置 | `generationConfig: {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9" 或 "9:16"}}` |
| 响应解析 | 从 `candidates[0].content.parts[]` 提取 `inlineData`（兼容 `inline_data`）base64 字节流并校验真实文件头与宽高 |
| 费用估算 | `gemini-2.5-flash-image` 付费档约输入 $0.30 / 1M token、图像输出 $30.00 / 1M token（1K 图约 1,290 output token ≈ $0.039/张）；响应缺少 `usageMetadata` 时按单张回退价记账 |

## HTTP 契约

| 接口 | 入参 | 成功结果 |
| --- | --- | --- |
| `PUT /characters/{character_id}/ref-image` | `image_base64`（支持 `data:` 前缀）、可选 `content_type` | 200，校验 PNG/JPEG/WEBP 魔数与 ≤10MB，上传 MinIO 并写 `characters.ref_image_url` |
| `POST /image/character-refs` | `project_id`、可选 `character_ids`、可选 `overwrite`（默认 `false`） | 202，返回 `task_id` 与 `Location: /image/tasks/{task_id}`；默认保留已上传/已生成参考图 |
| `POST /image/generate` | `episode_id`、可选 `shot_nos`、可选 `overwrite`（默认 `true`） | 202，返回 `task_id` 与 `Location: /image/tasks/{task_id}` |
| `GET /image/tasks/{task_id}` | UUID | 200，返回任务类型、状态、结果、错误码和时间戳 |
| `GET /projects/{project_id}` | UUID | 200，角色列表新增回显 `ref_image_url` 与 `voice_id` |
| `GET /episodes/{episode_id}/shots` | UUID | 200，镜头列表新增回显 `image_url` |

错误沿用统一 `ErrorResponse`：不存在返回 404 `NOT_FOUND`；参数/图片格式非法返回 400 `INVALID_REQUEST`；对象存储不可达返回 502 `STORAGE_ERROR`；模型校验失败返回 422 `VALIDATION_ERROR`。

## 提示词组装与二创一致性规则

- **出场角色识别**：从 `shots.visual_prompt` 按角色名长度降序扫描并掩码已匹配片段，避免短名误匹配，再补充 `dialogue_json[].speaker`；稳定顺序最多取前 4 名带参考图角色传给 `ImageProvider`（超出写 `warnings`）。
- **参考图降级容错**：若某角色 `ref_image_url` 对应的 MinIO 对象读取失败，记录 `warning` 并退回纯文本 `appearance_prompt`，不中断整集任务。
- **二创模式（`content_mode="fan"`）**：自动追加强一致性约束（严格保持参考图角色的发色、瞳色、耳/角/尾等种族特征与服装配件）；配合项目 `style_notes`、画幅构图与 15% 边缘安全区（为 M4 FFmpeg `motion_preset` 预留裁切空间）以及禁止画面文字/字幕/气泡/水印硬约束。

## 任务、存储与 M2 协同

- `0005_image_tasks.sql` 新增 `image_tasks` 表（`task_type IN ('character_refs', 'episode_shots')`），对同项目的活跃 `character_refs` 任务与同集的活跃 `episode_shots` 任务分别建唯一部分索引去重。
- 独立 `ImageWorker` 使用 Postgres advisory lock（`730003`）与 `VoiceWorker`（`730002`）并行运行，互不阻塞；异常退出恢复时将遗留 `running` 任务标记 `IMAGE_TASK_INTERRUPTED`。
- 单张生图最多尝试 3 次（指数退避）；429/5xx/网络异常可重试，400/401/403/安全拦截不重试。部分镜头失败时任务为 `partial_failed`，全部失败为 `failed`（`IMAGE_GENERATION_FAILED`）。
- 对象键：`projects/{project_id}/characters/{character_id}/ref.{ext}` 与 `projects/{project_id}/episodes/{episode_no:03d}/images/shot_{shot_no:03d}.{ext}`；`ObjectStorage` 协议新增 `read(key)`。
- **M2/M3 并发安全**：生图成功将 `shots.status` 从 `pending`/`failed`/`audio_done` 推进至 `image_done`（不回退 `rendered`）；M2 与 M3 对 `shots.cost` 均采用 `COALESCE(cost, 0) + delta` 累加，不互相覆盖清零，明细账单统一留存于 `llm_calls`（`purpose` 为 `character_ref` / `shot_image` / `tts`）。

## n8n 自动工作流编排顺序（M1 → M2 ∥ M3）

1. `POST /script/outline`（`aspect_ratio="16:9"`, `content_mode="fan"`, 填二创 `style_notes`）→ `POST /script/episode` → `POST /storyboard/split`
2. 角色初始化：`POST /voice/assign`；如有现成角色立绘则循环调用 `PUT /characters/{id}/ref-image`；调用 `POST /image/character-refs`（`overwrite=false`）并轮询 `GET /image/tasks/{id}` 补齐其余角色定妆照
3. 并行媒体生产：分支 A `POST /voice/synthesize` + 轮询 `/voice/tasks/{id}`；分支 B `POST /image/generate` + 轮询 `/image/tasks/{id}`
4. 汇聚核对：`GET /episodes/{episode_id}/shots` 获取完整 `image_url`、`audio_url`、`duration_sec`、`motion_preset`、`render_mode`，交由下一阶段 M4 渲染合成

## 验收与假设

- 零新增第三方依赖（纯标准库实现确定性 PNG 编码与 PNG/JPEG/WEBP 头部解析，`uv.lock` 保持不变）。
- `make test` 覆盖图片编解码、`MockImageProvider`、`GeminiImageProvider`（`httpx.MockTransport`）、Prompt 组装器、立绘上传与覆盖清理、异步队列与崩溃恢复、M2+M3 互操作性及完整 HTTP 路由。
- `make smoke-m3`（及 CI）在真实 Postgres + MinIO 上使用 `content_mode="fan"` 与 `16:9` 跑通立绘上传、缺失角色定妆生成、整集分镜生图及 MinIO PNG 读回校验。
- 假设与限制：默认 `IMAGE_PROVIDER=mock` 不联网也不产生真实费用；真实 Gemini 出图质量与账单需在具备 `GEMINI_API_KEY` 环境下设 `IMAGE_PROVIDER=gemini` 另行实测。

---

# M4：FFmpeg 动态漫、字幕与成片编排

## 范围与默认值

以已生成的 M1 分镜、M2 WAV 和句级时间轴、M3 图片为输入。输出一集 MP4 和独立 SRT。
新建项目默认采用 16:9、1920×1080。显式 9:16 项目默认 720×1280，两种画幅均接受显式清晰度。渲染以项目存储的画幅和清晰度为准，使用 24 fps H.264 视频和 48 kHz 单声道 AAC。
所有镜头使用静图，支持 M1 的八种 `motion_preset`。标为 AI 视频的镜头也使用静图运镜。
不接入真实 AI 视频、背景音乐、音效或发布功能。实际片长取镜头时长之和，不强行拉伸到 M1 目标片长。

## HTTP 契约

| 接口 | 输入 | 结果 |
| --- | --- | --- |
| `POST /render/episode` | `episode_id` | HTTP 202、`task_id`、状态、`Location` |
| `GET /render/tasks/{task_id}` | 任务 UUID | HTTP 200，状态、最近更新时间、结果或错误码 |

结果包含 `video_url`、`subtitle_url`、`width`、`height`、`fps`、`duration_sec`、
`shot_count`、`subtitle_count`。缺少分镜、图片、有台词却无配音或缺失 M2 时间轴返回
400 `RENDER_INPUT_NOT_READY`。剧集或任务不存在返回 404；输入结构非法返回 422。
有活跃配音或生图任务时渲染返回 409 `EPISODE_BUSY`。渲染排队及执行期间，
该集的重新拆分镜、配音和分镜生图也返回 409。

## 渲染和持久化

- `0006_render_tasks.sql` 新增任务表，同一集有且仅有一个活跃任务，重复提交复用任务 ID。
  单独的 Postgres 锁驱动 M4 worker。意外退出时，遗留运行中任务标为
  `RENDER_INTERRUPTED`，排队任务保留。用户可提交新任务重试。
- 镜头按 `shot_no` 顺序拼接，缩放裁剪后应用推、拉、平移、摇移、抖动或静止。
  镜头时长向上对齐到输出帧，至少覆盖现有音频。无声镜头使用静音，缺少时长时默认 4 秒。
- 句级时间来自 M2 `shot_audio.meta_json.segments`。每个镜头在本地 FFmpeg 用 ASS 烧录字幕，
  再按全片帧偏移生成 SRT。逐镜头音频重采样并补静音到精确帧长，合并后一次编码为 AAC。
- 上传 MP4 和 SRT 都成功后，事务写入 `episode_video`、`episode_subtitle` 资产与任务结果，
  并将剧集和镜头标记为 `rendered`。数据库只存 URL 和元数据。失败保留原始镜头和既有成片。
  每个任务使用单独的对象路径；如果上传或最终数据库提交中断，可能留下未登记对象。
- 默认限制单集 240 镜或 900 秒、输出 MP4 256 MiB。采用本地临时目录和固定 FFmpeg 参数，
  单条命令最长 180 秒，渲染阶段在镜头边界检查 25 分钟总预算。
- 依赖理由：容器添加 FFmpeg（H.264/AAC 编码、运镜、叠字幕）和 Noto Sans CJK（中文字幕字形）。
  Python 层沿用已锁定依赖，无新增包。

## n8n 与验收

- `workflows/m4-episode.json` 支持一句设定从 M1 开始，也支持传已有分镜的 `episode_id`。
  新项目先生成剧本、镜头和角色参考图，再提交 M2 配音和 M3 生图。两个 worker 可并行执行。
  轮询成功后才提交成片；上游部分失败、全部失败或超时会停止并记录在本次执行。
- `make test` 包含任务去重、错误码、输入保护和失败恢复，以及本机可用 FFmpeg 时的双画幅、
  八种运镜、帧长、音轨和字幕烧录测试。
- `make smoke-m4` 在容器中用样本文本和 mock 媒体运行真实 FFmpeg，经 Postgres 异步任务渲染，
  从 MinIO 读回 MP4 和 SRT，并用 ffprobe 核对编码与片长。CI 包含该步骤和 n8n 导入检查。

本地验收：240 项测试通过，Ruff 与依赖锁检查通过。使用 M1 fixture、M2/M3 mock 和真实 FFmpeg
完成一次 SQLite 与内存对象存储的全链路演练。竖屏样片为 2 镜、7.042 秒，MP4 为 H.264/AAC。
n8n 工作流已通过 JSON、节点连接、输入与错误分支的本地检查。容器验收及实际 n8n 导入待运行。

---

# M5：关键镜头短片与混合成片

## 范围和默认值

M5 以 M3 定稿分镜图为首帧，为 M1 指定的 `high` 且 `ai_video` 镜头生成短片。
按镜号取前 `min(floor(镜头数 × 20%), 12)` 镜。每镜请求时长按配音后的镜头时长计算，
限制在 1～8 秒，缺失时长时请求 4 秒。M4 仍可直接渲染静图流程，M5 为可选项。
适配器只提供本地 `mock`，模拟图转视频输出。此阶段没有接真实视频厂商、预算硬拦截、人声 TTS 和发布。

## HTTP 与任务

| 接口 | 输入 | 结果 |
| --- | --- | --- |
| `POST /video/generate` | `episode_id`、可选 `overwrite`（默认 `false`） | 202，返回 `task_id`、状态和 `Location` |
| `GET /video/tasks/{task_id}` | UUID | 200，返回逐镜结果、费用、警告和任务错误码 |

剧集或任务未知返回 404，请求体非法返回 422，缺少分镜返回 400，与同集渲染、配音、生图
冲突或重复任务参数不一致时返回 409 `EPISODE_BUSY`。没有合格镜头时任务正常完成，结果为空。
迁移 `0007_video_tasks.sql` 增加数据库队列，活跃任务按集去重。worker 使用独立 Postgres 锁。
中断的运行中任务标为 `VIDEO_TASK_INTERRUPTED`，排队任务保留，可手动重新提交失败任务。

## 存储、费用与回退

- `VideoProvider` 返回 MP4 与可用计费用量。每镜最多尝试 3 次，仅重试适配器标为可重试的错误；
  成功和失败均记入 `llm_calls`（`purpose=shot_video`），费用加到镜头原有成本。
  默认只复用已有短片，不重复调用；显式覆盖失败时保留旧片与出错信息。
- 输出经 FFprobe 校验画面流、宽高和时长，上传至
  `projects/{project_id}/episodes/{episode_no}/videos/{task_id}/shot_{shot_no}.mp4`。
  数据库写入 `shots.video_url` 和 `shot_video` 资产；重做分镜图成功会清掉旧短片的当前引用。
  历史短片对象仍可按原任务查阅。
- M4 在合格镜头优先使用该短片。缺失、对象读取失败或解码失败，回退 M3 静图及 M1 运镜。
  画面按项目画幅缩放裁切并规范为 24 fps，裁切过长视频，冻结最后一帧补齐短视频。
  外部源短片音轨不参与成片，保留 M2 配音与 M4 字幕。成片结果回报 `video_shot_count`
  和 `fallback_shot_nos`，用于区分本次实际播放的视频镜头。
- n8n 可传 `upgrade_key_shots: true`；放在 M2/M3 两路完成之后、M4 提交之前。
  视频任务失败或部分失败时继续渲染；等待超时时停止，避免把仍在运行的升级当作已完成。

## 验收

沿用 FFmpeg、FFprobe 和现有 Python 依赖，无新增依赖。CI 运行 `make smoke-m5`，
在真实 Postgres、MinIO 和 FFmpeg 上验证五镜混合成片、短片读回、费用日志和工作流导入。
本机容器验证待执行。

本地验收：246 项 pytest 测试、Ruff 规则和格式、依赖锁检查通过。离线 smoke 生成 17.375 秒
的竖屏样片，五个镜头中仅一镜使用 mock 短片。另验证了短片损坏时整集仍能用静图完成。
n8n 的可选分支、失败回退和图连通性已静态检查。

2026-12-04 本机 Docker 容器验收（提交 `0a7e5c8`）：四服务健康启动、Ruff 与 246 项容器内测试、
3 项真实 Postgres 集成测试（11 张表、6 条迁移 `0002`～`0007`）、`smoke_m4.py`（2 镜 7.042 秒）、
`smoke_m5.py`（5 镜含 1 镜视频 17.375 秒）、`workflows/m4-episode.json` 实际导入 `n8n` 容器、
以及 `drama-api` 重启幂等检查全部通过。

---

# M6：硬规则机审、预算门禁与人工审批卡点

## 范围

M6 提供零额外付费 API 成本的本地硬规则自动质检与人工审批门禁，覆盖三个生产关口：`script`（剧本与分镜）、`images`（分镜静图）与 `final`（MP4 成片与 SRT 字幕）。不引入外部付费审图/审稿大模型，不新增第三方 Python 依赖。

## 数据模型（`db/migrations/0008_reviews.sql`）

新增 `reviews` 表，记录 `id`、`project_id`、`episode_id`、`stage`（`script`/`images`/`final`）、`auto_status`（`pass`/`warn`/`fail`）、`decision`（`pending`/`approved`/`rejected`）、`issues_json`、`metrics_json`、`reviewer_note`、`flagged_shots`、`decided_at`、`created_at`、`updated_at`，按 `(episode_id, stage, created_at)` 与 `(project_id, stage)` 建索引。

## HTTP 契约

| 接口 | 入参 | 成功结果 |
| --- | --- | --- |
| `POST /review/run` | `episode_id`、`stage`、可选 `blocked_terms`、`require_manual_approval`（默认 `true`）、`unit_image_cost_usd` | 200，落库并返回 `ReviewResponse`（含 `auto_status`、`decision`、`issues`、`metrics`、`flagged_shots`） |
| `POST /review/{review_id}/decision` | `decision`（`approved`/`rejected`）、可选 `reviewer_note`、`flagged_shots`、`force`（默认 `false`） | 200，更新审批状态与审计备注；`final` 阶段同步推进 `episodes.status` |
| `GET /review/{review_id}` | UUID | 200，返回单条审查记录 |
| `GET /episodes/{episode_id}/reviews` | UUID、可选查询参数 `stage` | 200，返回剧集状态、`latest_by_stage` 摘要及完整审查历史 |

错误码沿用统一 `ErrorResponse`：不存在返回 404 `NOT_FOUND`；缺少前置剧本/分镜返回 400 `INVALID_REQUEST`；对 `auto_status="fail"` 未带 `force=true` 审批通过返回 400 `REVIEW_FAILED_CANNOT_APPROVE`；`force=true` 未写备注返回 400 `REVIEW_NOTE_REQUIRED`。

## 三段硬规则清单

1. **`script`（M1 后、生图前）**：内置违禁词 + 自定义 `blocked_terms` 扫描、对白说话人必须在 `characters` 名单内、单句对白超 20 字警告、画面提示词含文字/水印词警告、镜头数范围与 `high ≤ 20%` 复核、**`BUDGET_LIMIT_USD` 预算门禁**（已花费 + 未生图预计费用超限记 `BUDGET_EXCEEDED`、达 80% 记 `BUDGET_NEAR_LIMIT`）、二创模式 `style_notes` 提示。
2. **`images`（M3 后、渲染前）**：校验每镜 `image_url` 存在且从 MinIO 可读、文件体积与头魔数有效、短边 ≥ 120px、实际宽高比与项目 `aspect_ratio` 误差 ≤ 5%、纯标准库 PNG 单色/纯黑坏图检测（`IMAGE_SOLID_COLOR`）、二创模式出场角色参考立绘缺失警告；坏镜镜号自动汇总至 `flagged_shots`，可直接传给 `POST /image/generate` 局部重绘。
3. **`final`（M4/M5 渲染后）**：校验最新 `episode_video` 与 `episode_subtitle` 资产可读、MP4 ≤ 256 MiB、FFprobe 校验视频/音轨/分辨率画幅与时长（≤ 900s）、SRT 逐段格式与时间重叠检测（`SUBTITLE_OVERLAP`），并为 `content_mode="fan"` 自动生成二创合规声明发布清单。

## 验收

- `make test` 覆盖三段硬规则、预算超限拦截、纯黑坏图/画幅错配检出、SRT 字幕重叠、`fail` 防误批与强制审批留痕及全部 HTTP 接口。
- `make smoke-m6`（已加入 CI）在真实 Postgres + MinIO + FFmpeg 上完整串联 M1→script 审查→M2/M3→images 审查→M4 渲染→final 审查与人工审批。

---

# M7：分层立绘合成器（Puppet 模式 MVP）

## 范围与新增依赖

M7 为项目增加 `render_style="puppet"` 分层合成模式，用于生产「无人物背景板 + 透明底角色官方立绘差分 + 分色字幕」的二创动态漫。原有 `render_style="full_image"` 行为保持完全兼容。

- **新增依赖**：`pillow>=11,<13`（已锁入 `uv.lock` 与 `requirements.txt`），用于 RGBA 透明立绘解码、缩放、边界裁剪 alpha 合成与半调网点叠加，避免手写复杂 FFmpeg `overlay` 表达式。

## 数据模型（`db/migrations/0009_puppet.sql`）

- `projects` 增加 `render_style`（`'full_image'` / `'puppet'`，默认 `'full_image'`）
- `characters` 增加 `subtitle_color`（可空 `#RRGGBB`）
- `shots` 增加 `shot_type`、`background_key`、`layers_json`、`transition_in`（`cut`/`fade_black`/`flash`）、`overlay`（`none`/`halftone`）
- 新增 `character_sprites` 表（按 `(character_id, expression, view, variant)` 唯一）与 `scene_backgrounds` 表（按 `(project_id, key)` 唯一）

## HTTP 契约

| 接口 | 说明 |
| --- | --- |
| `PUT /characters/{character_id}/sprites/{expression}` | 上传角色透明底立绘（`view`: `front`/`back`，`variant`: `base`/`mouth_open`/`eyes_closed`；可选 `auto_cutout` 调用 `REMBG_BIN i -m isnet-anime` 抠图、`outline_px` 白色贴纸描边、`trim_transparent` 裁切透明边距） |
| `GET /characters/{character_id}/sprites` | 列出角色已上传立绘 |
| `PATCH /characters/{character_id}/style` | 设置角色字幕颜色 `#RRGGBB` |
| `PUT /projects/{project_id}/backgrounds/{key}` | 上传场景背景板 |
| `GET /projects/{project_id}/backgrounds` | 列出项目已上传背景板 |
| `PATCH /episodes/{episode_id}/shots/{shot_no}/puppet` | 调整单镜分层排布（渲染进行中返回 409） |

分层字段 `layers[].steady` 默认为 `false`。设为 `true` 时，该层入场结束后保持位置和尺寸固定。表情、口型和眨眼仍按时间轴切换。

## 合成与渲染

- `render_tasks._read_timeline` 识别 `shot_type="puppet"` 镜头：不再要求 `shots.image_url`，改为校验背景板与出场角色立绘存在，并结合 M2 `assets.meta_json.segments` 生成句级 `PuppetCue` 与带说话人颜色的 `Caption`。
- `compositor.encode_puppet_segment` 逐帧合成 RGBA 画面（入场 `ease_out_back` 滑入/升起、待机呼吸、说话弹跳、WAV RMS 驱动 `mouth_open` 口型、周期眨眼、`panic`/`angry` 抖动、角落半调网点、`fade_black`/`flash` 淡入），通过 `pipe:0` 直接流式送入 FFmpeg 编码 H.264，复用 M4 字幕烧录与音频拼接。
- `render_media.make_ass` 为带 `color` 的字幕自动生成加粗加厚描边的独立 ASS Style（`#RRGGBB` 转为 `&H00BBGGRR`）。

---

## 角色部件分层

`0011_character_rigs.sql` 按角色与视角保存共用画布尺寸和部件描述。PNG 用内容摘要命名后写入 MinIO，数据库记录图片 URL、绘制顺序、父部件和变换中心。

| 接口 | 用途 |
| --- | --- |
| `PUT /characters/{character_id}/rigs/{view}` | 批量上传部件 PNG，`view` 为 `front` 或 `back` |
| `GET /characters/{character_id}/rigs/{view}` | 查询部件和画布，尚未上传返回 404 |
| `PATCH /episodes/{episode_id}/shots/{shot_no}/puppet` | 在角色图层内设置 `use_rig`、`part_motion` |
| `POST /render/episode` | 提交既有异步渲染队列 |

部件可选 `mouth_open_image_base64`，与闭嘴图共用尺寸和枢轴。上传校验尺寸与透明度，记录两个对象 URL。
渲染用带说话人标记的配音起止时间及逐帧 RMS 识别有声段，使用不同的开口和闭合阈值。
部件关键帧继续生效，嘴型换图时子部件继承头部变换。

同一视角允许 1 至 8 个部件，PNG 共用画布，最长边 2048 像素，总大小上限 12 MiB。数组按从后往前绘制，`pivot_x` 和 `pivot_y` 取画布的 0 到 1，父部件可以在任意绘制位置。部件尺寸不一致返回 400，父链循环和重复部件名返回 422。镜头引用未知部件时返回 400。仍被镜头关键帧引用的部件须先更新镜头再移除。

`part_motion` 的键为部件名，值为按时间严格递增的关键帧数组。时间以秒为单位，`x` 和 `y` 为画布宽高比例，正 `rotation` 为顺时针角度，`scale_x` 和 `scale_y` 默认为 1。关键帧之间做缓入缓出插值，子部件继承父部件的变换。使用 `steady: true` 可让角色外层保持稳定，部件继续按关键帧播放。只设置 `use_rig: true` 可以渲染静止的多部件角色。

---

# M8：AI 批量立绘差分、BGM/音效自动闪避、1080p 与 Skit 剧本模板

## 数据模型（`db/migrations/0010_puppet_audio_and_style.sql`）

- `projects` 增加 `style_ref_url`、`bgm_url`、`bgm_volume`（默认 `0.20`）、`output_resolution`（`720p`/`1080p`，默认 `720p`）、`script_format`（`serial`/`skit`，默认 `serial`）
- `shots` 增加 `sfx_json`（音效 key 数组）
- 新增 `sprite_tasks` 表及对应 `SpriteWorker`（advisory lock `730006`），同角色同时仅允许一个活跃立绘生成任务

## HTTP 契约

| 接口 | 说明 |
| --- | --- |
| `PUT /projects/{project_id}/style-ref` | 上传项目画风参考图 |
| `PUT /projects/{project_id}/bgm` | 上传项目 BGM（WAV/MP3/OGG/M4A）及音量 |
| `PUT /projects/{project_id}/sfx/{key}` | 上传自定义音效 |
| `PATCH /projects/{project_id}/settings` | 调整 `render_style` / `output_resolution` / `script_format` / `bgm_volume` / `style_notes` |
| `POST /characters/{character_id}/sprites/generate` | HTTP 202，异步按「画风参考 + 角色参考 + 基准立绘」生成多表情/口眼差分并可选自动 `rembg` 抠图描边 |
| `GET /puppet/sprite-tasks/{task_id}` | 查询立绘生成任务状态与费用结果 |

## 音视频与提示词增强

- **多轨混音（`app/services/audio_mix.py`）**：内置 6 种程序化合成喜剧音效（`pop`、`boing`、`shock`、`sparkle`、`whoosh`、`bonk`），支持与自定义音效、人声轨及 BGM 混音；BGM 经 `sidechaincompress` 随人声自动闪避压低并经 `alimiter` 防削波。
- **1080p 与锚点**：`resolution_for(aspect, output_resolution)` 支持 `1920×1080` / `1080×1920`，`make_ass` 按短边比例缩放字号与描边；`CharacterLayer.anchor` 支持 `auto`（宽半身自动贴底、高全身站立）、`stand`、`flush`。
- **提示词与音色**：`script_format="skit"` 自动启用 `outline_skit.md` / `episode_skit.md`；`render_style="puppet"` 分镜自动启用 `storyboard_puppet.md`；`EdgeTTSProvider` 额外开放 `ja-JP-NanamiNeural`、`ja-JP-KeitaNeural` 两个实测可用的日语神经音色。
- **GPT-SoVITS WebAPI v2 适配器（`app/providers/tts/gptsovits.py`）**：`TTS_PROVIDER=gptsovits` 对接本地 `api_v2.py`（`POST /tts` + 可选 `/set_gpt_weights` & `/set_sovits_weights`），从 `GPTSOVITS_VOICES_JSON`（文件路径或内联 JSON，模板见 `gptsovits_voices.example.json`）读取各角色参考音频与语种配置，并将输出音频标准化为 16-bit 24 kHz 单声道 WAV 无缝接入 M2/M4/M7 时间轴。



## 成片 AI 审查与人工签审

- 启用 `FINAL_REVIEW_ENABLED` 后，渲染 worker 在确认 MP4 与 SRT 已上传的同一个数据库事务中创建审查任务。任务以渲染 ID 为主键，报告、失败码和人工意见单独持久化；视频仍从 MinIO 读取。
- AI 使用 Gemini 视频理解与结构化输出，检查画面、对白、字幕、节奏和连续性。任务由后台 worker 运行；返回格式异常时最多重试两次，每次调用记录 token。大文件采用 FFmpeg 压缩副本，视频和字幕摘录会发送到 Gemini。
- 有合格的 AI 报告才进入 `awaiting_human`。人工可选择 `approved` 或 `changes_requested`；退回必填原因。人工决定仅适用于最新且已完成的渲染版本，旧版本、排队中和 AI 失败的任务不接受签审。
- `GET /final-review` 提供审核台，`GET /final-review/jobs/{render_id}` 返回完整记录，`POST /final-review/jobs/{render_id}` 提交已有版本或重试失败任务，`POST /final-review/jobs/{render_id}/decision` 只记录人工决定。

### Windows CapCut 本地交接

- 整集渲染在任务入队时持久化 `edit_mode`。`direct` 在粗剪后直接进入 AI 审查，`capcut` 进入 `awaiting_edit`，等待精剪交回或显式跳过。省略参数时由 `CAPCUT_DEFAULT_EDIT` 决定。
- `GET /final-review/capcut/pending` 仅返回仍是当前版本、等待精剪且尚未交接的粗剪。Windows 程序经环回 API 取得逐镜画面、对白、可用的 BGM 和音效及 SRT。索引注册成功后通过 `POST /final-review/capcut/{render_id}/imported` 记账。同版本交接以渲染 ID 幂等，CapCut 运行时先暂存。模板为 CapCut 9.9 Windows 本地草稿结构。
- `POST /final-review/capcut/{render_id}/export` 接收 `video/mp4`，上限 256 MiB，检查文件、时长和画幅。有效导出另存为新渲染版本，重新排入 AI 审核。相同视频重复提交幂等，过时粗剪拒绝新提交。精剪版使用视频中的字幕，便于 AI 审查实际时间点。
- `scripts/capcut_export_watcher.py` 监听本机 CapCut 导出目录（默认 `~/Videos/AI短剧导出`），在 MP4 写入稳定且校验 `ftyp` 头后，按文件名 UUID、剧名或唯一 `awaiting_edit` 任务自动提交到 `POST /final-review/capcut/{render_id}/export`，以文件 SHA-256 去重并轮询记录新版本直至 `awaiting_human`。
- 配乐阶段使用 OpenTracks（原 DOVA-SYNDROME）官方搜索和曲目下载。`PUT /episodes/{episode_id}/dova-bgm` 绑定下载音频到项目，并在对象素材记录保存曲目、作者、链接和许可证链接。n8n 在渲染前接入该素材。

---

## 明日方舟二创混合架构（PRTS 平台导入 + 混合渲染）

- **外部素材源抽象（`app/providers/asset_source/`）**：定义 `AssetSourceProvider` 接口与 `PRTSAssetProvider`（`source="prts"`），仅允许访问 `https://prts.wiki/api.php` 与 `https://media.prts.wiki/...`（禁用重定向、体积上限 12 MiB、解析校验图片格式），避免任意 SSRF。
- **导入与差分扩展接口（`app/routers/asset_import.py`）**：
  - `GET /assets/sources/{source}/search`：按干员名或 AVG 背景关键词检索 PRTS 文件候选。
  - `POST /characters/{character_id}/import-sprite`：拉取干员基准立绘（支持 `e0`/`e2`/`skin` 阶次与 `e2→e0` 回退），同步写入 `character_sprites` 与 `characters.ref_image_url`，在 `assets` 记录 `platform_sprite_import` 出处，并按 `auto_expand_sprites` 自动入队 `sprite_tasks`（`overwrite=false`，保留 PRTS 基准图并由 AI 扩展多表情与 `mouth_open`/`eyes_closed`）。
  - `POST /projects/{project_id}/backgrounds/{key}/import` 与 `POST /projects/{project_id}/import-assets`：单张或批量导入 PRTS AVG 背景与角色立绘，记录 `platform_background_import` 出处。
- **混合渲染与提示词**：`content_mode="fan"` 在大纲与剧本阶段注入《明日方舟》世界观及 PRTS 官方干员代号约束；`storyboard_puppet.md` 区分普通镜头（`shot_type="puppet"`）与重点镜头（`importance="high"` 可选 `shot_type="full_image"`）；`image_service.generate_episode_images` 在未显式传 `shot_nos` 时自动跳过 `shot_type="puppet"` 镜头（`source="skipped_puppet"`），仅对 `full_image` 重点镜头调用 Gemini。
- **n8n 编排**：新增 `workflows/arknights-fan-episode.json`（Webhook `arknights-fan-episode`），默认 `16:9` / `1080p` / `target_duration_sec=180`（3 分钟，30～45 镜、4～7 场景） / `content_mode="fan"` / `render_style="puppet"` / `cg_mode="chatgpt_plus"` / `edit_mode="capcut"`，串联热梗库注入（`/data/memes.json`）、DS 大纲、Gemini 台词、分镜热梗逐字校验、PRTS 批量导入、DOVA-SYNDROME BGM 绑定、配音与 CG 分流及混合渲染。

---

## 分阶段 LLM（DeepSeek + Gemini）与 ChatGPT Plus CG 工作流

### 分阶段文本模型路由
- 新增 `app/providers/llm/gemini.py`（`GeminiLLMProvider`），经 `POST {GEMINI_BASE_URL}/v1beta/models/{GEMINI_TEXT_MODEL}:generateContent` + `x-goog-api-key` + `responseMimeType="application/json"` 调用 Gemini 文本模型（2026-12-06 实测确认 `gemini-3.1-pro-preview` 与 `gemini-3.5-flash` 可用，`gemini-2.5-pro/flash` 已对新用户下线），自动过滤 `thought: true` 分片并计入 `thoughtsTokenCount`。
- 新增配置项 `OUTLINE_LLM_PROVIDER`（默认 `deepseek`）、`EPISODE_LLM_PROVIDER`（默认 `gemini`）、`STORYBOARD_LLM_PROVIDER`（默认 `deepseek`）、`GEMINI_TEXT_MODEL`（默认 `gemini-3.1-pro-preview`）；未配置 `GEMINI_API_KEY` 时自动回退 DeepSeek 保持离线与向后兼容。
- `storyboard_service.split_storyboard` 新增 `_storyboard_literal_checker`，与 `script_service._literal_checker` 一致强制保留 `style_notes` 中 `「...」` 热梗字样，防止拆镜阶段改写或丢失关键台词。

### ChatGPT Plus CG 提示词导出与本地目录自动导入
- `GET /episodes/{episode_id}/cg-prompts`（可选 `?include_all=true`）：导出本集 `shot_type="full_image"` 重点 CG 镜头的完整绘画清单（含 16:9 二次元 CG 提示词、正常头身比约束、出场角色外貌锚点、PRTS 官方立绘 `source_url` 与建议保存文件名 `shot_XX.png`）。
- `PUT /episodes/{episode_id}/shots/{shot_no}/image`：接收 ≤10 MiB Base64 PNG/JPEG/WEBP 及 `source`（默认 `chatgpt_plus`），在确认无活跃渲染/视频任务后上传至 MinIO `shot_image_key`、登记 `shot_image` 资产并推进 `shots.status="image_done"`，跳过 Gemini M3 生图。
- `scripts/cg_import_watcher.py`：零新增依赖、仅允许环回 `127.0.0.1`，先写出 `CG_提示词清单.md` 到本地目录（默认 `~/Pictures/AI短剧CG/<episode_id>`），随后监听保存的 `shot_XX.png` / `第X镜.png`，写入稳定后按 SHA-256 去重自动上传绑定。
- 零新增第三方依赖（沿用 `httpx` 与标准库）。

---

## M9：立绘道具图层、漫画氛围特效与本机可扩展素材库（`0016_puppet_props_and_fx.sql`）

- **数据迁移**：`0016_puppet_props_and_fx.sql` 放宽 `shots.overlay` 枚举约束以支持内置氛围特效及自定义特效 key，并新增 `shots.props_json`（JSONB 数组）。
- **角色漫画特效（`layers[].fx`）**：内置 7 种程序化逐帧动画图标（`anger`、`sweat`、`shock`、`sparkle`、`gloom` 含角色社死暗化、`question`、`heart`），并支持自定义透明 PNG/WEBP 特效贴图。
- **全屏氛围/吐槽特效（`shots.overlay`）**：在 `none` / `halftone` 基础上新增 `speed_lines`（动态辐射集中线）、`spotlight`（追随说话人的聚光灯）、`grayscale`（黑白失色社死滤镜）、`vignette`（压迫暗角）、`impact_red`（红闪警报），并支持直接填自定义特效文件名叠层。
- **道具图层（`shots.props`）**：支持 `z_order`（`front`/`back`）、角色部位锚点（`head`/`eyes`/`hand`/`side_left`/`side_right`/`foreground`/`center`）、入场动画（`pop`/`drop`/`slide_*`）与定时显隐（`start_sec`/`end_sec`）；查找顺序为「项目上传道具 → 本机共享库 `ASSET_LIBRARY_DIR/props/` → 内置程序化道具（墨镜/红章档案/平板/薯片/问号牌/麦克风/卡尔顿）」。
- **接口与本机共享库**：新增 `PUT /projects/{id}/props/{key}`、`GET /projects/{id}/props`、`PUT /projects/{id}/fx/{key}`、`GET /library/assets`；Docker Compose 将 `./data` 挂载至 `drama-api:/data`，用户直接向本机 `data/library/props/` 或 `data/library/fx/` 放入透明 PNG 即可全项目生效。

---

## M10：仅自定义特效库模式、立绘动作演出与剧本人工审改门禁（`0017_script_review.sql`）

- **统一贴纸素材库（道具与特效合一）**：本机 `data/library/stickers/`（向下兼容旧 `props/` 与 `fx/`）与 `PUT/GET /projects/{id}/stickers/{key}` 统一管理所有透明 PNG/WEBP 道具与特效；同一素材放 `slot="fullscreen"` 即全屏特效、放 `slot="head"` 即头顶情绪特效、放 `slot="eyes"/"hand"/"side_*"` 即道具，并支持 `motion`（`none`/`pulse`/`float`/`shake`/`spin`）循环微动。在默认 `FX_MODE=custom_only` 下，仅使用用户素材库中的真实图片，不绘制内置程序矢量图。
- **立绘动态演出（`layers[].action`）**：新增 `spin`（激动原地 360° 旋转）、`wobble_spin`（左右摇摆）、`dash`（快速来回乱跑）、`run_away`（连夜逃跑冲出画面）、`lie_down`（跪下崩溃/躺平横放 90°）、`kneel`（滑跪求饶）、`hop`（原地蹦跳）、`nod`（点头）、`shake_head`（疯狂摇头），在 `steady=true` 下仍可独立执行。
- **Gemini 动作标注与剧本人工审改门禁**：
  - `Beat` 新增 `action` 字段，`episode_skit.md` / `episode.md` 要求 Gemini 在对白旁显式标出角色肢体与立绘动作；`storyboard_puppet.md` 将动作标注映射到 `layers[].action`。
  - `0017_script_review.sql` 在 `episodes` 表新增 `script_review_status`（`pending`/`approved`）、`script_review_notes`、`script_approved_at`。
  - 新增接口 `GET /episodes/{id}/script`、`PUT /episodes/{id}/script`（人工改写台词与动作并标记通过）、`POST /episodes/{id}/script/approve` 以及可视化网页审稿台 `GET /script-review?episode_id=<UUID>`。
  - `POST /storyboard/split` 支持 `require_approved`（及全局 `REQUIRE_SCRIPT_APPROVAL`），未通过人工审改时返回 HTTP 409 `SCRIPT_REVIEW_REQUIRED`；`workflows/arknights-fan-episode.json` 默认 `require_script_review=true`，Gemini 写完剧本后自动暂停并输出 `/script-review` 审改链接。
