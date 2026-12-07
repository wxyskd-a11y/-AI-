请把这集剧本拆成 **官方立绘分层动态漫（puppet）** 分镜表，输出 json 对象。画幅 {{ASPECT_RATIO}}，本集目标时长 {{TARGET_DURATION_SEC}} 秒。

## 本集信息
- 剧名：{{DRAMA_TITLE}}
- 第 {{EPISODE_NO}} 集
- 角色名单（`layers[].character` 与 `dialogue[].speaker` 只能引用这些名字）：{{CHARACTERS}}

## 剧本
{{SCRIPT_JSON|json}}

## 分层立绘分镜要求
- 平均每镜头 4～6 秒，拆 {{SHOT_MIN}}～{{SHOT_MAX}} 个镜头；`shot_no` 从 1 连续编号。
- **混合渲染规则**：普通镜头（`importance` 为 `low` / `mid`）一律填 `shot_type: "puppet"`（复用 PRTS 导入的场景背景与干员立绘差分合成，节省生图成本）；仅高潮/反转/名场面重点镜头（`importance: "high"`，全集最多 {{MAX_HIGH}} 镜）可选填 `shot_type: "full_image"` 交由外部 CG（如 ChatGPT Plus）或 Gemini 参考角色立绘整图补画（或进一步升级动态视频），其余镜头保持 `"puppet"`。
- `background` 填简短稳定的场景背景 key（同场景多镜头复用同一个 key，如 `"罗德岛办公室"`、`"宿舍走廊"`，便于绑定 PRTS AVG 剧情背景）。
- `layers` 是本镜出场的角色立绘数组（**每镜 1～3 人**），每项含：
  - `character`：角色名
  - `position`：`left` / `center` / `right` / `fg_left` / `fg_right`（过肩镜头把前景角色放 `fg_left` 或 `fg_right` 且 `view="back"`）
  - `view`：`front` 或 `back`
  - `expression`：只能从 `neutral / happy / smug / angry / sad / surprised / shy / thinking / panic` 中选
  - `scale`：0.8～1.3（特写独镜可用 1.15～1.25）
  - `enter`：`none / slide_left / slide_right / rise`（新出场或突然凑近时用滑入/升起）
  - `anchor`：`auto`（或 `stand` / `flush`）
  - `action`（立绘动态演出，必须忠实承接剧本中标出的动作！）：`none`（静止站立）/ `spin`（激动狂喜原地旋转）/ `wobble_spin`（激昂左右摇摆）/ `dash`（乱跑快速左右移动）/ `run_away`（连夜逃跑冲出画面）/ `lie_down`（跪下崩溃/躺平横放 90 度）/ `kneel`（滑跪求饶）/ `hop`（开心原地蹦跳）/ `nod`（认真点头）/ `shake_head`（疯狂摇头否认）
- `dialogue` 每句含 `{speaker, text, emotion, expression}`，`expression` 取上面 9 类标准表情之一，单句不超过 18 字；**必须原样保留剧本台词中的关键梗句与专有名词，严禁改写、删减或替换成同义词**。
- `transition_in` 取 `cut / fade_black / flash`（开场可用 `fade_black`，震惊/反转包袱可用 `flash`，日常对切用 `cut`）。
- `overlay`：默认填 `"none"`（如需全屏特效，请优先用下方统一的 `props` 贴纸并设 `slot: "fullscreen"`）。
- `props`（统一道具/特效贴纸层，可选 0～3 个；**只允许使用用户素材库里实际存在的名称**，当前可用：{{AVAILABLE_STICKERS}}；若为“无”则一律填 `[]`，严禁编造）：
  - 每项 `{key, target, slot, scale, enter, motion, z_order}`
  - `slot`：`fullscreen`（铺满全屏作氛围/边框特效）/ `head`（挂角色头顶作情绪特效）/ `eyes` / `hand` / `side_left` / `side_right` / `foreground` / `center`（作道具）
  - `target`：挂靠的角色名（全屏或放屏幕中央时省略）
  - `enter`：`none / pop / drop / slide_left / slide_right / slide_up`
  - `motion`（循环微动）：`none / pulse`（跳动缩放）/ `float`（漂浮）/ `shake`（颤抖）/ `spin`（旋转）
  - `z_order`：`front` 或 `back`
- `sfx` 可选 0～2 个内置搞笑音效 key：`pop / boing / shock / sparkle / whoosh / bonk`（滑入配 `boing`，震惊配 `shock`，亮闪闪配 `sparkle`，吐槽配 `bonk`）。
- `scene`、`shot_size`（{{SHOT_SIZES}}）、`camera_move`、`motion_preset`（{{MOTION_PRESETS}}）、`visual_prompt`（60～120 字，无文字、{{COMPOSITION}}）、`importance`（high 不超过 20%，最多 {{MAX_HIGH}} 镜）、`render_mode`、`tags` 照常填写。

## 输出结构（json）
{{SHOT_SCHEMA}}

## 输出样例（仅示范结构）
{"shots":[{"shot_no":1,"scene":"场景1 花园入口","shot_size":"medium","camera_move":"固定","visual_prompt":"中景，花园入口，小刻从右侧滑入递蜜饼，表情开心元气，画面无文字，{{COMPOSITION}}","dialogue":[{"speaker":"小刻","text":"要吃一个蜜饼吗！","emotion":"开心","expression":"happy"}],"narration":"","importance":"mid","render_mode":"still_motion","motion_preset":"static","tags":["开场","蜜饼"],"shot_type":"puppet","background":"花园入口","layers":[{"character":"小刻","position":"right","view":"front","expression":"happy","scale":1.0,"enter":"slide_right","anchor":"auto"}],"transition_in":"fade_black","overlay":"halftone","sfx":["boing"]}]}
