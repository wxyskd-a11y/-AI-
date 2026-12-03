"""M1 smoke: outline -> episode script -> storyboard, end to end.

By default the script replays the recorded DeepSeek fixtures under
``services/drama-api/tests/fixtures/deepseek`` so it runs without network access
or an API key. Set ``RUN_LIVE=1`` (plus ``DEEPSEEK_API_KEY``) to hit the real
DeepSeek endpoint and get a real bill estimate.

Examples
--------
    # offline replay against a throwaway SQLite file
    python scripts/smoke_m1.py --genre 重生逆袭

    # real calls, real money
    RUN_LIVE=1 DEEPSEEK_API_KEY=sk-... python scripts/smoke_m1.py --genre 重生逆袭

    # inside docker compose, against Postgres
    docker compose run --rm --build drama-api python scripts/smoke_m1.py --pg
"""

from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_DIR = REPO_ROOT / "services" / "drama-api"
# In the container the app package lives at /app/app, while the repo checkout keeps it
# under services/drama-api. Accept both layouts.
sys.path.insert(0, str(SERVICE_DIR if SERVICE_DIR.is_dir() else REPO_ROOT))

from sqlalchemy import create_engine, func, select  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.database import create_engine_for, initialize_database, make_call_logger  # noqa: E402
from app.models.script import OutlineRequest  # noqa: E402
from app.models.tables import (  # noqa: E402
    characters,
    episodes,
    llm_calls,
    metadata,
    projects,
    shots,
)
from app.project_config import COMPOSITION, DEFAULT_DURATION_SEC, shot_count_range  # noqa: E402
from app.providers.llm.deepseek import DeepSeekProvider  # noqa: E402
from app.providers.llm.fixture import (  # noqa: E402
    FixtureProvider,
    configured_storyboard_response,
    load_deepseek_response,
)
from app.providers.llm.pricing import estimate_cost_cny, is_peak  # noqa: E402
from app.rules import HIGH_RATIO_CAP  # noqa: E402
from app.services.script_service import create_outline, generate_episode_script  # noqa: E402
from app.services.storyboard_service import split_storyboard  # noqa: E402

DEFAULT_PREMISE = (
    "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她带着十年后的记忆，决定先一步掀了桌子。"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="M1 smoke test: outline -> script -> storyboard")
    parser.add_argument("--genre", default="重生逆袭", help="题材，默认 重生逆袭")
    parser.add_argument("--premise", default=DEFAULT_PREMISE, help="一句话设定")
    parser.add_argument("--title", default=None, help="剧名（不给就让模型自己想）")
    parser.add_argument("--episode-count", type=int, default=3, help="集数，默认 3")
    parser.add_argument("--aspect-ratio", choices=("16:9", "9:16"), default="16:9")
    parser.add_argument("--target-duration-sec", type=int, default=DEFAULT_DURATION_SEC)
    parser.add_argument("--content-mode", choices=("original", "fan"), default="original")
    parser.add_argument(
        "--sqlite",
        default=str(REPO_ROOT / "data" / "smoke.db"),
        help="SQLite 文件路径（默认 data/smoke.db，每次重建）",
    )
    parser.add_argument(
        "--pg",
        action="store_true",
        help="改用 .env 里的 Postgres（docker compose 内使用），忽略 --sqlite",
    )
    parser.add_argument(
        "--keep-db", action="store_true", help="保留 SQLite 文件而不是每个 run 重建"
    )
    return parser.parse_args(argv)


def build_engine(args: argparse.Namespace):
    """Return (engine, label) for either SQLite or the configured Postgres."""

    if args.pg:
        settings = load_settings()
        initialize_database(settings)
        return create_engine_for(settings), (
            f"postgres:{settings.db_host}:{settings.db_port}/{settings.postgres_db}"
        )

    path = Path(args.sqlite)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not args.keep_db:
        path.unlink()
    engine = create_engine(f"sqlite+pysqlite:///{path.as_posix()}", future=True)
    metadata.create_all(engine)
    return engine, f"sqlite:{path}"


def build_provider(engine, *, live: bool, aspect_ratio: str, target_duration_sec: int):
    call_logger = make_call_logger(engine)
    if live:
        return DeepSeekProvider(call_logger=call_logger)
    fixtures = [
        load_deepseek_response("outline_ok"),
        load_deepseek_response("episode_ok"),
        configured_storyboard_response(aspect_ratio, target_duration_sec),
    ]
    return FixtureProvider(fixtures, call_logger=call_logger)


def money(value: Decimal) -> str:
    return f"¥{value:.6f}"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parse_args(argv)

    live = os.environ.get("RUN_LIVE") == "1"
    if live and not os.environ.get("DEEPSEEK_API_KEY"):
        print("RUN_LIVE=1 但没有 DEEPSEEK_API_KEY，无法真实调用。", file=sys.stderr)
        return 2

    print("=" * 72)
    print(f"M1 smoke · {'真实调用 DeepSeek' if live else '离线回放 fixture'}")
    print("=" * 72)

    engine, label = build_engine(args)
    print(f"数据库：{label}")
    with engine.connect() as connection:
        previous_call_ids = set(connection.execute(select(llm_calls.c.id)).scalars())

    shot_min, shot_max = shot_count_range(args.target_duration_sec)
    print(
        f"画幅：{args.aspect_ratio}；目标：{args.target_duration_sec} 秒；"
        f"镜头：{shot_min}～{shot_max}"
    )
    provider = build_provider(
        engine,
        live=live,
        aspect_ratio=args.aspect_ratio,
        target_duration_sec=args.target_duration_sec,
    )
    print(f"模型：{provider.model}")

    request = OutlineRequest(
        title=args.title,
        genre=args.genre,
        premise=args.premise,
        episode_count=args.episode_count,
        aspect_ratio=args.aspect_ratio,
        target_duration_sec=args.target_duration_sec,
        content_mode=args.content_mode,
    )

    print("\n[1/3] 生成大纲 …")
    outline = create_outline(engine, provider, request)
    print(f"  剧名：{outline.outline.drama_title}")
    print(f"  简介：{outline.outline.logline}")
    for character in outline.outline.characters:
        print(f"  角色：{character.name}（{character.role}）{character.personality}")
    for plan in outline.outline.episodes:
        print(f"  第 {plan.episode_no} 集 {plan.title}：{plan.summary}")
        print(f"    钩子：{plan.end_hook}")
    for warning in outline.warnings:
        print(f"  ! {warning}")

    first_episode_no = outline.outline.episodes[0].episode_no
    first_episode_id = outline.episode_ids[first_episode_no]

    print("\n[2/3] 生成第 1 集剧本 …")
    episode = generate_episode_script(engine, provider, first_episode_id)
    for scene in episode.script.scenes:
        print(f"  场景{scene.scene_no}｜{scene.location}｜{scene.time_of_day}｜{scene.summary}")
        for beat in scene.beats:
            if beat.type == "dialogue":
                print(f"    {beat.speaker}（{beat.emotion}）：{beat.text}")
            else:
                print(f"    〔动作〕{beat.text}")
    for warning in episode.warnings:
        print(f"  ! {warning}")

    print("\n[3/3] 拆分镜 …")
    storyboard = split_storyboard(engine, provider, first_episode_id)
    for shot in storyboard.shots:
        flag = "*" if shot.importance == "high" else " "
        print(
            f" {flag}#{shot.shot_no:02d} {shot.shot_size.value:<16} {shot.motion_preset.value:<10} "
            f"{shot.render_mode.value:<12} {shot.visual_prompt}"
        )
        if shot.upgrade_reason:
            print(f"      ! 降级原因：{shot.upgrade_reason}")

    total_cny = outline.usage.cost_cny + episode.usage.cost_cny + storyboard.usage.cost_cny
    total_usd = outline.usage.cost_usd + episode.usage.cost_usd + storyboard.usage.cost_usd
    prompt_tokens = (
        outline.usage.prompt_tokens + episode.usage.prompt_tokens + storyboard.usage.prompt_tokens
    )
    completion_tokens = (
        outline.usage.completion_tokens
        + episode.usage.completion_tokens
        + storyboard.usage.completion_tokens
    )
    hit_tokens = (
        outline.usage.cache_hit_tokens
        + episode.usage.cache_hit_tokens
        + storyboard.usage.cache_hit_tokens
    )
    miss_tokens = (
        outline.usage.cache_miss_tokens
        + episode.usage.cache_miss_tokens
        + storyboard.usage.cache_miss_tokens
    )
    peak_cost, _ = estimate_cost_cny(
        provider.model,
        cache_hit_tokens=hit_tokens,
        cache_miss_tokens=miss_tokens,
        completion_tokens=completion_tokens,
    )

    print("\n" + "-" * 72)
    print("token 与费用")
    print("-" * 72)
    print(
        f"  LLM 调用次数     {outline.usage.calls + episode.usage.calls + storyboard.usage.calls}"
    )
    print(f"  prompt tokens    {prompt_tokens}（命中 {hit_tokens} / 未命中 {miss_tokens}）")
    print(f"  completion token {completion_tokens}")
    print(f"  合计 tokens      {prompt_tokens + completion_tokens}")
    print(f"  本次费用         {money(total_cny)}  ≈ ${total_usd:.6f}（按 1 USD = 7.2 CNY）")
    print(f"  若全按高峰价     {money(peak_cost)}")
    print(f"  当前时段         {'高峰' if is_peak() else '空闲'}")

    stats = storyboard.stats
    print("\n" + "-" * 72)
    print("验收")
    print("-" * 72)

    checks: list[tuple[str, bool, str]] = []
    with engine.connect() as connection:
        project_count = connection.execute(
            select(func.count()).select_from(projects).where(projects.c.id == outline.project_id)
        ).scalar_one()
        character_count = connection.execute(
            select(func.count())
            .select_from(characters)
            .where(characters.c.project_id == outline.project_id)
        ).scalar_one()
        episode_count = connection.execute(
            select(func.count())
            .select_from(episodes)
            .where(episodes.c.project_id == outline.project_id)
        ).scalar_one()
        shot_count = connection.execute(
            select(func.count()).select_from(shots).where(shots.c.episode_id == first_episode_id)
        ).scalar_one()
        call_count = len(
            set(connection.execute(select(llm_calls.c.id)).scalars()) - previous_call_ids
        )

    print("  以下项目、角色和集数仅统计本轮产物；调用记录仅统计本轮新增。")
    checks.append(("projects 表 1 条", project_count == 1, f"实际 {project_count}"))
    checks.append(("characters 表 ≥3 条", character_count >= 3, f"实际 {character_count}"))
    checks.append(
        (
            f"episodes 表 {args.episode_count} 条",
            episode_count == args.episode_count,
            f"实际 {episode_count}",
        )
    )
    checks.append(
        (
            f"第 1 集镜头 {shot_min}~{shot_max} 条",
            shot_min <= shot_count <= shot_max,
            f"实际 {shot_count}",
        )
    )
    checks.append(
        (
            f"high 镜头占比 ≤ {int(HIGH_RATIO_CAP * 100)}%",
            stats["high_ratio"] <= HIGH_RATIO_CAP,
            f"实际 {stats['high_count']}/{shot_count} = {stats['high_ratio']:.1%}",
        )
    )
    checks.append(("llm_calls 表 ≥3 条", call_count >= 3, f"实际 {call_count}"))
    checks.append(("三个接口的 usage 都非 0", total_cny > 0, money(total_cny)))
    if not live:
        checks.append(
            (
                "三步提示词含项目构图和动态镜头范围",
                all(
                    COMPOSITION[args.aspect_ratio] in messages[1]["content"]
                    and f"{shot_min}～{shot_max}" in messages[1]["content"]
                    for messages in provider.calls
                ),
                f"{args.aspect_ratio} / {shot_min}～{shot_max}",
            )
        )

    failed = 0
    for name, ok, detail in checks:
        print(f"  {'[PASS]' if ok else '[FAIL]'} {name}（{detail}）")
        if not ok:
            failed += 1

    print("\n" + "=" * 72)
    print("全部通过。" if failed == 0 else f"{failed} 项未通过。")
    print("=" * 72)

    engine.dispose()
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
