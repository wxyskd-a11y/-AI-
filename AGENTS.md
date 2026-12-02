# 项目：AI 短剧自动化流水线（动态漫优先）

## 目标
用 n8n 编排、Python 服务提供能力，批量生产竖屏（9:16）AI 短剧。
默认走"静图 + FFmpeg 运镜"（动态漫），只有关键镜头才升级为 AI 视频。

## 技术栈
- Python 3.11，FastAPI，pydantic v2，SQLAlchemy 2.x，Alembic 可选
- Postgres、MinIO（S3 兼容）、n8n，全部用 docker-compose 本地起
- 依赖管理用 uv（或 poetry），新增依赖前先在说明里列出理由

## 外部服务（统一放在 services/drama-api/providers/，每类一个接口 + 多个适配器）
- 文本 LLM：DeepSeek（OpenAI 兼容接口），用于剧本与分镜
- 生图：Gemini API（后续里程碑接入）
- 配音：先用免费方案，后续可换
- 视频：VideoProvider 接口，先写 mock，后续再接真实厂商
- 调用外部 API 前，必须先查官方文档确认参数，不要凭记忆写模型名、价格、字段

## 编码规则
- 所有密钥只从环境变量读取；提供 .env.example；禁止提交 .env 或任何密钥
- 每个接口必须有：pydantic 请求/响应模型、明确错误码、单元测试
- 外部 API 在测试里一律 mock；真实调用只放在需要环境变量开关的 smoke 脚本里
- LLM 输出必须是 JSON，用 pydantic 校验，失败自动重试至多 2 次，仍失败则返回明确错误
- 每次 LLM / 生图 / 生视频调用都要记录 token 或费用估算到数据库，便于控制预算
- 长任务一律异步：返回 task_id，状态写库
- 产物文件上传对象存储，数据库只存 URL

## 工作方式
- 一次只做我指定的里程碑，不要提前实现后面的内容
- 完成后：运行全部测试 → 更新 README 和 docs/spec.md → 列出你做了什么、没做什么、有哪些假设
- 遇到不确定的需求，先列出选项和你的默认选择，再继续，不要停下来等
