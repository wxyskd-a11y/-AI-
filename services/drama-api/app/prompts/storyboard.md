请把这集剧本拆成分镜表，输出 json 对象。画幅 {{ASPECT_RATIO}}，本集目标时长 {{TARGET_DURATION_SEC}} 秒。

## 本集信息
- 剧名：{{DRAMA_TITLE}}
- 第 {{EPISODE_NO}} 集
- 角色名单（画面里只能引用这些名字，不要写外貌）：{{CHARACTERS}}

## 剧本
{{SCRIPT_JSON|json}}

## 分镜要求
- 平均每镜头 4～6 秒，拆 {{SHOT_MIN}}～{{SHOT_MAX}} 个镜头；按剧本顺序，`shot_no` 从 1 连续编号，不跳号不重复。
- `scene` 用“场景编号+地点”的形式，例如“场景1 酒店洗手间”，必须与剧本场景对应。
- `shot_size` 只能是：{{SHOT_SIZES}}。
- `camera_move` 用一句话写运镜方式，例如“缓慢推进到面部”“横向跟拍”。
- `motion_preset` 只能取这八个值之一：{{MOTION_PRESETS}}。
  一般情况下镜头运动已经写在 camera_move 里时，preset 取与之一致的值；情绪爆点可用 shake。
- `visual_prompt` 只描述画面本身，60～120 字，必须包含：景别、构图、光线氛围、人物动作、表情。
  - **不要重复角色外貌**（发型、脸型、服装细节一律不写），直接写角色名，例如“林晚站在洗手台前，手撑台面”，外貌由后续步骤从角色档案注入。
  - **画面中不要出现任何文字**：不写字幕、招牌文字、手机屏幕内容、书页文字。
  - **人物不要贴边构图**：{{COMPOSITION}}。
  - 不要写镜头运动词（那是 camera_move 的事），不要写配乐和对白。
- `dialogue` 是本镜头内的对白数组，元素为 {speaker, text, emotion}；`speaker` 必须是上面角色名单里的名字，`text` 直接取自剧本台词，单句不超过 20 字；**必须原样保留剧本台词中的关键梗句与专有名词，严禁改写或删减**；没有对白的镜头给空数组。
- `narration` 是本镜头需要的旁白，没有就留空字符串；旁白不超过 40 字。
- `importance` 只能是 low / mid / high。**只有真正的高潮、情绪特写、打斗或强冲击镜头才标 high**；high 的数量不得超过本集镜头总数的 20%（即 {{SHOT_MAX}} 个镜头里最多 {{MAX_HIGH}} 个），其余用 mid，过渡镜头用 low。
- `render_mode` 是给下游的建议值：high 镜头建议 ai_video（需要真实运动），其余建议 still_motion（静图+运镜）。
- `tags` 每个镜头 1～4 个短标签，用于检索与素材复用，例如“雨夜”“近景”“对峙”。
- 整集节奏：第 1 个镜头要在 3 秒内给出钩子画面；最后 1～2 个镜头落在本集悬念上。

## 输出结构（json）
{{SHOT_SCHEMA}}

## 输出样例（仅示范结构）
{"shots":[{"shot_no":1,"scene":"场景1 酒店洗手间","shot_size":"medium_close","camera_move":"缓慢推进","visual_prompt":"中近景，林晚站在洗手台前抬头看向镜面，冷白顶光从上方打下，镜面雾气未散，她眼神从茫然转为清明，{{COMPOSITION}}","dialogue":[],"narration":"","importance":"high","render_mode":"ai_video","motion_preset":"push_in","tags":["开场钩子","镜面","冷光"]}]}
