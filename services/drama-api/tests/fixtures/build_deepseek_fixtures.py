"""Generate the recorded DeepSeek responses used by tests and the dry-run smoke.

Run with ``python tests/fixtures/build_deepseek_fixtures.py`` from
``services/drama-api``.  Each file is a complete API response envelope
(``choices[0].message.content`` holds the JSON string, ``usage`` carries token
counters) so the fixture provider exercises the real parsing path.
"""

from __future__ import annotations

import json
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent / "deepseek"

CONTENT_OUTLINE = {
    "drama_title": "重生后我踹了渣男",
    "logline": "被未婚夫与闺蜜联手害死的她重生回订婚宴当晚，这一次她先一步掀了桌子。",
    "characters": [
        {
            "name": "林晚",
            "role": "女主·重生复仇者",
            "appearance_prompt": (
                "26 岁女性，鹅蛋脸，黑色长直发及腰，身形纤细，常穿米白色真丝衬衫，左眼角有一颗泪痣"
            ),
            "personality": "表面温顺退让，开口前先看三秒，反击时一句话封死对方退路",
        },
        {
            "name": "周砚",
            "role": "男主·破产继承人",
            "appearance_prompt": "29 岁男性，三七分背头，浅褐色风衣，身形高瘦，右手虎口有一道旧疤",
            "personality": "说话慢半拍，习惯用玩笑藏住算计，认定的事绝不回头",
        },
        {
            "name": "苏晴",
            "role": "反派·假闺蜜",
            "appearance_prompt": "25 岁女性，栗色大波浪，妆容精致，常戴细金链，笑起来露一颗虎牙",
            "personality": "擅长示弱博同情，翻脸时秒变冷硬，最怕被人当众揭穿",
        },
        {
            "name": "沈墨",
            "role": "男二·幕后资本",
            "appearance_prompt": (
                "34 岁男性，寸头，深灰高定西装，金丝边眼镜，指节修长常年戴一枚素圈戒指"
            ),
            "personality": "话极少，永远先算清代价再开口，情绪只在极小的动作里露出来",
        },
    ],
    "episodes": [
        {
            "episode_no": 1,
            "title": "第1集 醒来",
            "summary": (
                "林晚在订婚宴的洗手间里重新睁开眼，镜子里是十年前的自己，"
                "门外传来周砚与苏晴密谋侵吞她家产的声音，她掏出手机按下录音键。"
            ),
            "end_hook": "录音结束，门外忽然安静了",
        },
        {
            "episode_no": 2,
            "title": "第2集 掀桌",
            "summary": (
                "林晚回到宴会厅，在双方父母敬酒时播放录音，全场哗然，"
                "周砚当众否认并反咬她精神失常，苏晴哭着替自己辩解，林晚拿出第二份证据。"
            ),
            "end_hook": "她亮出的第二份证据，签名是父亲的",
        },
        {
            "episode_no": 3,
            "title": "第3集 反手",
            "summary": (
                "林晚当众撕毁婚约，周家股票应声下跌，苏晴被家族除名。"
                "宴会厅外下着雨，沈墨递给她一张名片，说有人愿意买下她父亲留下的全部债务。"
            ),
            "end_hook": "名片背面写着她父亲的死期",
        },
    ],
}

CONTENT_EPISODE_1 = {
    "episode_no": 1,
    "scenes": [
        {
            "scene_no": 1,
            "location": "酒店洗手间",
            "time_of_day": "夜",
            "summary": "林晚在镜前确认自己重生，隔着门听见周砚与苏晴的密谋，掏出手机录音。",
            "beats": [
                {
                    "type": "action",
                    "speaker": None,
                    "text": "镜面雾气散开，林晚抬头，看见一张年轻了十年的脸",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "林晚",
                    "text": "这双手，还是我的。",
                    "emotion": "不可置信",
                },
                {
                    "type": "action",
                    "speaker": None,
                    "text": "门外传来高跟鞋与皮鞋交错的脚步声，压低的说话声贴着门缝钻进来",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "苏晴",
                    "text": "她签完字就送她去机场。",
                    "emotion": "轻描淡写",
                },
                {"type": "dialogue", "speaker": "周砚", "text": "路上别出事。", "emotion": "低笑"},
                {
                    "type": "action",
                    "speaker": None,
                    "text": "林晚的手指在手机屏幕上停住，按下录音键",
                    "emotion": None,
                },
            ],
        },
        {
            "scene_no": 2,
            "location": "宴会厅主桌旁",
            "time_of_day": "夜",
            "summary": "林晚回到宴会厅，在敬酒环节当众播放录音，全场哗然。",
            "beats": [
                {
                    "type": "action",
                    "speaker": None,
                    "text": "水晶灯下酒杯相碰，林晚端着杯子穿过人群",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "林晚父亲",
                    "text": "小晚，来给周叔叔敬酒。",
                    "emotion": "欣慰",
                },
                {
                    "type": "dialogue",
                    "speaker": "林晚",
                    "text": "爸，先放段录音。",
                    "emotion": "平静",
                },
                {
                    "type": "action",
                    "speaker": None,
                    "text": "手机举高，苏晴与周砚的声音从音箱里炸开，宾客瞬间安静",
                    "emotion": None,
                },
                {"type": "dialogue", "speaker": "苏晴", "text": "这是合成的！", "emotion": "惊惶"},
                {
                    "type": "dialogue",
                    "speaker": "周砚",
                    "text": "她最近精神不太好。",
                    "emotion": "强撑镇定",
                },
            ],
        },
        {
            "scene_no": 3,
            "location": "宴会厅门外雨廊",
            "time_of_day": "夜",
            "summary": "林晚当众撕毁婚约，周砚追出来反被一句话堵住。",
            "beats": [
                {
                    "type": "action",
                    "speaker": None,
                    "text": "雨线斜织，林晚把婚约书撕成两半，纸屑落在积水里",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "林晚",
                    "text": "婚约作废，账我会慢慢算。",
                    "emotion": "冷淡",
                },
                {"type": "dialogue", "speaker": "周砚", "text": "你玩得起吗？", "emotion": "咬牙"},
                {
                    "type": "dialogue",
                    "speaker": "林晚",
                    "text": "上一次我没玩。",
                    "emotion": "讥讽",
                },
            ],
        },
        {
            "scene_no": 4,
            "location": "酒店车道",
            "time_of_day": "夜",
            "summary": "雨里，沈墨撑伞递来名片，说有人要买下林家的全部债务。",
            "beats": [
                {
                    "type": "action",
                    "speaker": None,
                    "text": "黑色轿车停在台阶下，车灯把雨照成一片白",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "沈墨",
                    "text": "林小姐，有人想买你家的债。",
                    "emotion": "平静",
                },
                {"type": "dialogue", "speaker": "林晚", "text": "利息怎么算？", "emotion": "警惕"},
                {
                    "type": "action",
                    "speaker": None,
                    "text": "沈墨把名片递过来，伞沿的水滴落在名片上，背面有一行手写日期",
                    "emotion": None,
                },
                {
                    "type": "dialogue",
                    "speaker": "沈墨",
                    "text": "先看清日期。",
                    "emotion": "意味深长",
                },
            ],
        },
    ],
}

_SHOT_TEMPLATES = [
    (
        "场景1 酒店洗手间",
        "medium_close",
        "缓慢推进",
        "中近景，林晚站在洗手台前抬头看向镜面，冷白顶光从上方打下，镜面雾气未散，她眼神从茫然转为清明，主体居中，四周留白",
    ),
    (
        "场景1 酒店洗手间",
        "close_up",
        "轻微晃动",
        "近景，林晚的手指停在手机录音键上，指节泛白，洗手间灯管在画面上方形成一道冷光横切，背景虚化，人物不贴边",
    ),
    (
        "场景1 酒店洗手间",
        "extreme_close_up",
        "静止",
        "大特写，手机屏幕的录音波形在暗处亮起，冷调环境光打在指尖，画面留出大片暗部，居中构图",
    ),
    (
        "场景1 酒店洗手间",
        "wide",
        "向左横移",
        "全景，洗手间门外走廊尽头透进暖黄灯光，门上贴着一道细长人影，林晚的背影停在门内侧，构图留出左右空间",
    ),
    (
        "场景2 宴会厅主桌旁",
        "full",
        "向右横移",
        "全景，水晶灯下长桌铺开，宾客举杯交错，暖金主光，林晚穿过人群向主桌走，画面中部留出运镜余量",
    ),
    (
        "场景2 宴会厅主桌旁",
        "medium",
        "缓慢拉远",
        "中景，林晚举起手机，周围宾客的脸在半明半暗中转向她，顶光形成柔和轮廓，主体居中，两侧留白",
    ),
    (
        "场景2 宴会厅主桌旁",
        "close_up",
        "缓慢推进",
        "近景，苏晴下意识后退半步，睫毛轻颤，背景吊灯散成光斑，冷白补光压在她脸侧，构图偏中部",
    ),
    (
        "场景2 宴会厅主桌旁",
        "medium_close",
        "静止",
        "中近景，周砚端着酒杯的手停在半空，笑容僵在脸上，暖光从侧面切过下颌，人物位于画面黄金分割处",
    ),
    (
        "场景2 宴会厅主桌旁",
        "wide",
        "从上往下俯拍",
        "全景俯拍，宴会厅人群像被按下暂停键，只有林晚站在中央，顶光形成放射状阴影，四周留出大面积空间",
    ),
    (
        "场景3 宴会厅门外雨廊",
        "medium",
        "手持晃动",
        "中景，雨线斜织，林晚把婚约书撕成两半，纸屑在雨里翻飞，廊灯把水汽照成暖橘色，人物居中偏左",
    ),
    (
        "场景3 宴会厅门外雨廊",
        "close_up",
        "缓慢推进",
        "近景，林晚抬眼看向台阶下的周砚，雨水顺着发梢落下，冷调环境光与暖色廊灯对撞，画面留白充分",
    ),
    (
        "场景3 宴会厅门外雨廊",
        "full",
        "向左平移",
        "全景，两人隔着一地积水对峙，雨幕把背景压成灰色，构图对称，主体保持在中部三分之一",
    ),
    (
        "场景4 酒店车道",
        "wide",
        "缓慢推近",
        "全景，黑色轿车停在台阶下，车灯把雨照成一片白，林晚站在台阶顶端，逆光剪影，画面下方留出地面空间",
    ),
    (
        "场景4 酒店车道",
        "medium_close",
        "静止",
        "中近景，沈墨撑伞站在车门外，镜片反着车灯光，神情平静，冷白光从侧后方打来，人物居中偏右",
    ),
    (
        "场景4 酒店车道",
        "extreme_close_up",
        "轻微晃动",
        "大特写，名片被递到镜头前，雨水在纸面晕开，背面手写日期被水浸得半透，暗部占画面大半，主体居中",
    ),
]

_DIALOGUES = [
    [],
    [{"speaker": "林晚", "text": "这双手，还是我的。", "emotion": "不可置信"}],
    [],
    [{"speaker": "苏晴", "text": "她签完字就送她去机场。", "emotion": "轻描淡写"}],
    [{"speaker": "林晚", "text": "爸，先放段录音。", "emotion": "平静"}],
    [{"speaker": "苏晴", "text": "这是合成的！", "emotion": "惊惶"}],
    [],
    [{"speaker": "周砚", "text": "她最近精神不太好。", "emotion": "强撑镇定"}],
    [],
    [{"speaker": "林晚", "text": "婚约作废，账我会慢慢算。", "emotion": "冷淡"}],
    [{"speaker": "周砚", "text": "你玩得起吗？", "emotion": "咬牙"}],
    [{"speaker": "林晚", "text": "上一次我没玩。", "emotion": "讥讽"}],
    [],
    [{"speaker": "沈墨", "text": "林小姐，有人想买你家的债。", "emotion": "平静"}],
    [{"speaker": "沈墨", "text": "先看清日期。", "emotion": "意味深长"}],
]

_TAG_POOL = [
    ["开场钩子", "镜面", "冷光"],
    ["特写", "手机", "紧张"],
    ["大特写", "录音", "暗调"],
    ["走廊", "影子", "踌躇"],
    ["宴会厅", "人群", "暖光"],
    ["对峙", "手机", "全场"],
    ["反派", "心虚", "光斑"],
    ["渣男", "僵住", "侧光"],
    ["俯拍", "静止", "群像"],
    ["雨夜", "撕纸", "廊灯"],
    ["情绪特写", "雨水", "对撞"],
    ["对峙", "雨幕", "对称"],
    ["车灯", "逆光", "剪影"],
    ["男二", "冷笑", "侧光"],
    ["钩子", "名片", "手写日期"],
]


def make_shots(high_count: int, total: int = 15) -> dict:
    shots = []
    for index in range(total):
        scene, size, move, prompt = _SHOT_TEMPLATES[index % len(_SHOT_TEMPLATES)]
        is_high = index < high_count
        tags = list(_TAG_POOL[index % len(_TAG_POOL)])
        shots.append(
            {
                "shot_no": index + 1,
                "scene": scene,
                "shot_size": size,
                "camera_move": move,
                "visual_prompt": prompt,
                "dialogue": _DIALOGUES[index % len(_DIALOGUES)],
                "narration": "",
                "importance": "high" if is_high else "mid",
                "render_mode": "ai_video" if is_high else "still_motion",
                "motion_preset": [
                    "push_in",
                    "shake",
                    "static",
                    "pan_left",
                    "pan_right",
                    "pull_out",
                    "push_in",
                    "static",
                    "tilt_down",
                    "shake",
                    "push_in",
                    "pan_left",
                    "pull_out",
                    "static",
                    "shake",
                ][index % 15],
                "tags": tags,
            }
        )
    return {"shots": shots}


def envelope(
    content: object,
    *,
    prompt_tokens: int = 1200,
    completion_tokens: int = 800,
    cache_hit: int = 400,
    finish_reason: str = "stop",
) -> dict:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_cache_hit_tokens": cache_hit,
            "prompt_cache_miss_tokens": prompt_tokens - cache_hit,
            "prompt_tokens_details": {"cached_tokens": cache_hit},
            "completion_tokens_details": {"reasoning_tokens": 0},
        },
    }


def build() -> dict[str, dict]:
    bad_schema = json.loads(json.dumps(CONTENT_OUTLINE, ensure_ascii=False))
    bad_schema["episodes"] = bad_schema["episodes"][:2]
    for key in ("logline",):
        bad_schema.pop(key, None)

    bad_numbering = json.loads(json.dumps(CONTENT_OUTLINE, ensure_ascii=False))
    numbered = bad_numbering["episodes"]
    numbered[1]["episode_no"] = 3
    numbered[2]["episode_no"] = 3

    return {
        "outline_ok": envelope(CONTENT_OUTLINE, prompt_tokens=2400, completion_tokens=1200),
        "outline_bad_schema": envelope(bad_schema, prompt_tokens=2400, completion_tokens=600),
        "outline_bad_numbering": envelope(
            bad_numbering, prompt_tokens=2400, completion_tokens=1100
        ),
        "episode_ok": envelope(CONTENT_EPISODE_1, prompt_tokens=2600, completion_tokens=1500),
        "storyboard_ok": envelope(make_shots(3), prompt_tokens=3000, completion_tokens=2600),
        "storyboard_too_many_high": envelope(
            make_shots(8), prompt_tokens=3000, completion_tokens=2700
        ),
        "storyboard_too_many_shots": envelope(
            make_shots(3, total=20), prompt_tokens=3000, completion_tokens=3400
        ),
        "storyboard_too_few": envelope(
            make_shots(2, total=10), prompt_tokens=3000, completion_tokens=1800
        ),
        "storyboard_invalid_json": envelope(
            '{"shots":[{"shot_no":1,"scene":"场景1',
            prompt_tokens=3000,
            completion_tokens=1200,
            finish_reason="length",
        ),
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, payload in build().items():
        path = OUT_DIR / f"{name}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {path.name}")


if __name__ == "__main__":
    main()
