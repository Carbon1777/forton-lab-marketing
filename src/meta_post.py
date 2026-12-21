"""Forton Lab — Meta publisher: Instagram Reels + Facebook Page Reels.

Читает published/<slug>.md, у которых есть ``video:`` и в ``channels:``
явно указан ``ig`` и/или ``fb`` (без ``channels`` Meta НЕ включается — это
не «legacy publish everywhere»). Публикует через Graph API и пишет в
frontmatter ``ig_media_id`` / ``fb_video_id`` / ``meta_posted_at``.

Официальный путь (Graph API, без UI-ботов → нет риска бана за автоматику):

  Instagram Reels (resumable upload, Facebook Login for Business):
    1. POST /{ig-user-id}/media  media_type=REELS upload_type=resumable
    2. POST rupload.facebook.com/ig-api-upload/{ver}/{container-id}  (байты файла)
    3. GET  /{container-id}?fields=status_code  → FINISHED
    4. POST /{ig-user-id}/media_publish  creation_id=...

  Facebook Page Reels:
    1. POST /{page-id}/video_reels  upload_phase=start
    2. POST {upload_url}            (байты файла)
    3. POST /{page-id}/video_reels  upload_phase=finish video_state=PUBLISHED

Переменные окружения (GitHub Secrets):
    META_PAGE_TOKEN     — Page access token (бессрочный, из долгоживущего user-токена)
    META_PAGE_ID        — id страницы Facebook «Forton Lab»
    META_IG_USER_ID     — id Instagram Business аккаунта (forton_lab); необязательно:
                          если не задан, берётся из страницы (instagram_business_account)
    META_GRAPH_VERSION  — необязательно, по умолчанию v25.0

Ограничения Reels через API: MP4/MOV, H.264, до 90 c, вертикаль 9:16.
Инструкция по получению токена — docs/VIDEO_POSTS.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path

import frontmatter
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLISHED_DIR = REPO_ROOT / "published"

GRAPH = "https://graph.facebook.com"
RUPLOAD = "https://rupload.facebook.com"
DEFAULT_VERSION = "v25.0"

IG_CAPTION_LIMIT = 2200
FB_DESCRIPTION_LIMIT = 5000
POLL_INTERVAL_S = 10
POLL_MAX_S = 600
HTTP_TIMEOUT = 120


class MetaAPIError(Exception):
    """Любая ошибка Graph API. Токен в сообщение не попадает."""


class MetaUploadProcessingError(MetaAPIError):
    """Meta отклонила обработку загруженного медиа."""


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if not v:
        raise KeyError(f"environment variable {name} is not set")
    return v


def version() -> str:
    return os.environ.get("META_GRAPH_VERSION") or DEFAULT_VERSION


def strip_html(text: str) -> str:
    """TG-тело содержит <a href>, <b> и т.п.: для Instagram/Facebook — чистый текст."""
    text = re.sub(r"<a\s+[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", r"\2 \1", text, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    return text.replace("&nbsp;", " ").replace("&amp;", "&").strip()


def derive_caption(post: frontmatter.Post, limit: int) -> str:
    explicit = post.metadata.get("meta_caption")
    text = strip_html(str(explicit) if explicit else post.content)
    return text[:limit]


def _check(resp: requests.Response, what: str) -> dict:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or "error" in data:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        debug = data.get("debug_info") if isinstance(data, dict) else None
        error_class = MetaAPIError
        if what == "rupload" and isinstance(debug, dict) and debug.get("type") == "ProcessingFailedError":
            error_class = MetaUploadProcessingError
        raise error_class(
            f"{what}: HTTP {resp.status_code} code={err.get('code')} "
            f"sub={err.get('error_subcode')} msg={err.get('message', resp.text[:200])}"
        )
    return data


def _upload_bytes(url: str, token: str, video_path: Path) -> None:
    size = video_path.stat().st_size
    with video_path.open("rb") as f:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(size),
            },
            data=f,
            timeout=HTTP_TIMEOUT * 5,
        )
    _check(resp, "rupload")


# ---------------------------------------------------------------------------
# Instagram Reels
# ---------------------------------------------------------------------------

def publish_instagram_reel(video_path: Path, caption: str, *, ig_user_id: str,
                           token: str, sleep=time.sleep) -> str:
    ver = version()
    for attempt in range(2):
        r = requests.post(
            f"{GRAPH}/{ver}/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption,
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=HTTP_TIMEOUT,
        )
        container_id = _check(r, "ig create container")["id"]
        try:
            _upload_bytes(f"{RUPLOAD}/ig-api-upload/{ver}/{container_id}", token, video_path)
            break
        except MetaUploadProcessingError:
            if attempt:
                raise
            print("Instagram: upload processing failed; creating a fresh container after 20s.")
            sleep(20)

    waited = 0
    while True:
        s = requests.get(
            f"{GRAPH}/{ver}/{container_id}",
            params={"fields": "status_code", "access_token": token},
            timeout=HTTP_TIMEOUT,
        )
        status = _check(s, "ig container status").get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise MetaAPIError(f"ig container {container_id}: status_code={status}")
        if waited >= POLL_MAX_S:
            raise MetaAPIError(f"ig container {container_id}: timeout, last status={status}")
        sleep(POLL_INTERVAL_S)
        waited += POLL_INTERVAL_S

    p = requests.post(
        f"{GRAPH}/{ver}/{ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": token},
        timeout=HTTP_TIMEOUT,
    )
    return str(_check(p, "ig media_publish")["id"])


# ---------------------------------------------------------------------------
# Facebook Page Reels
# ---------------------------------------------------------------------------

def publish_facebook_reel(video_path: Path, description: str, *, page_id: str,
                          token: str) -> str:
    ver = version()
    s = requests.post(
        f"{GRAPH}/{ver}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": token},
        timeout=HTTP_TIMEOUT,
    )
    start = _check(s, "fb reel start")
    video_id = str(start["video_id"])
    upload_url = start.get("upload_url") or f"{RUPLOAD}/video-upload/{ver}/{video_id}"

    _upload_bytes(upload_url, token, video_path)

    f = requests.post(
        f"{GRAPH}/{ver}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": description,
            "access_token": token,
        },
        timeout=HTTP_TIMEOUT,
    )
    _check(f, "fb reel finish")
    return video_id


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _wants(post: frontmatter.Post, channel: str) -> bool:
    """Meta включается только явным указанием канала в ``channels:``."""
    return channel in (post.metadata.get("channels") or [])


def find_pending_files() -> list[Path]:
    if not PUBLISHED_DIR.exists():
        return []
    pending = []
    for p in sorted(PUBLISHED_DIR.glob("*.md")):
        post = frontmatter.load(p)
        if not post.metadata.get("video"):
            continue
        need_ig = _wants(post, "ig") and not post.metadata.get("ig_media_id")
        need_fb = _wants(post, "fb") and not post.metadata.get("fb_video_id")
        if need_ig or need_fb:
            pending.append(p)
    return pending


def discover_page_assets(page_id: str, token: str) -> tuple[str, str | None]:
    """По id страницы берёт токен страницы и id привязанного Instagram-аккаунта.

    Токен системного пользователя (бессрочный) публикует через токен страницы, а
    ``META_IG_USER_ID`` можно не задавать: он читается из ``instagram_business_account``.
    Любая ошибка → (исходный токен, None): остаётся прежнее поведение.
    """
    try:
        resp = requests.get(
            f"{GRAPH}/{version()}/{page_id}",
            params={"fields": "access_token,instagram_business_account", "access_token": token},
            timeout=HTTP_TIMEOUT,
        )
        data = _check(resp, "page lookup")
    except Exception as exc:
        sys.stderr.write(f"WARN: page lookup failed: {exc}\n")
        return token, None
    ig = (data.get("instagram_business_account") or {}).get("id")
    return data.get("access_token") or token, ig


def publish_one(post_path: Path, *, token: str, page_id: str | None,
                ig_user_id: str | None, instagram_only: bool = False) -> list[str]:
    """Публикует недостающие каналы. Возвращает список ошибок (пусто = всё ок)."""
    post = frontmatter.load(post_path)
    video_path = (REPO_ROOT / post.metadata["video"]).resolve()
    if not video_path.exists():
        raise FileNotFoundError(f"video not found: {video_path}")

    errors: list[str] = []
    changed = False

    if _wants(post, "ig") and not post.metadata.get("ig_media_id"):
        try:
            if not ig_user_id:
                raise KeyError("META_IG_USER_ID is not set")
            mid = publish_instagram_reel(
                video_path, derive_caption(post, IG_CAPTION_LIMIT),
                ig_user_id=ig_user_id, token=token,
            )
            post.metadata["ig_media_id"] = mid
            changed = True
            print(f"✓ {post_path.name} → Instagram Reel {mid}")
        except Exception as exc:  # один канал не должен ронять второй
            errors.append(f"ig: {exc}")

    if not instagram_only and _wants(post, "fb") and not post.metadata.get("fb_video_id"):
        try:
            if not page_id:
                raise KeyError("META_PAGE_ID is not set")
            vid = publish_facebook_reel(
                video_path, derive_caption(post, FB_DESCRIPTION_LIMIT),
                page_id=page_id, token=token,
            )
            post.metadata["fb_video_id"] = vid
            changed = True
            print(f"✓ {post_path.name} → Facebook Reel {vid}")
        except Exception as exc:
            errors.append(f"fb: {exc}")

    if changed:
        post.metadata["meta_posted_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        post_path.write_text(frontmatter.dumps(post), encoding="utf-8")
    return errors


def main(instagram_slug: str | None = None) -> int:
    if instagram_slug is None:
        pending = find_pending_files()
    else:
        matches = [
            path for path in PUBLISHED_DIR.glob("*.md")
            if frontmatter.load(path).metadata.get("slug") == instagram_slug
        ]
        if len(matches) != 1:
            sys.stderr.write("Instagram resend: expected exactly one matching post.\n")
            return 1
        post = frontmatter.load(matches[0])
        if not post.metadata.get("video") or not _wants(post, "ig"):
            sys.stderr.write("Instagram resend: post has no Instagram video.\n")
            return 1
        pending = [] if post.metadata.get("ig_media_id") else matches
    if not pending:
        print("Нет published/*.md с video и каналами ig/fb без id. Nothing to do.")
        return 0

    token = os.environ.get("META_PAGE_TOKEN")
    if not token:
        print("META_PAGE_TOKEN не задан — Meta пропускаем (Instagram/Facebook не настроены).")
        return 1 if instagram_slug is not None else 0
    page_id = os.environ.get("META_PAGE_ID")
    ig_user_id = os.environ.get("META_IG_USER_ID")
    if page_id:
        token, found_ig = discover_page_assets(page_id, token)
        ig_user_id = ig_user_id or found_ig

    failures = 0
    for p in pending:
        try:
            errs = publish_one(p, token=token, page_id=page_id, ig_user_id=ig_user_id,
                               instagram_only=instagram_slug is not None)
        except Exception as exc:
            errs = [str(exc)]
        for e in errs:
            sys.stderr.write(f"FAIL {p.name}: {e}\n")
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--instagram-slug", help="Resend one published post to Instagram only")
    sys.exit(main(instagram_slug=parser.parse_args().instagram_slug))
