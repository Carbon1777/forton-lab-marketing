"""Forton Lab — Telegram publisher.

Reads posts from queue/<slug>.md, publishes them to the Telegram channel,
and moves successfully-published files to published/<YYYY-MM-DD>-<slug>.md.

A queue file is a Markdown document with YAML frontmatter:

    ---
    title: Optional title (used if no body, or as part of caption)
    image: assets/seal.png   # optional, path relative to repo root
    ---

    Post body in plain text or basic HTML.

Environment:
    TG_BOT_TOKEN   — bot token (admin in target channel)
    TG_CHANNEL_ID  — channel username (e.g. @fortonlab) or numeric chat_id

Exit codes:
    0  success (zero or more posts published)
    1  hard error (missing env, TG API failure on a post)
"""

from __future__ import annotations

import datetime as dt
import html as _html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import frontmatter
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
QUEUE_DIR = REPO_ROOT / "queue"
PUBLISHED_DIR = REPO_ROOT / "published"

TG_API_BASE = "https://api.telegram.org"
TG_TEXT_LIMIT = 4096       # sendMessage
TG_CAPTION_LIMIT = 1024    # sendPhoto / sendVideo
TG_VIDEO_SIZE_LIMIT = 50 * 1024 * 1024  # 50 MB via sendVideo on hosted Bot API


def env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        sys.stderr.write(f"ERROR: env {name} is missing\n")
        sys.exit(1)
    return val


def tg_post_text(token: str, chat_id: str, text: str) -> dict:
    url = f"{TG_API_BASE}/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    r = requests.post(url, json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def tg_post_photo(token: str, chat_id: str, photo_path: Path, caption: str) -> dict:
    url = f"{TG_API_BASE}/bot{token}/sendPhoto"
    with photo_path.open("rb") as f:
        files = {"photo": (photo_path.name, f, "image/png")}
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        r = requests.post(url, data=data, files=files, timeout=60)
    r.raise_for_status()
    return r.json()


def _probe_video(video_path: Path) -> dict | None:
    """Return {'width': int, 'height': int, 'duration': int} or None on any error.

    Why this matters: the Telegram Bot API treats `width`, `height`, and
    `duration` in `sendVideo` as optional. When omitted, the server tries to
    extract them from the container, but the result is unreliable on mobile —
    iOS/Android clients fall back to a default aspect (often 3:4 or 4:5) and
    visibly stretch 16:9 videos. Web clients are fine because they render a
    real <video> element and read SAR/DAR straight from the file. Sending the
    fields explicitly fixes the mobile preview.

    Falls back to None (caller skips the fields) if ffprobe is missing or
    anything goes wrong — we never want to break publishing over a probe error.
    """
    if shutil.which("ffprobe") is None:
        sys.stderr.write("WARN: ffprobe not found; sending video without width/height/duration.\n")
        return None
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json",
                str(video_path),
            ],
            capture_output=True, text=True, timeout=20, check=True,
        ).stdout
        data = json.loads(out)
        stream = data["streams"][0]
        width = int(stream["width"])
        height = int(stream["height"])
        # Duration lives on format, not stream (more reliable). Round up to int.
        duration = int(float(data["format"]["duration"]) + 0.5)
        return {"width": width, "height": height, "duration": duration}
    except Exception as e:
        sys.stderr.write(f"WARN: ffprobe failed for {video_path.name}: {e}\n")
        return None


def _make_thumbnail(video_path: Path, dst_jpg: Path) -> Path | None:
    """Grab a frame at 1s as a JPEG thumbnail. Returns dst_jpg or None on error.

    Telegram thumbnail constraints: JPEG, ≤200 KB, ≤320 px on the longer side.
    Falls back to None if ffmpeg is missing or the call fails — Telegram will
    autogenerate a thumb in that case.
    """
    if shutil.which("ffmpeg") is None:
        sys.stderr.write("WARN: ffmpeg not found; skipping custom thumbnail.\n")
        return None
    try:
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-ss", "1",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale='min(320,iw)':-2",
                "-q:v", "5",
                str(dst_jpg),
            ],
            capture_output=True, timeout=20, check=True,
        )
        if dst_jpg.exists() and dst_jpg.stat().st_size > 0:
            return dst_jpg
        return None
    except Exception as e:
        sys.stderr.write(f"WARN: ffmpeg thumbnail failed for {video_path.name}: {e}\n")
        return None


def tg_post_video(token: str, chat_id: str, video_path: Path, caption: str) -> dict:
    """Send a video file as a video message (not a document).

    Hosted Bot API accepts video files up to 50 MB. Above that, the call fails
    with HTTP 413 — switch to a self-hosted bot API server or compress.

    `supports_streaming=True` lets Telegram serve the file as a streamable
    video (preview frame, scrubbing) instead of a generic file attachment.

    `width`, `height`, `duration` are extracted via ffprobe and sent explicitly.
    Without them, mobile clients render the preview at a wrong aspect ratio
    (web clients are fine because they read the file directly). See _probe_video.

    A custom JPEG thumbnail is generated via ffmpeg (frame at 1s, ≤320 px).
    Without it Telegram autogenerates one — usually OK, but our generated thumb
    matches the actual frame more reliably.
    """
    url = f"{TG_API_BASE}/bot{token}/sendVideo"
    size = video_path.stat().st_size
    if size > TG_VIDEO_SIZE_LIMIT:
        raise ValueError(
            f"{video_path.name}: {size} bytes exceeds Telegram hosted Bot API "
            f"50 MB limit for sendVideo. Compress with ffmpeg or split."
        )

    probe = _probe_video(video_path)

    data = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
        "supports_streaming": "true",
    }
    if probe is not None:
        data["width"] = str(probe["width"])
        data["height"] = str(probe["height"])
        data["duration"] = str(probe["duration"])

    with tempfile.TemporaryDirectory() as tmpdir:
        thumb_path = _make_thumbnail(video_path, Path(tmpdir) / "thumb.jpg")
        with video_path.open("rb") as vf:
            files = {"video": (video_path.name, vf, "video/mp4")}
            thumb_fp = None
            try:
                if thumb_path is not None:
                    thumb_fp = thumb_path.open("rb")
                    files["thumbnail"] = (thumb_path.name, thumb_fp, "image/jpeg")
                r = requests.post(url, data=data, files=files, timeout=300)
            finally:
                if thumb_fp is not None:
                    thumb_fp.close()
    r.raise_for_status()
    return r.json()


def _should_publish(post: frontmatter.Post, channel: str) -> bool:
    """Phase 2 channel filter. Backward-compat: если ``channels:`` field
    отсутствует / пустой → publish (legacy queue/* без channels работают).
    Иначе — publish только если ``channel`` в списке.

    Args:
        post: parsed frontmatter.Post (queue/<slug>.md content)
        channel: one of "tg", "vk", "yt", "dzen"

    Returns:
        True if this post should be published to ``channel``.
    """
    channels = post.metadata.get("channels")
    if not channels:
        return True   # legacy без channels → publish (preserves Phase 1 behavior)
    return channel in channels


def _move_to_published(post_path: Path) -> Path:
    """Move queue/<slug>.md → published/<YYYY-MM-DD>-<slug>.md.

    Same naming convention used after a successful TG publish (publish_one).
    Used when channel filter excludes ``tg`` so file still moves to published/
    for VK/YT downstream pickup.
    """
    today = dt.date.today().isoformat()
    new_name = (
        post_path.name if post_path.name.startswith(today)
        else f"{today}-{post_path.stem}.md"
    )
    new_path = PUBLISHED_DIR / new_name
    PUBLISHED_DIR.mkdir(parents=True, exist_ok=True)
    post_path.rename(new_path)
    return new_path


def _is_transient_send_error(exc: BaseException) -> bool:
    """True if a requests error on a TG send is transient/server-side — a case
    where the message was *likely still delivered* (or where it's unsafe to
    assume it wasn't). Telegram's hosted Bot API routinely returns 502/504 (or
    the connection times out) on large ``sendVideo`` uploads *after* the file
    has already been accepted and posted to the channel; blindly retrying would
    duplicate the post.

    Transient (return True): read/connect timeout, connection error,
    chunked-encoding abort, or any HTTP 5xx.
    Hard (return False): HTTP 4xx — 400 bad request, 413 too large, 429
    rate-limit — these mean the message genuinely did NOT post.
    """
    if isinstance(exc, (
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
    )):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        return isinstance(code, int) and code >= 500
    return False


_TOKEN_IN_URL = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def _scrub(text: str) -> str:
    """Прячет токен бота из текста ошибки (requests вставляет URL с токеном).
    Репозиторий публичный: токен в published/*.md = утечка (инцидент 2026-11-13)."""
    return _TOKEN_IN_URL.sub("bot***", text or "")


def _move_uncertain_to_published(
    post: frontmatter.Post, post_path: Path, kind: str, exc: BaseException,
    verified: bool = False,
) -> Path:
    """Handle an unconfirmed send: move the queue file to published/ (so
    VK/YouTube/commit/report downstream still run), tag the frontmatter with
    ``tg_delivery: uncertain`` + a short reason, and warn loudly so the channel
    is verified by hand. Does NOT raise — this post is not counted as a failure.

    Incident 2026-06-16: a 504 on sendVideo (the video had actually delivered)
    used to raise → main() returned 1 → GH Actions skipped VK/YouTube/commit/
    report. This path keeps the pipeline alive on transient TG hiccups.
    """
    new_path = _move_to_published(post_path)
    delivery = "delivered_late" if verified else "uncertain"
    post.metadata["tg_delivery"] = delivery
    post.metadata["tg_uncertain_reason"] = _scrub(f"{type(exc).__name__}: {str(exc)[:180]}")
    with new_path.open("w", encoding="utf-8") as f:
        f.write(frontmatter.dumps(post))
    sys.stderr.write(
        f"INFO: {post_path.name} → published/{new_path.name} "
        f"(tg_delivery={delivery}, kind={kind}, error={type(exc).__name__})\n"
    )
    return new_path


def _norm(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", _html.unescape(text)).strip().lower()


def _verify_after_transient(body: str, window_s: float | None = None,
                            interval_s: float | None = None) -> bool | None:
    """После временной ошибки отправки ждёт и смотрит ПУБЛИЧНУЮ страницу канала
    (t.me/s/<канал>, без токенов): True — пост появился, False — не появился за
    окно, None — проверить не удалось.

    Telegram иногда отвечает 504, а видео доставляет позже. Отсутствие
    подтверждается только доступной лентой канала к концу окна проверки.
    """
    snippet = _norm(body)[:45]
    if not snippet:
        return None
    window_s = float(os.environ.get("TG_VERIFY_WINDOW_S", "360")) if window_s is None else window_s
    interval_s = float(os.environ.get("TG_VERIFY_INTERVAL_S", "45")) if interval_s is None else interval_s
    channel = os.environ.get("TG_PUBLIC_CHANNEL", "fortonlab")
    deadline = time.monotonic() + window_s
    message_marker = re.compile(rf'data-post=["\']{re.escape(channel)}/\d+["\']', re.I)
    while True:
        time.sleep(min(interval_s, max(0.0, deadline - time.monotonic())) if window_s else 0)
        feed_readable = False
        try:
            r = requests.get(f"https://t.me/s/{channel}", headers={"Cache-Control": "no-cache"}, timeout=20)
            if r.status_code == 200 and message_marker.search(r.text):
                feed_readable = True
                if snippet in _norm(r.text):
                    return True
        except requests.exceptions.RequestException:
            pass
        if time.monotonic() >= deadline:
            return False if feed_readable else None


def _notify_owner(text: str) -> None:
    """Личное сообщение владельцу (бот-планировщик), если доступны секреты."""
    token = os.environ.get("TG_PLANNER_BOT_TOKEN")
    chat = os.environ.get("TG_OWNER_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(f"{TG_API_BASE}/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=20)
    except requests.exceptions.RequestException:
        pass


def publish_one(post_path: Path, token: str, chat_id: str) -> Path:
    """Publish a single queue file. Returns its new path under published/.

    Frontmatter fields:
      image: <path>   — send as photo with caption.
      video: <path>   — send as video with caption (mutually exclusive with image).
      (none)          — send body as plain text message.
      channels: [tg, vk, yt]   — Phase 2 channel filter; if 'tg' not in list,
                                  skip TG post but still move file to published/
                                  for VK/YT downstream.

    If both `image` and `video` are present, `video` wins (with a warning).
    """
    post = frontmatter.load(post_path)

    # Phase 2 channel filter — skip TG but move file so VK/YT can process it
    if not _should_publish(post, "tg"):
        new_path = _move_to_published(post_path)
        print(
            f"  ↳ skip {post_path.name}: channels="
            f"{post.metadata.get('channels')!r} excludes 'tg'; "
            f"moved to published/{new_path.name} for VK/YT"
        )
        return new_path

    body = post.content.strip()
    image_rel = post.metadata.get("image")
    video_rel = post.metadata.get("video")

    if not body and not image_rel and not video_rel:
        raise ValueError(f"{post_path.name}: empty body, no image, no video — nothing to post")

    if video_rel and image_rel:
        sys.stderr.write(
            f"WARN: {post_path.name}: both `video` and `image` set in frontmatter; "
            "using video, ignoring image.\n"
        )

    kind = "video" if video_rel else ("photo" if image_rel else "text")

    # Telegram rejects any sendPhoto/sendVideo caption > 1024 chars with HTTP
    # 400. preview_bot.py already splits such posts into a media message + a
    # separate text message; production must do the same or preview and prod
    # diverge (incident 2026-08-04, run 30894608324: caption 1044 > 1024 →
    # 400 → whole publish failed). When the body is too long for a caption, we
    # send the media with an EMPTY caption and the full body as a follow-up
    # sendMessage — visually identical to a normal captioned post (image on
    # top, text below), just delivered as two API calls.
    split_caption = kind != "text" and len(body) > TG_CAPTION_LIMIT
    caption = "" if split_caption else body

    def _send() -> dict:
        if video_rel:
            video_path = (REPO_ROOT / video_rel).resolve()
            if not video_path.exists():
                raise FileNotFoundError(f"video not found: {video_path}")
            res = tg_post_video(token, chat_id, video_path, caption)
            if split_caption:
                tg_post_text(token, chat_id, body)
            return res
        if image_rel:
            image_path = (REPO_ROOT / image_rel).resolve()
            if not image_path.exists():
                raise FileNotFoundError(f"image not found: {image_path}")
            res = tg_post_photo(token, chat_id, image_path, caption)
            if split_caption:
                tg_post_text(token, chat_id, body)
            return res
        if len(body) > TG_TEXT_LIMIT:
            raise ValueError(
                f"{post_path.name}: body {len(body)} > {TG_TEXT_LIMIT}; split into multiple posts"
            )
        return tg_post_text(token, chat_id, body)

    retried = False
    try:
        result = _send()
    except requests.exceptions.RequestException as exc:
        # Временный сбой TG (5xx / таймаут / обрыв). Бывает, что сообщение всё же
        # дошло (инцидент 2026-06-16) — и бывает, что нет (инцидент 2026-11-13).
        # Не падаем (иначе пропадут VK/YouTube/коммит), но и не «предполагаем»:
        # смотрим в публичный канал; если поста нет — один повтор; если проверить
        # нельзя или повтор тоже упал — помечаем uncertain и пишем владельцу.
        if not _is_transient_send_error(exc):
            raise   # genuine 4xx (bad request / 413 too large / 429) → hard fail
        verdict = _verify_after_transient(body)
        if verdict is True:
            return _move_uncertain_to_published(post, post_path, kind, exc, verified=True)
        result = None
        # У раздельной отправки фото/видео могло выйти без подписи. Проверка
        # текста в таком случае не даёт оснований повторять загрузку медиа.
        if verdict is False and not split_caption:
            print(f"INFO: {post_path.name}: post absent from Telegram feed; retrying once")
            try:
                result = _send()
                retried = result.get("ok", False)
            except requests.exceptions.RequestException as retry_exc:
                exc = retry_exc
                if _is_transient_send_error(retry_exc):
                    verdict = _verify_after_transient(body, window_s=120)
                    if verdict is True:
                        return _move_uncertain_to_published(post, post_path, kind, exc, verified=True)
        if not retried:
            _notify_owner(
                f"⚠️ Telegram: не подтверждена доставка {post_path.name}. "
                "Остальные каналы обрабатываются отдельно. Проверь Telegram перед досылкой."
            )
            return _move_uncertain_to_published(post, post_path, kind, exc)

    if not result.get("ok"):
        raise RuntimeError(f"Telegram API returned not-ok: {result}")

    today = dt.date.today().isoformat()
    new_name = f"{today}-{post_path.stem}.md"
    new_path = PUBLISHED_DIR / new_name
    PUBLISHED_DIR.mkdir(parents=True, exist_ok=True)
    post_path.rename(new_path)
    msg_id = result["result"]["message_id"]
    if retried:
        post.metadata.update(tg_delivery="retried", tg_message_id=msg_id)
        new_path.write_text(frontmatter.dumps(post), encoding="utf-8")
    print(f"✓ {post_path.name} → published/{new_name} (msg_id={msg_id}, kind={kind})")
    return new_path


def main() -> int:
    token = env("TG_BOT_TOKEN")
    chat_id = env("TG_CHANNEL_ID")

    if not QUEUE_DIR.exists():
        print("queue/ does not exist — nothing to publish.")
        return 0

    posts = sorted(
        p for p in QUEUE_DIR.glob("*.md")
        if not p.name.startswith("_")
    )

    if not posts:
        print("queue/ is empty — nothing to publish.")
        return 0

    print(f"Found {len(posts)} queued post(s):")
    for p in posts:
        print(f"  - {p.name}")

    failures = 0
    for p in posts:
        try:
            publish_one(p, token, chat_id)
        except Exception as e:
            sys.stderr.write(f"FAIL {p.name}: {e}\n")
            failures += 1

    if failures:
        sys.stderr.write(f"\n{failures} post(s) failed.\n")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
