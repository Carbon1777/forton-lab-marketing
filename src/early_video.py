"""После вечернего превью запустить только одобренное видео на 19:00 МСК."""
from __future__ import annotations

import datetime as dt
import os
import time
from dataclasses import replace
from pathlib import Path

from src.plan_reader import parse_plan, parse_plan_text
from src.plan_writer import dispatch_publish_verified, fetch_file

MSK = dt.timezone(dt.timedelta(hours=3))


def now_msk():
    return dt.datetime.now(MSK)


def live_entry(path, original):
    """Одобрение меняет статус в main, а checkout сделан на момент превью."""
    text, _ = fetch_file(os.environ["BOT_DISPATCH_PAT"], os.environ["REPO_OWNER"],
                         os.environ["REPO_NAME"], path.as_posix())
    plan = parse_plan_text(text, path)
    matches = [e for e in plan.entries if e.slug == original.slug]
    return matches[0] if len(matches) == 1 else None


def main() -> int:
    start = now_msk()
    target = start.replace(hour=19, minute=0, second=0, microsecond=0)
    cutoff = target + dt.timedelta(minutes=30)
    if start.hour < 18 or start >= cutoff:
        return 0
    path = Path("plans") / f"monthly_plan_{start:%Y-%m}.md"
    if not path.is_file():
        return 0
    slots = [e for e in parse_plan(path).entries
             if e.date == start.date() and e.extras.get("publish_at_msk") == "19:00"
             and any(m.role == "video" for m in e.media)]
    if not slots:
        return 0
    if len(slots) != 1:
        raise ValueError("На 19:00 найдено несколько видео. Нужна проверка плана.")

    original = slots[0]
    approved = live_entry(path, original)
    if not approved or approved.status != "scheduled":
        return 0
    # Меняется только статус. Перенос, замена файла, текста или каналов отменяют запуск.
    if approved != replace(original, status="scheduled"):
        return 0
    delay = (target - now_msk()).total_seconds()
    if delay > 0:
        print(f"{approved.slug}: одобрено, ждём 19:00 МСК", flush=True)
        time.sleep(delay)
    if live_entry(path, original) != approved or not target <= now_msk() < cutoff:
        return 0
    return 0 if dispatch_publish_verified(approved.slug) else 1


if __name__ == "__main__":
    raise SystemExit(main())
