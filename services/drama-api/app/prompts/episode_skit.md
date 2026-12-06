请把给定的搞笑小剧场大纲扩写成快节奏、高密度吐槽的分场景剧本，输出 json 对象。

## 本集信息
- 剧名：{{DRAMA_TITLE}}
- 题材：{{GENRE}}
- 一句话梗概：{{LOGLINE}}
- 第 {{EPISODE_NO}} 集：{{EPISODE_TITLE}}
- 本集剧情：{{EPISODE_SUMMARY}}
- 结尾包袱/收尾（最后必须落到这里）：{{END_HOOK}}
- 上一集回顾（可能为空）：{{PREV_RECAP}}
- 画幅：{{ASPECT_RATIO}}；单集目标时长 {{TARGET_DURATION_SEC}} 秒（规划 {{SHOT_MIN}}～{{SHOT_MAX}} 镜）。
- 构图约束：{{COMPOSITION}}。

## 角色（必须严格使用这些名字与口癖）
{{CHARACTERS}}

## 搞笑小剧场写作要求
- 拆 {{SCENE_MIN}}～{{SCENE_MAX}} 个场景，`scene_no` 从 1 连续编号，尽量复用 2～3 个固定地点（便于 PRTS AVG 背景板复用）。
- `time_of_day` 只能是：日、夜、黄昏、清晨。
- `summary` 20～60 字，写清这一段的笑点铺垫或包袱。
- 每场 8～16 个 `beats`，`type` 为 dialogue 或 action（整集对白与动作体量需足够撑起约 {{TARGET_DURATION_SEC}} 秒、{{SHOT_MIN}}～{{SHOT_MAX}} 镜的完整节奏）。
- **台词极简紧凑**：单句尽量 **6～15 字**（不要超过 18 字），一问一答接得住、有节奏反差；避免长篇大论。
- `emotion` 用明确的情绪词（如：开心、得意、生气、委屈、震惊、害羞、思考、慌张、平静），方便下游直接对应角色官方立绘表情切换。
- 开头前 2 句立刻抛反常点或笑点；中段逐步升级荒诞感；结尾干脆利落收在包袱或呼应开头上。

## 输出结构（json）
{{EPISODE_SCHEMA}}

## 输出样例（仅示范结构）
{"episode_no":1,"scenes":[{"scene_no":1,"location":"花园入口","time_of_day":"日","summary":"小刻热情递上蜜饼，搭档怀疑中招。","beats":[{"type":"action","text":"小刻从画面右侧欢快滑入，高举一块金黄蜜饼","emotion":null,"speaker":null},{"type":"dialogue","speaker":"小刻","text":"要吃一个蜜饼吗！","emotion":"开心"}]}]}
