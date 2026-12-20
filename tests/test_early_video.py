"""Синтетические часы и план. Ни одного запроса к GitHub или Telegram."""
import datetime as dt
from unittest.mock import Mock

import pytest

from src import early_video as ev
from src.plan_writer import _mutate_entry_status

PLAN = """---
month: 2026-12
---
## 2026-12-22
```yaml
slug: video-test
channels: [tg, yt]
publish_at_msk: '19:00'
media:
- path: assets/video/demo.mp4
  sha256: abc
  role: video
status: draft
```

Первый ролик.

## 2026-12-22
```yaml
slug: other
channels: [tg]
publish_at_msk: '20:00'
media:
- path: assets/video/later.mp4
  sha256: def
  role: video
status: scheduled
```

Другой выпуск.
"""
APPROVED = _mutate_entry_status(PLAN, "video-test", "scheduled", {"scheduled_for": "19:00"})


@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans/monthly_plan_2026-12.md").write_text(PLAN)
    for key in ("BOT_DISPATCH_PAT", "REPO_OWNER", "REPO_NAME"):
        monkeypatch.setenv(key, "test")
    current = [dt.datetime(2026, 12, 22, 18, 12, tzinfo=ev.MSK)]
    monkeypatch.setattr(ev, "now_msk", lambda: current[0])
    def advance(seconds):
        current[0] += dt.timedelta(seconds=seconds)
    monkeypatch.setattr(ev, "time", Mock(sleep=Mock(side_effect=advance)))
    monkeypatch.setattr(ev, "fetch_file", Mock(return_value=(APPROVED, "sha")))
    monkeypatch.setattr(ev, "dispatch_publish_verified", Mock(return_value=True))
    return current


def test_dispatch_once_at_19_after_approval(clock):
    assert ev.main() == 0
    ev.time.sleep.assert_called_once_with(48 * 60)
    assert clock[0].isoformat() == "2026-12-22T19:00:00+03:00"
    assert ev.fetch_file.call_count == 2
    ev.dispatch_publish_verified.assert_called_once_with("video-test")
    ev.fetch_file.return_value = (APPROVED.replace("status: scheduled", "status: published"), "new")
    assert ev.main() == 0
    ev.dispatch_publish_verified.assert_called_once()


@pytest.mark.parametrize("status", ["draft", "skipped", "expired", "published", "approved"])
def test_no_bot_approval(clock, status):
    ev.fetch_file.return_value = (_mutate_entry_status(PLAN, "video-test", status, {}), "sha")
    assert ev.main() == 0
    ev.time.sleep.assert_not_called()
    ev.dispatch_publish_verified.assert_not_called()


@pytest.mark.parametrize("before,after", [
    ("scheduled", "skipped"), ("19:00", "20:00"), ("2026-12-22", "2026-12-23"),
    ("abc", "xyz"), ("Первый", "Другой"), ("video-test", "replacement"),
])
def test_recheck_at_deadline(clock, before, after):
    ev.fetch_file.side_effect = [(APPROVED, "sha"), (APPROVED.replace(before, after), "new")]
    assert ev.main() == 0
    ev.time.sleep.assert_called_once()
    ev.dispatch_publish_verified.assert_not_called()


@pytest.mark.parametrize("day,hour", [(21, 18), (23, 18), (22, 12), (22, 20)])
def test_wrong_day_or_hour(clock, day, hour):
    clock[0] = clock[0].replace(day=day, hour=hour)
    assert ev.main() == 0
    ev.fetch_file.assert_not_called()
    ev.dispatch_publish_verified.assert_not_called()


def test_no_early_dispatch_if_timer_returns_early(clock):
    ev.time.sleep.side_effect = None
    assert ev.main() == 0
    ev.dispatch_publish_verified.assert_not_called()


def test_failed_dispatch_is_visible(clock):
    clock[0] = clock[0].replace(hour=19, minute=0)
    ev.dispatch_publish_verified.return_value = False
    assert ev.main() == 1
    ev.time.sleep.assert_not_called()
