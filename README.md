# AI 短剧 · 从剧本、分镜到动态漫成片

M1 在 M0 的基础设施之上接入 DeepSeek，把「一句设定」变成可直接渲染的分镜表：
剧名与分集大纲、单集剧本（场景 + 对白 + 动作）、镜头表（景别、运镜、画面提示词、对白、重要性）。
生图、配音、视频合成与 FFmpeg 运镜不在本阶段。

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
`DEEPSEEK_API_KEY` 不填服务仍能启动，只有 `/script/*` 与 `/storyboard/*` 会返回 502。
公开部署前自行替换占位值；真实值只放 `.env` 或部署环境的秘密变量中。
修改数据库密码不会自动修改已有数据卷中的账号密码。

## M1：剧本与分镜（支持分阶段多模型：DeepSeek 剧情 + Gemini 台词）

默认启用分阶段文本模型路由（可在 `.env` 中自由切换）：
- `OUTLINE_LLM_PROVIDER=deepseek`：DeepSeek 负责构思剧情大纲（`/script/outline`）
- `EPISODE_LLM_PROVIDER=gemini`：Gemini（默认 `GEMINI_TEXT_MODEL=gemini-3.1-pro-preview`）负责写单集人物对白与喜剧节奏（`/script/episode`）；若未配置 `GEMINI_API_KEY` 自动回退 DeepSeek
- `STORYBOARD_LLM_PROVIDER=deepseek`：DeepSeek 负责拆混合分镜（`/storyboard/split`），并在剧本与分镜两阶段同时机械校验 `style_notes` 中 `「...」` 热梗字样是否逐字保留

`POST /script/outline` 新增可省略的项目配置：

| 字段 | 允许值 | 默认值 |
| --- | --- | --- |
| `aspect_ratio` | `16:9` / `9:16` | `16:9` |
| `target_duration_sec` | 正整数秒数 | `180` |
| `content_mode` | `original` / `fan` | `original` |

迁移 `0003_project_format.sql` 为已有项目补齐这些默认值，保留原有剧本、分镜和关联记录。
`GET /projects/{id}` 返回这些配置；`content_mode` 只保存标记，不影响生成或发布行为。
三个提示词都会收到项目画幅、时长、构图约束和镜头范围，系统提示词不再固定竖屏。
横画幅允许主体偏三分线并预留左右平移空间；竖画幅主体居中偏上，预留上下推拉与摇镜空间。
时长只用于文本规划，不代表已生成媒体或测得实际成片时长。

画幅与时长补丁验收：提交 `9092165` 的
[GitHub Actions](https://github.com/wxyskd-a11y/-AI-/actions/runs/47023589614) 全部通过，
包括165项测试、3项PostgreSQL集成测试、两种画幅的离线smoke、四服务启动及API重启。
其中16:9/180秒生成36镜，9:16/120秒生成24镜；旧记录迁移默认值及约束检查通过。

三个接口按「大纲 → 剧本 → 分镜」顺序调用，每一步都落库，可单独重跑（重跑覆盖旧结果）。

```sh
# 1. 大纲：剧名、梗概、角色、分集
curl -X POST http://localhost:8000/script/outline \
  -H 'content-type: application/json' \
  -d '{"genre":"重生逆袭","premise":"被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚","episode_count":3,"aspect_ratio":"16:9","target_duration_sec":180,"content_mode":"original"}'

# 2. 单集剧本（episode_id 来自上一步返回的 episodes[].episode_id）
curl -X POST http://localhost:8000/script/episode \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 3. 拆分镜
curl -X POST http://localhost:8000/storyboard/split \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 核对产物
curl http://localhost:8000/projects/<PROJECT_ID>
curl http://localhost:8000/episodes/<EPISODE_ID>/shots
```

规则由服务端强制执行，不依赖模型自觉：镜头数量按项目目标时长推算（平均每镜 4～6 秒，默认 180 秒为 30～45 镜；超量截断并重排镜号）、
`importance=high` 不超过本集 20%（超限自动降为 `mid` 并写 `upgrade_reason`）、
非 high 镜头一律 `still_motion`、`motion_preset` 只能取
`push_in` / `pull_out` / `pan_left` / `pan_right` / `tilt_up` / `tilt_down` / `shake` / `static`。
模型输出必须是合法 JSON 且通过 pydantic 校验，否则带着错误原因重试，3 次尝试仍失败返回 502。

提示词是文件（`services/drama-api/app/prompts/*.md`），改文风改内容只改这些文件；
其中的 JSON 结构片段由 pydantic 模型反射生成，字段增删不会和代码脱节。

### smoke 脚本

```sh
# 离线：回放 tests/fixtures/deepseek 里录好的响应，不联网、不花钱
python scripts/smoke_m1.py --genre 重生逆袭

# 另一种画幅与时长（同样只生成文本，默认离线）
python scripts/smoke_m1.py --aspect-ratio 9:16 --target-duration-sec 120 --content-mode fan

# 真实调用（会产生费用）
RUN_LIVE=1 DEEPSEEK_API_KEY=sk-... python scripts/smoke_m1.py --genre 重生逆袭

# 在容器里跑，直接写 Postgres
make smoke        # 或 make smoke-live
```

脚本依次生成 3 集大纲、第 1 集剧本和分镜，最后打印 token 总量与 CNY/USD 费用估算，
并断言库里确实有 1 个项目、≥3 个角色、3 集、第 1 集镜头数在项目目标时长推算范围内、high ≤ 20%、≥3 条调用记录。
项目、角色和集数按本轮项目统计，调用记录按本轮新增统计；已有项目不会导致重复运行误报。
PostgreSQL smoke 会保留新生成的数据，不会清空已有项目。

## M2：配音与对象存储

M2 在 M1 的分镜表上为每个镜头生成配音，音频上传到 MinIO，数据库只存 URL。
默认使用离线 `mock` 配音适配器（确定性的提示音，不联网、不花钱）供离线测试与 CI 使用；
将 `.env` 中的 `TTS_PROVIDER` 设为 `edge` 即可切换为免费的 **Microsoft Edge 神经语音（`edge-tts`）**，
免 API Key，内置 8 个中文男女神经音色（默认旁白 `zh-CN-YunyangNeural`，支持情绪语速/音高微调），通过容器内 FFmpeg 自动转为 16 位单声道 24 kHz PCM WAV。

```bash
# 1. 给项目角色分配音色（已有音色不会被改，可用 voices 手动指定）
curl -X POST http://localhost:8000/voice/assign \
  -H 'content-type: application/json' \
  -d '{"project_id":"<PROJECT_ID>"}'

# 2. 提交整集配音。成功返回 HTTP 202 和 task_id
curl -X POST http://localhost:8000/voice/synthesize \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 3. 用上一步的 task_id 查询状态，完成后读取 result
curl 'http://localhost:8000/voice/tasks/<TASK_ID>'

# 核对分镜中的 audio_url、duration_sec、status
curl http://localhost:8000/episodes/<EPISODE_ID>/shots
```

规则：

- 每个镜头一个 WAV：先旁白，再按顺序的对白，句间留 0.25 秒静音；没有台词和旁白的镜头不生成音频。
- `shots.duration_sec` = 配音时长 + 0.5 秒尾部余量，不低于 2 秒；无声镜头固定 4 秒。
- 对象键 `projects/<项目>/episodes/<集号>/audio/shot_<镜号>.wav`，数据库存 `s3://<桶>/<键>`；
  重跑使用同一个对象键，但会重新合成并记账。每个有声镜头在 `assets` 表记一条 `shot_audio`，`meta_json`
  含每句的起止时间，供后续字幕使用。
- 每次 TTS 调用写 `llm_calls`（`purpose=tts`，`prompt_tokens`=字数）。单句最多尝试 3 次；
  某个镜头失败会增加重试计数，保留已有音频和制作状态，其余镜头继续，任务结果列出 `failed_shots`。
- 镜头状态只会从 `pending`/`failed` 变为 `audio_done`，不会回退已经更靠后的状态。
- 桶不存在时第一次上传会自动创建（M0 不建桶）。`TTS_PROVIDER` 默认 `mock`（可选 `edge` 启用免费中文神经人声）。

任务状态为 `queued`、`running`、`completed`、`partial_failed` 或 `failed`。同一集已有活跃任务时，
重复提交会返回同一个 `task_id`。服务异常退出后，等待中的任务仍会执行，已中断的任务会标记失败，
可手动重提。

迁移 `0004_voice_tasks.sql` 创建任务表。M2 沿用已有依赖、镜头音频字段和资产表，
通过 SigV4 和 httpx 上传到 MinIO。启动 Compose 后可运行 `make smoke-m2`，
验证 HTTP 异步流程、数据库写入及从 MinIO 实际读回 WAV。该命令使用离线文本和 mock 配音，
会在本地数据库及 MinIO 保留本次验收产物。

## M3：角色参考图与分镜生图（支持二创画风与角色一致性）

M3 在 M1/M2 之上接入角色定妆参考图与分镜静图生成，产物上传 MinIO，数据库只存 `s3://` URL。
FFmpeg 运镜和字幕烧录由 M4 负责，M3 只生成静态画面。
默认使用离线 `mock` 生图器（标准库生成确定性 PNG，画幅严格匹配 `16:9`/`9:16`，不联网、零费用）；
设置 `IMAGE_PROVIDER=gemini` 与 `GEMINI_API_KEY` 后可切换至 Gemini 原生生图接口（支持多参考图输入）。

面向二创动态漫工作流（如明日方舟二创，`content_mode="fan"` + `16:9`），M3 支持「手动上传已有立绘参考图」「AI 自动补全缺失角色定妆图」与「ChatGPT Plus 手绘重点 CG 接入」：

```bash
# 导出本集重点 CG（full_image）的 ChatGPT Plus 提示词清单与 PRTS 参考图链接
curl http://localhost:8000/episodes/<EPISODE_ID>/cg-prompts

# 启动本地目录监听（导出 CG_提示词清单.md 并在保存 shot_XX.png 后自动上传绑定分镜）
python scripts/cg_import_watcher.py --episode-id <EPISODE_ID>

# 或手动上传单镜 CG（Base64 PNG/JPEG/WEBP）
curl -X PUT http://localhost:8000/episodes/<EPISODE_ID>/shots/5/image \
  -H 'content-type: application/json' \
  -d '{"image_base64":"<BASE64_IMAGE>","content_type":"image/png","source":"chatgpt_plus"}'
```

`workflows/arknights-fan-episode.json` 默认 `cg_mode="chatgpt_plus"`（跳过 Gemini M3 重点镜生图，输出 `cg_prompts_url` 与监听命令，等上传 CG 后再渲染；设为 `cg_mode="gemini"` 则继续自动生图并直出渲染）。

```bash
# 1. 可选：为已有立绘的干员/角色手动上传参考图（Base64 PNG/JPEG/WEBP）
curl -X PUT http://localhost:8000/characters/<CHARACTER_ID>/ref-image \
  -H 'content-type: application/json' \
  -d '{"image_base64":"<BASE64_IMAGE>","content_type":"image/png"}'

# 2. 异步为尚未有参考图的角色批量生成定妆图（默认 overwrite=false，不覆盖已上传立绘）
curl -X POST http://localhost:8000/image/character-refs \
  -H 'content-type: application/json' \
  -d '{"project_id":"<PROJECT_ID>","overwrite":false}'

# 3. 异步为整集（或指定 shot_nos）生成分镜静图，返回 HTTP 202 和 task_id
curl -X POST http://localhost:8000/image/generate \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 4. 查询生图任务状态与结果
curl http://localhost:8000/image/tasks/<TASK_ID>

# 核对角色参考图与镜头 image_url / audio_url / duration_sec
curl http://localhost:8000/projects/<PROJECT_ID>
curl http://localhost:8000/episodes/<EPISODE_ID>/shots
```

规则：

- 生图提示词组装器自动识别本镜出场角色（匹配 `visual_prompt` 与 `dialogue_json[].speaker`），注入 `appearance_prompt`、项目 `aspect_ratio` 构图与 15% 运镜安全边距、`style_notes`，并从 MinIO 读取最多 4 名角色的 `ref_image_url` 作为多图参考传给生图适配器。
- 当项目 `content_mode="fan"` 时自动附加二创角色特征强一致性约束（发色/瞳色/耳角尾等种族特征与服装配件严格对齐参考图），并始终强制无文字、无水印、无对话气泡。
- 对象键：`projects/<项目>/characters/<角色>/ref.<ext>` 与 `projects/<项目>/episodes/<集号>/images/shot_<镜号>.png`；资产记录写入 `assets`（`character_ref` / `shot_image`），调用与费用估算写入 `llm_calls`。
- 异步任务由独立 `image_tasks` 表（迁移 `0005_image_tasks.sql`）与独立 Postgres advisory lock worker 驱动，可与 M2 配音任务并行执行；`shots.status` 推进到 `image_done`（不回退 `rendered`），且保留 M2 写入的 `audio_url`、`duration_sec` 与 `cost`。
- 启动 Compose 后可运行 `make smoke-m3` 离线验收全流程并从 MinIO 读回校验 PNG 宽高比。

## M4：动态漫成片

M4 使用 M2 的配音和句级时间轴、M3 的静态分镜，输出带烧录字幕的 MP4，另存一份 UTF-8 SRT。
新项目默认输出 B 站横屏 16:9、1920×1080 MP4，24 fps、H.264/AAC。明确指定竖屏而未指定清晰度时采用 720×1280。渲染读取项目已保存的画幅与清晰度。
M4 可单独以静图运镜成片，也可使用 M5 为关键镜头准备的短片。

```bash
# 启动后，确认这集已完成配音与生图，再提交渲染
make up
curl -X POST http://localhost:8000/render/episode \
  -H 'Content-Type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 用提交时返回的 task_id 查询。completed 时 result 有 video_url 和 subtitle_url
curl 'http://localhost:8000/render/tasks/<TASK_ID>'
```

MP4 和 SRT 都存入私有 MinIO。用本机 MinIO 控制台（默认 `http://localhost:9001`）
打开返回的 `s3://桶/键` 所对应的桶和对象并下载。每次渲染按任务 ID 建目录，可保留历史成片。

在 n8n 导入 [workflows/m4-episode.json](workflows/m4-episode.json)，发布工作流后调用
Compose 内网相连的本机 webhook。它会立即确认收到请求，最终任务和对象地址可在 n8n 执行记录查看。
不需要把 webhook 暴露到公网。

```bash
# 从一句设定做到成片；完整路径需要已配置的 M1 文本模型
curl -X POST http://localhost:5678/webhook/drama-m4 \
  -H 'Content-Type: application/json' \
  -d '{"genre":"科幻","premise":"修理工收到一条来自明天的求救录音","aspect_ratio":"9:16","episode_no":1}'

# 或传入已有分镜的剧集，直接从配音和分镜生图进入渲染
curl -X POST http://localhost:5678/webhook/drama-m4 \
  -H 'Content-Type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'
```

`make smoke-m4` 使用离线剧本样本、mock 配音和生图，实测 Postgres、FFmpeg、MinIO 的完整成片链路。
它会把产物留在本地测试环境。Docker 镜像安装 FFmpeg 和 Noto Sans CJK 中文字体，Python 依赖不变。

## M5：关键镜头视频升级（可选）

默认流程仍使用 M4 的静图运镜。M5 只处理同时满足 `importance=high` 和
`render_mode=ai_video` 的镜头，按镜号选取，每集最多 20% 且不超过 12 镜。
当前 `VIDEO_PROVIDER=mock` 使用已有分镜图生成测试短片，不调用真实视频模型。

```bash
# 等配音、生图结束，再提交视频升级
curl -X POST http://localhost:8000/video/generate \
  -H 'Content-Type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'

# 用返回的 task_id 查询
curl 'http://localhost:8000/video/tasks/<TASK_ID>'

# 视频任务结束后，照常提交整集渲染
curl -X POST http://localhost:8000/render/episode \
  -H 'Content-Type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>"}'
```

已有短片默认复用。`overwrite: true` 会重做，失败时保留旧片。缺失或无法读取短片时，
成片回退到静图，需要升级但用回静图的镜号会出现在成片的 `fallback_shot_nos`。
字幕、配音和镜头时长仍由 M4 控制；短片过长会裁切，过短会冻结最后一帧。
视频任务的每次适配器调用都会写入 `llm_calls`，mock 成本为零。

在原有 [n8n 工作流](workflows/m4-episode.json) 中启用这一分支时，传
`"upgrade_key_shots": true`。已导入旧工作流的实例需先替换旧版本再发布，
两个版本使用同一个 webhook 路径。视频任务结束后，无论全部、部分成功还是失败，
工作流都会尝试产出带字幕的整集成片。

运行 `make smoke-m5` 验证真实 Postgres、MinIO 和 FFmpeg。无 Docker 时可运行
`python scripts/smoke_m5.py --offline --output data/m5-preview`，使用 SQLite、内存对象存储和本机 FFmpeg。

## M6：三段式硬规则机审 + 预算门禁 + 人工审批卡点

M6 在不增加任何付费外部 API 调用的前提下，为「剧本分镜 → 分镜画面 → 成片交付」三道关口提供本地硬规则自动审查与人工审批门禁（迁移 `0008_reviews.sql` 新增 `reviews` 表）：

```bash
# 1. 剧本与分镜审查（M1 后、生图前）：合规词拦截、角色一致性、BUDGET_LIMIT_USD 预算门禁
curl -X POST http://localhost:8000/review/run \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>","stage":"script","require_manual_approval":true}'

# 2. 分镜画面审查（M3 后、渲染前）：MinIO 可读性、画幅比例、低分辨率、纯色/黑屏坏图检测，返回 flagged_shots
curl -X POST http://localhost:8000/review/run \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>","stage":"images","require_manual_approval":true}'

# 3. 成片交付审查（M4/M5 后）：FFprobe 视频/音轨/分辨率/时长校验、SRT 重叠检查与二创发布清单
curl -X POST http://localhost:8000/review/run \
  -H 'content-type: application/json' \
  -d '{"episode_id":"<EPISODE_ID>","stage":"final","require_manual_approval":true}'

# 4. 人工审批（approved / rejected，支持标记需局部重绘的 flagged_shots）
curl -X POST http://localhost:8000/review/<REVIEW_ID>/decision \
  -H 'content-type: application/json' \
  -d '{"decision":"approved","reviewer_note":"检查通过，准予进入下一步"}'

# 查询单条审查记录或整集各阶段最新门禁状态
curl http://localhost:8000/review/<REVIEW_ID>
curl http://localhost:8000/episodes/<EPISODE_ID>/reviews
```

规则：
- 自动机审结论分为 `pass` / `warn` / `fail`；若为 `fail`，默认禁止人工直接 `approved`（返回 400 `REVIEW_FAILED_CANNOT_APPROVE`），除非显式传 `force=true` 并填写 `reviewer_note` 留存审计记录。
- `stage="images"` 检出坏图（或人工驳回手动指定 `flagged_shots`）后，可直接调用 M3 `POST /image/generate` 传 `shot_nos: flagged_shots` 只重画坏镜。
- `stage="final"` 审批通过后自动把 `episodes.status` 推进为 `approved`（驳回为 `rejected`）；运行 `make smoke-m6` 可在本地真实 Postgres + MinIO + FFmpeg 上验证三段审查与人工审批全链路。

## M7：分层立绘合成器（官方立绘动态漫 MVP）

针对「游戏 AVG 剧情背景 + 透明底官方角色立绘 + 表情切换 + 分色字幕」类二创动态漫风格，M7 在保留原有 M3/M4 整图运镜流程（默认 `render_style="full_image"`）的前提下，新增 `render_style="puppet"` 分层合成管线（迁移 `0009_puppet.sql`）：

- **分镜扩展**：`POST /script/outline` 支持 `render_style="puppet"`；`Shot` 新增 `shot_type`、`background`、`layers`（`character` / `position` / `view` / `expression` / `scale` / `enter` / `flip`，每镜最多 3 人、`back` 自动置入前景过肩位）、`transition_in`（`cut` / `fade_black` / `flash`）、`overlay`（`none` / `halftone`）；`DialogueLine` 新增 `expression`（自动从中文 `emotion` 映射至 9 类标准表情）。
- **素材与样式接口**：
  - `PUT /characters/{id}/sprites/{expression}` / `GET /characters/{id}/sprites`：上传/查询角色透明底立绘（支持 `front`/`back` 与 `base`/`mouth_open`/`eyes_closed` 差分；支持可选 `auto_cutout=true` 调用本机 `REMBG_BIN` + `isnet-anime` 自动抠图，以及 `outline_px` 自动加白色贴纸描边与裁切多余透明边距）
  - `PATCH /characters/{id}/style`：设置角色专属字幕颜色（`#RRGGBB`）
  - `PUT /projects/{id}/backgrounds/{key}` / `GET /projects/{id}/backgrounds`：上传/查询可跨镜头复用的无人物空镜背景
  - `PATCH /episodes/{id}/shots/{shot_no}/puppet`：手动调整单镜分层排布
- **图层合成器（`app/services/compositor.py`）**：新增 `pillow` 依赖，在内存中逐帧合成背景 + 角色立绘并通过管道直出 FFmpeg 编码（支持入场回弹滑入、待机呼吸、按台词时间轴自动切表情、基于 WAV 帧 RMS 的张嘴口型、自然眨眼、惊恐/生气抖动、半调网点叠层、黑场/闪白淡入与按说话人分色的 ASS 字幕）。`shot_type="puppet"` 镜头无需先跑 M3 整图生图即可直接提交 `POST /render/episode`。
- **固定单个角色立绘**：通过镜头分层接口为指定角色设置 `layers[].steady: true`，停止该角色的待机呼吸、说话弹跳和情绪抖动，并保留入场、表情和口型差分。

### 角色部件分层与关键帧

从绘图软件导出共用画布的透明 PNG，数组顺序为从后到前。用
`PUT /characters/{character_id}/rigs/{view}` 提交 `parts`。每个部件带
`name`、`image_base64`、归一化的 `pivot_x` 和 `pivot_y`，可填写 `parent` 让部件跟随另一个部件。

用镜头分层接口保存 `layers[].use_rig: true` 和 `part_motion`。
例如 `{"head":[{"time":0},{"time":0.2,"y":0.025,"scale_y":0.96},{"time":0.4}]}`
可让头部在 0.4 秒内下沉后回正。关键帧用镜头开始后的秒数，位移以部件共用画布的宽高为单位。

嘴部可以给同一部件额外上传 `mouth_open_image_base64`，并把它设为头部的子部件。
默认图用闭嘴嘴型，说话区间内由实际音量触发张嘴，停顿与听别人说话时用闭嘴嘴型。

## M8：同画风 AI 批量生立绘差分 + BGM/音效混音 + 1080p + 搞笑短剧模板

在 M7 基础上补齐生产闭环（迁移 `0010_puppet_audio_and_style.sql`）：

- **画风参考与异步批量生立绘**：
  - `PUT /projects/{id}/style-ref`：上传项目级画风参考图（默认画风锚点为官方原版正常头身比二次元立绘风格，与 PRTS 官方立绘保持比例和质感统一）。
  - `POST /characters/{id}/sprites/generate` / `GET /puppet/sprite-tasks/{task_id}`：异步批量生成角色的多表情/口眼差分立绘，自动向 Gemini 注入「画风参考 + 角色官方立绘参考 + 同表情基准立绘（用于 `mouth_open`/`eyes_closed`）」，生成后可选串联本机 `rembg (isnet-anime)` 抠图与白描边直接入库，并写入 `llm_calls` 记账。
- **BGM 自动闪避 + 音效 + 1080p + 贴底锚点**：
  - `PUT /projects/{id}/bgm` 上传 BGM（WAV/MP3/OGG/M4A），渲染时通过 FFmpeg `sidechaincompress` 在角色说话时自动压低背景音乐；`PUT /projects/{id}/sfx/{key}` 上传自定义音效，同时内置 6 种零依赖喜剧音效（`pop` / `boing` / `shock` / `sparkle` / `whoosh` / `bonk`）。
  - `PATCH /projects/{id}/settings` 或 `POST /script/outline` 支持 `output_resolution="1080p"`（1920×1080 / 1080×1920，ASS 字幕字号与描边按分辨率等比缩放）与 `script_format="skit"`（自动切换约 3 分钟／默认 180 秒日常二创短剧大纲/剧本与官方立绘分层分镜提示词）。
  - 合成器新增 `anchor="auto"|"stand"|"flush"`，自动把半身官方立绘贴紧画面底边，全身站姿立绘自然踩在地面上；Edge TTS 同步补充 2 个实测可用日语神经音色（`ja-JP-NanamiNeural` / `ja-JP-KeitaNeural`）。
- **本地 GPT-SoVITS WebAPI v2 适配器**：设置 `TTS_PROVIDER=gptsovits`、`GPTSOVITS_BASE_URL=http://127.0.0.1:9880`、`GPTSOVITS_VOICES_JSON=gptsovits_voices.example.json` 即可直接调用本地 `api_v2.py` 的 `/tts`（支持按角色参考音频、中/日文跨语种或同语种推理、可选每角色自动切换 GPT/SoVITS 权重，并经 FFmpeg 自动标准化为 24 kHz 单声道 WAV）。

## 成片 AI 审查与人工审核

打开 [本机成片审核台](http://127.0.0.1:8000/final-review)。启用后，成片渲染完成便自动进入 AI 队列，渲染结果的 `review_path` 可直达对应版本。Gemini 分析 MP4 的画面与声音，并参考 SRT 给出中文报告和问题时间点。

在审核台点时间点回放，随后点击「通过」或「退回修改」。退回时填写理由。重新渲染会获得独立的审查记录，旧版无法代替新版签审。已渲染的旧项目可输入当前渲染任务 UUID 手动提交。

在本机 `.env` 设置 `FINAL_REVIEW_ENABLED=true` 并配置 `GEMINI_API_KEY` 后重启服务。AI 服务会收到 MP4（较大的文件使用压缩副本）和 SRT 摘录，审核和决定保存在本机。API 失败时保留失败码，可从审核台重试。

## 在 GitHub 上使用

GitHub 仓库存储代码，Actions 运行临时验收环境；它们不提供常驻 Docker 服务托管。
推送后打开 **Actions → M1 pipeline**，流水线会执行 lint、单元测试、启动四个服务、
真实数据库结构/约束检查、M1 PostgreSQL 离线 smoke，以及 API 重启后的幂等初始化检查。
CI 仅使用示例占位值，无需模型密钥。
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

这是初始建表器；结构变更走 `db/migrations/*.sql`（启动时按文件名顺序应用，
用 `schema_migrations` 表记录版本，全程持有 advisory lock）。
SQL 文件不传入 DBAPI 参数，PostgreSQL `format('%I', ...)` 和字符串中的百分号保持原样，
不会被 psycopg 误当作绑定参数。集成测试覆盖含百分号的迁移及重复执行。
数据库、MinIO、n8n 分别持久化到 `postgres_data`、`minio_data`、`n8n_data` 命名卷。
`make down` 保留这些卷。只有主动执行 `docker compose down --volumes` 才会删除数据。
n8n 的 `N8N_ENCRYPTION_KEY` 需固定保存并随数据库一起备份。

## 测试与代码检查

```sh
make test
make lint
make smoke          # M1 全链路回放（写 Postgres，不联网）
# 启动后，另行运行真实数据库验收（测试数据会回滚）：
docker compose exec -T drama-api python -m pytest tests/integration_schema.py
```

`make test` 覆盖健康检查、配置失败路径，以及 M1 的 provider 重试、JSON 校验、内容规则、
三个接口的端到端链路；LLM 调用一律回放 `tests/fixtures/deepseek` 里录制的响应，不联网。
GitHub CI 额外连接真实 PostgreSQL 检查建表、迁移、重复初始化、外键、唯一约束、枚举和更新时间触发器。
`make lint` 执行 Ruff 规则与格式检查。测试工具包含在镜像中。

2026-12-03 验收记录：代码提交 `a846a74` 的
[GitHub Actions 验收](https://github.com/wxyskd-a11y/-AI-/actions/runs/46997559355)
已通过，包括 Compose 校验、`make lint`、26 项单元测试、四服务健康启动、
真实数据库集成测试，以及 API 重启后的健康检查和重复初始化。这是 M0 的历史验收记录。

M1 修复验收（2026-12-03）：代码提交 `26218e9` 的
[GitHub Actions](https://github.com/wxyskd-a11y/-AI-/actions/runs/47018451981) 全部通过：
139 项测试、2 项 PostgreSQL 集成测试、lint、四服务健康启动、同一 PostgreSQL 连续两次离线 smoke，
以及 API 重启检查。真实 DeepSeek 调用未在本次修复中执行；离线费用为 fixture 的估算值。

没有 Docker 时，可安装 Python 3.11 和 uv，在 `services/drama-api` 目录执行：

```sh
uv sync --frozen --extra dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Python 依赖由 `uv.lock` 锁定；镜像使用从锁文件导出的 `requirements.txt`，
更新依赖后应同步运行 `uv lock` 与
`uv export --frozen --extra dev --no-emit-project --no-hashes --output-file requirements.txt`。

### M9：立绘道具图层、漫画氛围特效与本机可扩展素材库
- **角色漫画特效（`layers[].fx`）**：内置 `anger`（青筋）/ `sweat`（冷汗）/ `shock`（惊叹闪电）/ `sparkle`（闪光）/ `gloom`（社死黑线+暗化）/ `question`（问号）/ `heart`（爱心），也可填自定义透明 PNG 特效名。
- **全屏氛围/吐槽特效（`overlay`）**：支持 `none` / `halftone` / `speed_lines`（动态辐射集中线）/ `spotlight`（聚光灯）/ `grayscale`（黑白社死）/ `vignette`（压迫暗角）/ `impact_red`（红闪警报）及自定义全屏透明特效图。
- **可复用透明道具层（`props`）**：支持 `墨镜 / 红章档案 / 平板 / 薯片 / 问号牌 / 麦克风 / 卡尔顿` 等内置道具、通过 `PUT /projects/{id}/props/{key}` 上传、或直接将透明 PNG/WEBP 放入本机 `data/library/props/`（特效放入 `data/library/fx/`）即可跨剧集自动生效（`GET /library/assets` 查看清单）。

## 目录

```text
.github/workflows/ci.yml       GitHub 自动验收
.env.example                  带说明的配置模板
AGENTS.md                     项目约定和工作方式
docs/spec.md                  各里程碑范围、接口、数据约束和验收说明
docker-compose.yml            四个服务、网络、持久化及健康检查
db/schema.sql                 M0 表、索引、约束、更新时间触发器
db/migrations/                版本化迁移，启动时按文件名顺序执行
scripts/smoke_m1.py           M1 端到端 smoke（默认离线回放）
scripts/smoke_m2.py           M2 端到端 smoke（Postgres + MinIO + mock 配音）
scripts/smoke_m3.py           M3 端到端 smoke（二创模式 + 立绘上传 + MinIO PNG 校验）
services/drama-api/
  Dockerfile                  API 镜像
  pyproject.toml / uv.lock     项目配置与依赖锁
  requirements.txt            镜像安装依赖清单
  app/
    main.py                   启动生命周期和错误处理
    config.py                 统一环境配置
    database.py               SQLAlchemy 连接、初始化与迁移执行
    rules.py                  镜头数、high 占比、降级、长度等硬规则
    models/tables.py          SQLAlchemy Core 表定义
    models/script.py          pydantic 请求/响应契约
    models/voice.py           M2 配音请求/响应契约
    models/image.py           M3 生图与参考图请求/响应契约
    providers/llm/            LLMProvider 接口、DeepSeek 适配器、回放适配器、价格表
    providers/tts/            TTSProvider 接口、mock 适配器、WAV 拼接（M2）
    providers/storage/        ObjectStorage 接口（put/read）、MinIO(S3) 适配器、SigV4 签名（M2/M3）
    providers/image/          ImageProvider 接口、mock PNG、Gemini 生图适配器（M3）
    prompts/                  大纲/剧本/分镜提示词模板
    services/                 提示词渲染、剧本/分镜、配音队列、生图组装与异步队列
    routers/                  health / script / storyboard / voice / image
  tests/                      单元测试、DeepSeek 录制的响应和真实数据库验收
services/minio/Dockerfile     从固定版本官方源码构建 MinIO
Makefile                      up / down / test / lint / fixtures / smoke / smoke-m2 / smoke-m3
```

编排启动顺序依据 [Docker Compose 健康依赖机制](https://docs.docker.com/compose/how-tos/startup-order/)，
API 初始化使用 [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/)。

### CapCut 精剪与终审

启用 `FINAL_REVIEW_ENABLED=true`、`CAPCUT_HANDOFF_ENABLED=true` 和 `CAPCUT_DEFAULT_EDIT=true` 后，整集粗剪先进入「待 CapCut 精剪」。n8n 或 `POST /render/episode` 可传 `edit_mode: "direct"` 直接送审，或传 `"capcut"` 指定精剪。每版粗剪生成独立草稿，逐镜画面和对白分轨，已配置的配乐与音效也会分轨，SRT 随草稿另存。

用 `scripts/capcut_handoff.py --root <CapCut草稿根目录> --seed <同版本验收草稿> --work <交接目录>` 启动本机交接程序。CapCut 运行时先暂存素材，退出后再更新草稿索引。重新打开 CapCut 即可继续剪辑。完成后在[本机成片审核台](http://127.0.0.1:8000/final-review)上传 CapCut 导出的 MP4，或运行 `scripts/capcut_export_watcher.py --export-dir <导出目录>` 自动监听 CapCut 导出目录并提交到 `POST /final-review/capcut/{render_id}/export`（支持按文件名 UUID / 剧名 / 唯一待审任务匹配，SHA-256 防重复提交并跟踪 Gemini 审查至「待人工审核」）。系统创建新版本，先交 AI 终审，再等待人工签核。请在导出前把需要的字幕加进画面。审核台也可以将粗剪直接送审。角色与背景在每个镜头内已合成，调整单独立绘的站位仍在分镜或图层阶段完成。

### 明日方舟二创混合架构（PRTS 导入 + 混合渲染 + DOVA BGM）

针对《明日方舟》同人二创，系统提供可扩展的外部素材源适配器（`app/providers/asset_source/`，默认内置 **PRTS Wiki** 适配器 `prts`）：

- **检索与导入 PRTS 素材**：
  - `GET /assets/sources/prts/search?kind=character|background&query=...`：通过 `https://prts.wiki/api.php` 检索干员立绘（`立绘_<干员名>_1/2.png`）与 AVG 剧情背景（`Avg_bg_*.png`）。
  - `POST /characters/{character_id}/import-sprite`：从 `media.prts.wiki` 导入干员基准立绘，同时写入 `character_sprites`（`neutral/front/base`）与 `characters.ref_image_url`，记录 PRTS 来源出处，并在 `auto_expand_sprites=true`（默认）时自动入队 `sprite_tasks` 由 AI 扩展多表情与口眼差分。
  - `POST /projects/{project_id}/backgrounds/{key}/import` 与 `POST /projects/{project_id}/import-assets`：批量导入项目干员立绘与场景 AVG 背景，并自动切换项目为 `render_style="puppet"`。
- **混合渲染模式**：`storyboard_puppet.md` 默认将普通镜头设为 `shot_type="puppet"`（复用 PRTS 背景 + 干员立绘差分合成），仅高潮/反转重点镜头（`importance="high"`）可选设 `shot_type="full_image"`；`POST /image/generate` 在未显式指定 `shot_nos` 时自动跳过全部 `puppet` 镜头（标记 `skipped_puppet`），只对 `full_image` 重点镜头调用 Gemini 补画。
- **二创约束与工作流**：`content_mode="fan"` 自动注入《明日方舟》罗德岛/泰拉世界观与干员官方中文代号约束；配套完整 n8n 工作流见 `workflows/arknights-fan-episode.json`（Webhook `POST /webhook/arknights-fan-episode`，串联 DeepSeek 原创二创剧本 → PRTS 导入与 AI 表情差分 → DOVA-SYNDROME BGM → 配音与重点镜头补画 → 1080p 混合渲染 → CapCut 精剪与 Gemini 终审）。

### DOVA-SYNDROME 配乐

从 [OpenTracks 曲库（原 DOVA-SYNDROME）](https://opentracks.com/en/bgm/search)试听、按曲目条款下载 MP3 或 WAV。整集 n8n webhook 可传 `dova_bgm` 对象，包含 `source_url`（官方曲目详情页）、`title`、`composer`、`format`（`mp3` 或 `wav`）、`data_base64` 和可选 `volume`。已有剧集也可以把同一对象发送至 `PUT /episodes/{episode_id}/dova-bgm`。流程保存曲目出处，渲染时做对白闪避，精剪草稿保留独立配乐轨。音频文件上限 24 MiB，经 n8n 提交时还受 webhook 的请求大小限制。

## 在 GitHub 上使用

GitHub 仓库存储代码，Actions 运行临时验收环境；它们不提供常驻 Docker 服务托管。
推送后打开 **Actions → M1 pipeline**，流水线会执行 lint、单元测试、启动四个服务、
真实数据库结构/约束检查、M1 PostgreSQL 离线 smoke，以及 API 重启后的幂等初始化检查。
CI 仅使用示例占位值，无需模型密钥。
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

这是初始建表器；结构变更走 `db/migrations/*.sql`（启动时按文件名顺序应用，
用 `schema_migrations` 表记录版本，全程持有 advisory lock）。
SQL 文件不传入 DBAPI 参数，PostgreSQL `format('%I', ...)` 和字符串中的百分号保持原样，
不会被 psycopg 误当作绑定参数。集成测试覆盖含百分号的迁移及重复执行。
数据库、MinIO、n8n 分别持久化到 `postgres_data`、`minio_data`、`n8n_data` 命名卷。
`make down` 保留这些卷。只有主动执行 `docker compose down --volumes` 才会删除数据。
n8n 的 `N8N_ENCRYPTION_KEY` 需固定保存并随数据库一起备份。

## 测试与代码检查

```sh
make test
make lint
make smoke          # M1 全链路回放（写 Postgres，不联网）
# 启动后，另行运行真实数据库验收（测试数据会回滚）：
docker compose exec -T drama-api python -m pytest tests/integration_schema.py
```

`make test` 覆盖健康检查、配置失败路径，以及 M1 的 provider 重试、JSON 校验、内容规则、
三个接口的端到端链路；LLM 调用一律回放 `tests/fixtures/deepseek` 里录制的响应，不联网。
GitHub CI 额外连接真实 PostgreSQL 检查建表、迁移、重复初始化、外键、唯一约束、枚举和更新时间触发器。
`make lint` 执行 Ruff 规则与格式检查。测试工具包含在镜像中。

2026-12-03 验收记录：代码提交 `a846a74` 的
[GitHub Actions 验收](https://github.com/wxyskd-a11y/-AI-/actions/runs/46997559355)
已通过，包括 Compose 校验、`make lint`、26 项单元测试、四服务健康启动、
真实数据库集成测试，以及 API 重启后的健康检查和重复初始化。这是 M0 的历史验收记录。

M1 修复验收（2026-12-03）：代码提交 `26218e9` 的
[GitHub Actions](https://github.com/wxyskd-a11y/-AI-/actions/runs/47018451981) 全部通过：
139 项测试、2 项 PostgreSQL 集成测试、lint、四服务健康启动、同一 PostgreSQL 连续两次离线 smoke，
以及 API 重启检查。真实 DeepSeek 调用未在本次修复中执行；离线费用为 fixture 的估算值。

没有 Docker 时，可安装 Python 3.11 和 uv，在 `services/drama-api` 目录执行：

```sh
uv sync --frozen --extra dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Python 依赖由 `uv.lock` 锁定；镜像使用从锁文件导出的 `requirements.txt`，
更新依赖后应同步运行 `uv lock` 与
`uv export --frozen --extra dev --no-emit-project --no-hashes --output-file requirements.txt`。

### M9：立绘道具图层、漫画氛围特效与本机可扩展素材库
- **角色漫画特效（`layers[].fx`）**：内置 `anger`（青筋）/ `sweat`（冷汗）/ `shock`（惊叹闪电）/ `sparkle`（闪光）/ `gloom`（社死黑线+暗化）/ `question`（问号）/ `heart`（爱心），也可填自定义透明 PNG 特效名。
- **全屏氛围/吐槽特效（`overlay`）**：支持 `none` / `halftone` / `speed_lines`（动态辐射集中线）/ `spotlight`（聚光灯）/ `grayscale`（黑白社死）/ `vignette`（压迫暗角）/ `impact_red`（红闪警报）及自定义全屏透明特效图。
- **可复用透明道具层（`props`）**：支持 `墨镜 / 红章档案 / 平板 / 薯片 / 问号牌 / 麦克风 / 卡尔顿` 等内置道具、通过 `PUT /projects/{id}/props/{key}` 上传、或直接将透明 PNG/WEBP 放入本机 `data/library/props/`（特效放入 `data/library/fx/`）即可跨剧集自动生效（`GET /library/assets` 查看清单）。

## 目录

```text
.github/workflows/ci.yml       GitHub 自动验收
.env.example                  带说明的配置模板
AGENTS.md                     项目约定和工作方式
docs/spec.md                  各里程碑范围、接口、数据约束和验收说明
docker-compose.yml            四个服务、网络、持久化及健康检查
db/schema.sql                 M0 表、索引、约束、更新时间触发器
db/migrations/                版本化迁移，启动时按文件名顺序执行
scripts/smoke_m1.py           M1 端到端 smoke（默认离线回放）
scripts/smoke_m2.py           M2 端到端 smoke（Postgres + MinIO + mock 配音）
scripts/smoke_m3.py           M3 端到端 smoke（二创模式 + 立绘上传 + MinIO PNG 校验）
services/drama-api/
  Dockerfile                  API 镜像
  pyproject.toml / uv.lock     项目配置与依赖锁
  requirements.txt            镜像安装依赖清单
  app/
    main.py                   启动生命周期和错误处理
    config.py                 统一环境配置
    database.py               SQLAlchemy 连接、初始化与迁移执行
    rules.py                  镜头数、high 占比、降级、长度等硬规则
    models/tables.py          SQLAlchemy Core 表定义
    models/script.py          pydantic 请求/响应契约
    models/voice.py           M2 配音请求/响应契约
    models/image.py           M3 生图与参考图请求/响应契约
    providers/llm/            LLMProvider 接口、DeepSeek 适配器、回放适配器、价格表
    providers/tts/            TTSProvider 接口、mock 适配器、WAV 拼接（M2）
    providers/storage/        ObjectStorage 接口（put/read）、MinIO(S3) 适配器、SigV4 签名（M2/M3）
    providers/image/          ImageProvider 接口、mock PNG、Gemini 生图适配器（M3）
    prompts/                  大纲/剧本/分镜提示词模板
    services/                 提示词渲染、剧本/分镜、配音队列、生图组装与异步队列
    routers/                  health / script / storyboard / voice / image
  tests/                      单元测试、DeepSeek 录制的响应和真实数据库验收
services/minio/Dockerfile     从固定版本官方源码构建 MinIO
Makefile                      up / down / test / lint / fixtures / smoke / smoke-m2 / smoke-m3
```

编排启动顺序依据 [Docker Compose 健康依赖机制](https://docs.docker.com/compose/how-tos/startup-order/)，
API 初始化使用 [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/)。
