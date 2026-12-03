请把给定的一集大纲扩写成可拍摄的分场景剧本，输出 json 对象。

## 本集信息
- 剧名：{{DRAMA_TITLE}}
- 题材：{{GENRE}}
- 全剧一句话梗概：{{LOGLINE}}
- 第 {{EPISODE_NO}} 集：{{EPISODE_TITLE}}
- 本集剧情：{{EPISODE_SUMMARY}}
- 本集结尾钩子（最后必须落到这里）：{{END_HOOK}}
- 上一集回顾（可能为空）：{{PREV_RECAP}}
- 画幅：{{ASPECT_RATIO}}；每集目标时长 {{TARGET_DURATION_SEC}} 秒。
- 平均每镜头 4～6 秒，按 {{SHOT_MIN}}～{{SHOT_MAX}} 个镜头规划本集剧情容量。
- 构图约束：{{COMPOSITION}}。

## 角色（必须使用这些名字说话）
{{CHARACTERS}}

## 写作要求
- 拆 {{SCENE_MIN}}～{{SCENE_MAX}} 个场景，`scene_no` 从 1 连续编号；每场只换一次地点或时间，不要出现“若干天后”这类跳切。
- `location` 写具体地点，如“酒店洗手间”“宴会厅主桌旁”。
- `time_of_day` 只能是：日、夜、黄昏、清晨。
- `summary` 一句话写清这场戏的目的与结果，20～60 字。
- 每场 4～12 个 `beats`，按发生顺序排列，`type` 只能是 dialogue（对白）或 action（动作/画面描述）。
- 对白必须短、口语化，**单句尽量不超过 20 个字**，绝对不超过 25 个字；不要把背景交代塞进台词。
- `speaker` 必须是上面角色列表里的名字；`emotion` 用 2～4 个字写情绪，如“强撑镇定”“讥讽”。
- action 类型只写画面与动作，不写心理活动，不写“她心想”。
- 全剧开头 3 秒要有钩子：第 1 集的第 1 个场景，前 2 个 beat 之内必须出现能抓住人的画面或台词。
- 最后一场、最后一个 beat 必须落在本集结尾钩子上，制造追看欲望。
- 每场都要有明确的“谁想干什么、被谁拦、结果如何”，不要写纯抒情段落。

## 输出结构（json）
{{EPISODE_SCHEMA}}

## 输出样例（仅示范结构）
{"episode_no":1,"scenes":[{"scene_no":1,"location":"酒店洗手间","time_of_day":"夜","summary":"林晚在镜子前确认自己重生，门外传来未婚夫与闺蜜的密谋。","beats":[{"type":"action","text":"镜面雾气散开，林晚抬头，看见一张年轻了十年的脸","emotion":null,"speaker":null},{"type":"dialogue","speaker":"林晚","text":"这双手……还是我的。","emotion":"不可置信"}]}]}
