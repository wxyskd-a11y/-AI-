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

## 本期硬要求（来自本项目风格设定，优先级高于下面的写作要求）
{{STYLE_NOTES}}

- 上面用「」括起来的字样是**必须原样照抄的台词素材**，不是提示：至少有一句 `dialogue.text` 要和它完全一致，标点、数字写法都不能改。
- 只把它写进 `summary` 或让角色换个说法提一句，都算没做到；也不要解释这个梗是什么意思。
- 台词里要出现本集核心梗的原话，其余场次围绕它反复加码。

## 搞笑小剧场写作要求
- 拆 {{SCENE_MIN}}～{{SCENE_MAX}} 个场景，`scene_no` 从 1 连续编号，尽量复用 1～2 个固定地点（便于背景板复用）。
- `time_of_day` 只能是：日、夜、黄昏、清晨。
- `summary` 20～60 字，写清这一段的笑点铺垫或包袱。
- 每场 10～20 个 `beats`，`type` 为 dialogue 或 action。
- **篇幅按目标时长写满**：本集目标 {{TARGET_DURATION_SEC}} 秒，所有 `dialogue.text` 加起来**不少于 {{DIALOGUE_MIN_CHARS}} 字**。不够就是没写完，把理由升级、把围观人数加上去，不要靠注水复述。
- **台词极简紧凑**：单句尽量 **6～18 字**（硬上限 22 字，超了就拆成两句，宁可多一句也不要一句长），一问一答接得住、有节奏反差；避免长篇大论。要靠句数多、来回快撑长度，不靠长句子。
- `emotion` 用明确的情绪词（如：开心、得意、生气、委屈、震惊、害羞、思考、慌张、平静），方便下游直接对应角色官方立绘表情切换。
- 开头前 2 句立刻抛反常点或笑点；中段逐步升级荒诞感；结尾干脆利落收在包袱或呼应开头上。

## 输出结构（json）
{{EPISODE_SCHEMA}}

## 输出样例（仅示范结构）
{"episode_no":1,"scenes":[{"scene_no":1,"location":"花园入口","time_of_day":"日","summary":"小刻热情递上蜜饼，搭档怀疑中招。","beats":[{"type":"action","text":"小刻从画面右侧欢快滑入，高举一块金黄蜜饼","emotion":null,"speaker":null},{"type":"dialogue","speaker":"小刻","text":"要吃一个蜜饼吗！","emotion":"开心"}]}]}
