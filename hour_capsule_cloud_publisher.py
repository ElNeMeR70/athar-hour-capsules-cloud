#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Athar «كبسولة الساعة» — 100% Cloud (Zero-PC) Daily YouTube-to-M4A-to-Cloudflare-R2 + Telegram Publisher
- Runs on GitHub Actions (daily cron, max 1 audiobook >= 60 minutes per day, or on-demand via @athar_nemer_bot).
- Ultra-compressed voice M4A (AAC 20kbps mono 22050Hz +faststart => ~9 MB per 60 minutes!).
- Uploads to Cloudflare R2 (books/hr_XXXX/audio_long.m4a + cover.jpg + hour_capsules_catalog.json).
- Sends playable M4A audio directly to @athar_nemer_bot on Telegram so it can be listened to inside Telegram too!
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import boto3
import requests
from botocore.config import Config as BotoConfig

R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "260084535a158c3657d034902ec411f6")
R2_BUCKET = os.environ.get("R2_BUCKET", "digital-solutions-media")
R2_ACCESS_KEY = os.environ.get("R2_ACCESS_KEY", "431610b27c14aaea6d3ae433eb9fcad8")
R2_SECRET_KEY = os.environ.get("R2_SECRET_KEY", "a6cfa0a715af6e5462f15300aca56386932cbf8487898117c843a8eb5d2a9af0")
R2_PUBLIC_BASE = f"https://pub-{R2_ACCOUNT_ID}.r2.dev"

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "8851431044:AAES6YGt_cow6tRR8jF92AOL5AU9uzp6PBw")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

YOUTUBE_URL = os.environ.get("YOUTUBE_URL", "").strip()
YT_COOKIES = os.environ.get("YT_COOKIES", "").strip()
FORCE_RUN = os.environ.get("FORCE_RUN", "false").lower() == "true"
MAX_BOOKS = max(1, int(os.environ.get("MAX_BOOKS", "1") or "1"))
MIN_DURATION_SEC = 3600  # >= 60 minutes
MAX_DURATION_SEC = 21600  # <= 6 hours
CATALOG_KEY = "hour_capsules_catalog.json"

ARCHIVE_QUERIES = [
    '"كتاب صوتي"',
    '"رواية صوتية"',
    '"كتاب مسموع"',
    '"رواية مسموعة"',
    '"كتب صوتية"',
    '"روايات مسموعة"',
]

BLOCKED_KEYWORDS = (
    "مصحف", "تراويح", "قرآن", "القرآن", "قران", "سورة", "تلاوة", "تلاوه",
    "أذان", "اذان", "رقية", "رقيه", "أنشودة", "انشودة", "أناشيد", "اناشيد",
    "دعاء", "أذكار", "اذكار", "خطبة", "خطبه", "رمضان", "الحرم", "الشيخ",
    "القارئ", "قراءة", "تجويد", "حزب", "جزء عم", "صحيح البخاري", "صحيح مسلم",
)


def is_valid_arabic_audiobook(title: str) -> bool:
    if not title or not re.search(r"[\u0600-\u06FF]", title):
        return False
    low = title.lower()
    if any(bk in low for bk in BLOCKED_KEYWORDS):
        return False
    return True

SEARCH_QUERIES = [
    "كتاب صوتي كامل مسموع تطوير الذات",
    "كتاب صوتي كامل علم النفس مسموع",
    "كتاب صوتي كامل رواية عربية مسموعة",
    "كتاب صوتي كامل التاريخ الإسلامي مسموع",
    "كتاب صوتي كامل الفلسفة والمال مسموع",
    "كتاب صوتي كامل السيرة النبوية مسموع",
]


def get_s3():
    return boto3.client(
        "s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
        config=BotoConfig(signature_version="s3v4", connect_timeout=20, read_timeout=300),
    )


def load_catalog(s3) -> dict:
    try:
        obj = s3.get_object(Bucket=R2_BUCKET, Key=CATALOG_KEY)
        return json.loads(obj["Body"].read().decode("utf-8"))
    except Exception:
        return {"version": "1.0.0-hour-capsules", "updatedAt": "", "total": 0, "books": []}


def save_catalog(s3, cat: dict):
    cat["updatedAt"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cat["total"] = len(cat["books"])
    raw = json.dumps(cat, ensure_ascii=False).encode("utf-8")
    s3.put_object(Bucket=R2_BUCKET, Key=CATALOG_KEY, Body=raw, ContentType="application/json")


def resolve_telegram_chat_id() -> str:
    if TG_CHAT_ID:
        return TG_CHAT_ID
    try:
        r = requests.get("https://athar.elnemer-ai.com/api/app_config.php", timeout=10)
        if r.status_code == 200:
            cid = str(r.json().get("telegram_admin_chat_id", "")).strip()
            if cid:
                return cid
    except Exception:
        pass
    return ""


YT_CLIENT_ARGS = ["--extractor-args", "youtube:player_client=android_vr,tv_embedded,web"]


def _yt_base_cmd(cookies_path: Path | None) -> list[str]:
    cmd = ["yt-dlp", *YT_CLIENT_ARGS]
    if cookies_path and cookies_path.exists():
        cmd.extend(["--cookies", str(cookies_path)])
    return cmd


def _parse_ia_length(val) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if ":" in s:
        parts = [p for p in s.split(":") if p.isdigit()]
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
    try:
        return int(float(s))
    except Exception:
        return 0


def find_archive_audiobook(existing_ids: set[str]) -> dict | None:
    day_idx = datetime.datetime.now(datetime.timezone.utc).timetuple().tm_yday
    ordered = ARCHIVE_QUERIES[day_idx % len(ARCHIVE_QUERIES):] + ARCHIVE_QUERIES[:day_idx % len(ARCHIVE_QUERIES)]
    for q in ordered:
        try:
            r = requests.get(
                "https://archive.org/advancedsearch.php",
                params={
                    "q": f'({q}) AND mediatype:(audio)',
                    "fl[]": ["identifier", "title", "creator"],
                    "rows": 25,
                    "page": 1,
                    "output": "json",
                },
                timeout=25,
            )
            docs = r.json().get("response", {}).get("docs", [])
        except Exception as e:
            print(f"[ARCHIVE WARN] Search '{q}' failed: {e}", flush=True)
            continue

        for doc in docs:
            ia_id = str(doc.get("identifier") or "").strip()
            if not ia_id or f"ia:{ia_id}" in existing_ids:
                continue
            raw_t = doc.get("title") or ia_id
            if isinstance(raw_t, list):
                raw_t = raw_t[0]
            if not is_valid_arabic_audiobook(str(raw_t)):
                continue
            try:
                meta = requests.get(f"https://archive.org/metadata/{ia_id}", timeout=25).json()
            except Exception:
                continue
            files = meta.get("files") or []
            best_file = None
            best_dur = 0
            for f in files:
                name = str(f.get("name") or "")
                low = name.lower()
                if not (low.endswith(".mp3") or low.endswith(".m4a") or low.endswith(".ogg")):
                    continue
                dur = _parse_ia_length(f.get("length"))
                if MIN_DURATION_SEC <= dur <= MAX_DURATION_SEC and dur > best_dur:
                    best_file = name
                    best_dur = dur
            if best_file:
                title = doc.get("title") or ia_id
                if isinstance(title, list):
                    title = title[0]
                creator = doc.get("creator") or "مكتبة أثر الصوتية"
                if isinstance(creator, list):
                    creator = creator[0]
                from urllib.parse import quote
                return {
                    "source": "archive",
                    "id": f"ia:{ia_id}",
                    "title": str(title),
                    "uploader": str(creator),
                    "duration": best_dur,
                    "direct_audio_url": f"https://archive.org/download/{ia_id}/{quote(best_file)}",
                    "thumbnail": f"https://archive.org/services/img/{ia_id}",
                }
    return None


def find_candidate_video(existing_yt_ids: set[str], cookies_path: Path | None) -> dict | None:
    if YOUTUBE_URL:
        cmd = [*_yt_base_cmd(cookies_path), "--dump-single-json", "--no-playlist", "--no-warnings", YOUTUBE_URL]
        out = subprocess.check_output(cmd, text=True, timeout=90)
        info = json.loads(out)
        info["source"] = "youtube"
        dur = int(info.get("duration") or 0)
        if dur < MIN_DURATION_SEC and not FORCE_RUN:
            raise RuntimeError(f"Video duration is {dur//60}m (< 60 minutes).")
        return info

    if cookies_path and cookies_path.exists():
        day_idx = datetime.datetime.now(datetime.timezone.utc).timetuple().tm_yday
        ordered_queries = SEARCH_QUERIES[day_idx % len(SEARCH_QUERIES):] + SEARCH_QUERIES[:day_idx % len(SEARCH_QUERIES)]
        for q in ordered_queries:
            cmd = [
                *_yt_base_cmd(cookies_path),
                "--flat-playlist",
                "--dump-json",
                "--no-warnings",
                f"ytsearch15:{q}",
            ]
            try:
                out = subprocess.check_output(cmd, text=True, timeout=90)
            except Exception:
                continue
            for line in out.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                vid = str(item.get("id") or "")
                dur = int(item.get("duration") or 0)
                if not vid or vid in existing_yt_ids:
                    continue
                if MIN_DURATION_SEC <= dur <= MAX_DURATION_SEC:
                    url = item.get("url") or f"https://www.youtube.com/watch?v={vid}"
                    if not url.startswith("http"):
                        url = f"https://www.youtube.com/watch?v={vid}"
                    try:
                        full_out = subprocess.check_output(
                            [*_yt_base_cmd(cookies_path), "--dump-single-json", "--no-playlist", "--no-warnings", url],
                            text=True,
                            timeout=90,
                        )
                        info = json.loads(full_out)
                        info["source"] = "youtube"
                        return info
                    except Exception as e:
                        print(f"[SKIP] Candidate {vid} failed metadata check: {e}", flush=True)
                        continue
    else:
        print("[INFO] YT_COOKIES not set — using Archive.org open Arabic audiobooks (+60 min) directly.", flush=True)

    return find_archive_audiobook(existing_yt_ids)


def clean_title(raw_title: str) -> str:
    t = re.sub(r"\[[^\]]*\]|\([^\)]*كامل[^\)]*\)", "", raw_title)
    t = re.sub(r"\s*[|•—-]\s*(كتاب صوتي|مسموع|كامل|HD|MP3).*$", "", t, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip() or raw_title.strip()


def publish_one(s3, cat: dict, today: str, existing_yt_ids: set[str]) -> bool:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        cookies_path = None
        if YT_COOKIES:
            cookies_path = tmp / "cookies.txt"
            cookies_path.write_text(YT_COOKIES, encoding="utf-8")

        info = find_candidate_video(existing_yt_ids, cookies_path)
        if not info:
            print("[INFO] No new >=60 min audiobook found in this run.")
            return False

        vid = str(info["id"])
        existing_yt_ids.add(vid)
        raw_title = str(info.get("title") or "كتاب صوتي كامل")
        title = clean_title(raw_title)
        author = str(info.get("uploader") or info.get("channel") or "مكتبة أثر الصوتية")
        dur_sec = int(info.get("duration") or 3600)
        dur_min = max(60, round(dur_sec / 60))
        safe_suffix = re.sub(r"[^a-zA-Z0-9]", "", vid)[-6:] or "book"
        book_id = f"hr_{len(cat['books']) + 1:04d}_{safe_suffix}"

        raw_audio = tmp / "raw_audio"
        m4a_path = tmp / "audio_long.m4a"
        cover_path = tmp / "cover.jpg"

        if info.get("source") == "archive" and info.get("direct_audio_url"):
            dl_url = info["direct_audio_url"]
            print(f"[1/4] Downloading audio from Archive.org: {title} ({dur_min} min)...", flush=True)
            downloaded = tmp / "raw_audio.mp3"
            with requests.get(dl_url, stream=True, timeout=300) as resp:
                resp.raise_for_status()
                with open(downloaded, "wb") as out_f:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if chunk:
                            out_f.write(chunk)
        else:
            yt_url = f"https://www.youtube.com/watch?v={vid}"
            print(f"[1/4] Downloading audio from YouTube: {title} ({dur_min} min)...", flush=True)
            subprocess.check_call(
                [
                    *_yt_base_cmd(cookies_path),
                    "-f", "bestaudio[ext=m4a]/bestaudio",
                    "--no-playlist",
                    "-o", str(raw_audio) + ".%(ext)s",
                    yt_url,
                ],
                timeout=900,
            )
            downloaded = next(tmp.glob("raw_audio.*"))

        print("[2/4] Ultra-heavy compression to M4A (AAC 12k mono 16000Hz +faststart)...", flush=True)
        subprocess.check_call(
            [
                "ffmpeg",
                "-y",
                "-loglevel", "error",
                "-i", str(downloaded),
                "-vn",
                "-c:a", "aac",
                "-b:a", "12k",
                "-ac", "1",
                "-ar", "16000",
                "-movflags", "+faststart",
                str(m4a_path),
            ],
            timeout=900,
        )
        size_mb = m4a_path.stat().st_size / (1024 * 1024)
        print(f"      Compressed M4A size: {size_mb:.2f} MB for {dur_min} minutes!", flush=True)

        # Download cover thumbnail
        thumb_url = str(info.get("thumbnail") or "")
        if thumb_url:
            try:
                tr = requests.get(thumb_url, timeout=20)
                if tr.status_code == 200 and len(tr.content) > 2000:
                    cover_path.write_bytes(tr.content)
            except Exception:
                pass

        print("[3/4] Uploading M4A + Cover + Catalog to Cloudflare R2...", flush=True)
        audio_key = f"books/{book_id}/audio_long.m4a"
        cover_key = f"books/{book_id}/cover.jpg"
        s3.upload_file(
            str(m4a_path),
            R2_BUCKET,
            audio_key,
            ExtraArgs={"ContentType": "audio/mp4", "CacheControl": "public, max-age=31536000"},
        )
        if cover_path.exists():
            s3.upload_file(
                str(cover_path),
                R2_BUCKET,
                cover_key,
                ExtraArgs={"ContentType": "image/jpeg", "CacheControl": "public, max-age=31536000"},
            )

        entry = {
            "id": book_id,
            "youtubeId": vid,
            "publishedDate": today,
            "title": title,
            "author": author,
            "category": "كبسولة الساعة (+60 دقيقة)",
            "durationMinutes": dur_min,
            "totalDurationSeconds": dur_sec,
            "rating": 4.9,
            "dialect": "egyptian",
            "coverUrl": f"{R2_PUBLIC_BASE}/{cover_key}" if cover_path.exists() else "",
            "audioUrl": f"{R2_PUBLIC_BASE}/{audio_key}",
            "hookSentence": f"حلقة كتاب صوتي كاملة من «كبسولة الساعة» بعنوان {title} بمدة {dur_min} دقيقة.",
            "shortSummary": f"استمع للنسخة الصوتية الكاملة والمضغوطة لكتاب «{title}» ضمن سلسلة كبسولة الساعة في تطبيق أَثَــر ({dur_min} دقيقة).",
            "audioReady": True,
            "isExtendedShakir": False,
            "isHourCapsule": True,
        }
        cat["books"].insert(0, entry)
        save_catalog(s3, cat)

        # [4/4] Send playable M4A directly to @athar_nemer_bot on Telegram!
        chat_id = resolve_telegram_chat_id()
        if TG_BOT_TOKEN and chat_id:
            print(f"[4/4] Sending playable M4A to Telegram chat {chat_id}...", flush=True)
            caption = (
                f"⏳ <b>كبسولة الساعة الجديدة — تطبيق أَثَــر</b>\n\n"
                f"📖 <b>{title}</b>\n"
                f"✍️ {author}\n"
                f"⏱️ المدة: <b>{dur_min} دقيقة</b> | 📦 الحجم المضغوط: <b>{size_mb:.1f} MB</b>\n"
                f"☁️ تم النشر تلقائياً على Cloudflare R2 وداخل التطبيق!"
            )
            if size_mb <= 49.0:
                with open(m4a_path, "rb") as af:
                    requests.post(
                        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendAudio",
                        data={
                            "chat_id": chat_id,
                            "title": title,
                            "performer": author,
                            "duration": dur_sec,
                            "caption": caption,
                            "parse_mode": "HTML",
                        },
                        files={"audio": (f"{book_id}.m4a", af, "audio/mp4")},
                        timeout=180,
                    )
            else:
                requests.post(
                    f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
                    json={"chat_id": chat_id, "text": caption, "parse_mode": "HTML"},
                    timeout=20,
                )
        print(f"=== [DONE] Published {book_id}: {title} ({dur_min}m, {size_mb:.2f} MB) ===", flush=True)
        return True


def main():
    s3 = get_s3()
    cat = load_catalog(s3)
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    if not YOUTUBE_URL and not FORCE_RUN:
        today_count = sum(1 for b in cat["books"] if b.get("publishedDate") == today)
        if today_count >= 1:
            print(f"[SKIP] Already published {today_count} Hour Capsule today ({today}). Max 1/day enforced.")
            return

    existing_yt_ids = {str(b.get("youtubeId") or "") for b in cat["books"]}
    target = 1 if YOUTUBE_URL else MAX_BOOKS
    published = 0
    for idx in range(target):
        print(f"\n=== [BATCH {idx + 1}/{target}] ===", flush=True)
        try:
            ok = publish_one(s3, cat, today, existing_yt_ids)
            if not ok:
                break
            published += 1
        except Exception as e:
            print(f"[WARN] Batch item {idx + 1} failed: {e}", flush=True)
            continue
    print(f"BATCH_FINISHED: published={published}/{target}", flush=True)


if __name__ == "__main__":
    main()
