#!/usr/bin/env python3
"""
Storvia 定时采集脚本（配合 GitHub Actions 使用，免费 24 小时运行）
规则：
- 优先从公开热门列表 get-prompts/hot 读取（不增加浏览量）
- 若作品不在热门列表中：
  1) 每天新加坡时间 00:00–00:30（零点窗口）强制采集 1 次（每天零点最多 1 次）
  2) 平时距离上次详情采集 >= 55 分钟时采集 1 次（约每小时 1 次）
- 结果追加保存至 data/history.json
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

# 新加坡时间 (UTC+8)
SG_TZ = timezone(timedelta(hours=8))

# 需要 24 小时自动监测的作品 ID 列表（共 8 部）
WORKS = [
    "6ab9ce78291a06bb1abf82de",  # 《火影忍者模拟器》高自由同人
    "6aa0bc44ac6708845d747d6d",  # 《现代人生模拟器》高自由全局美化/abo/星际/现代
    "6aa823c60fc7d7d2f283014c",  # 《古代人生模拟器》高自由全局美化
    "6aa8ad872afb816ab2595baf",  # Faker·李相赫｜反差萌·天才·电竞选手
    "6a94fb9dc0de903729e58e81",  # 《萌学园模拟器》(高自由魔法同人学园)
    "6b09c43ca10e1f40a43b1312",  # 笼中雀【年上/珐琅/特会玩/门禁/斯文败类】
    "6b1dfb8ae5a8d394fa6d82f5",  # Ying Chongjing / 应崇景【冷脸萌，闷骚】
    "6a78fd956bb4ff9ddd5dbce8",  # 新增作品
]

HOT_URL = "https://api.storvia.ai/functions/v1/get-prompts/hot"
DETAIL_URL = "https://api.storvia.ai/functions/v1/get-prompt-detail/v4?hash_id="
DATA_PATH = os.path.join("data", "history.json")
MAX_SAMPLES_PER_WORK = 20_000
HOURLY_MIN_SECONDS = 55 * 60  # 55 分钟（避免 cron 抖动错过整点）

FIELD_MAP = {
    "viewCount": "view_count",
    "interactionCount": "interaction_count",
    "likesCount": "likes_count",
    "bookmarksCount": "bookmarks_count",
    "commentsCount": "comments_count",
    "shareCount": "share_count",
    "hotScore": "hot_score",
}


def fetch_json(url: str, timeout: int = 20) -> dict | list:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Storvia-Pulse-Actions/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_hot_map(payload: object) -> dict[str, dict]:
    result: dict[str, dict] = {}
    candidates = [payload]
    if isinstance(payload, dict):
        for k in ("data", "items", "prompts", "results", "list"):
            if k in payload:
                candidates.append(payload[k])
    for arr in candidates:
        if not isinstance(arr, list):
            continue
        for item in arr:
            if not isinstance(item, dict):
                continue
            wid = str(item.get("hash_id") or item.get("work") or item.get("id") or "").lower()
            if wid:
                result[wid] = item
    return result


def to_sample(data: dict, ts_ms: int, source: str) -> dict:
    sample: dict = {"timestamp": ts_ms, "source": source}
    for out_key, in_key in FIELD_MAP.items():
        val = data.get(in_key)
        if val is None:
            val = data.get(out_key)
        if isinstance(val, (int, float)) and val >= 0:
            sample[out_key] = val
    return sample


def load_history() -> dict:
    if not os.path.exists(DATA_PATH):
        return {"version": 1, "works": {}}
    try:
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("works"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "works": {}}


def save_history(history: dict) -> None:
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def main() -> int:
    now_dt = datetime.now(SG_TZ)
    today_key = now_dt.strftime("%Y-%m-%d")
    now_ms = int(time.time() * 1000)
    is_midnight_window = now_dt.hour == 0 and now_dt.minute < 30

    history = load_history()
    works_store = history.setdefault("works", {})

    # 1. 先拉一次公开热门列表（不涨浏览量）
    hot_map: dict[str, dict] = {}
    try:
        hot_payload = fetch_json(HOT_URL)
        hot_map = extract_hot_map(hot_payload)
        print(f"[hot] fetched {len(hot_map)} items")
    except Exception as exc:
        print(f"[hot] failed: {exc}", file=sys.stderr)

    updated = 0
    for raw_id in WORKS:
        wid = raw_id.strip().lower()
        if not wid:
            continue
        entry = works_store.setdefault(
            wid,
            {
                "hashId": wid,
                "title": "",
                "lastDetailAt": 0,
                "lastMidnightDate": "",
                "samples": [],
            },
        )
        samples: list[dict] = entry.setdefault("samples", [])

        # A. 热门榜内：直接走安全列表数据（不涨浏览量）
        if wid in hot_map:
            item = hot_map[wid]
            if item.get("title"):
                entry["title"] = item["title"]
            sample = to_sample(item, now_ms, "safe-list")
            if "interactionCount" in sample:
                samples.append(sample)
                entry["samples"] = samples[-MAX_SAMPLES_PER_WORK:]
                updated += 1
                print(f"[safe-list] {wid} ok interaction={sample['interactionCount']}")
            continue

        # B. 不在热门榜内：零点窗口每天强制 1 次，其余时间约每小时 1 次
        last_detail_ms = int(entry.get("lastDetailAt") or 0)
        elapsed_sec = (now_ms - last_detail_ms) / 1000
        need_midnight = is_midnight_window and entry.get("lastMidnightDate") != today_key
        if not need_midnight and elapsed_sec < HOURLY_MIN_SECONDS:
            remain_min = max(1, int((HOURLY_MIN_SECONDS - elapsed_sec) // 60))
            print(f"[skip] {wid} unlisted, next detail in ~{remain_min} min")
            continue

        try:
            detail_payload = fetch_json(DETAIL_URL + urllib.parse.quote(wid))
            if (
                isinstance(detail_payload, dict)
                and detail_payload.get("success")
                and isinstance(detail_payload.get("data"), dict)
            ):
                data = detail_payload["data"]
                if data.get("title"):
                    entry["title"] = data["title"]
                src = "detail-midnight" if need_midnight else "detail-hourly"
                sample = to_sample(data, now_ms, src)
                if "interactionCount" in sample:
                    samples.append(sample)
                    entry["samples"] = samples[-MAX_SAMPLES_PER_WORK:]
                    entry["lastDetailAt"] = now_ms
                    if need_midnight:
                        entry["lastMidnightDate"] = today_key
                    updated += 1
                    print(f"[{src}] {wid} ok interaction={sample['interactionCount']}")
            else:
                print(f"[detail] {wid} invalid payload", file=sys.stderr)
        except urllib.error.HTTPError as exc:
            print(f"[detail] {wid} HTTP {exc.code}", file=sys.stderr)
        except Exception as exc:
            print(f"[detail] {wid} failed: {exc}", file=sys.stderr)

    history["updatedAt"] = now_dt.isoformat()
    save_history(history)
    print(f"Done. updated={updated}, time={now_dt.isoformat()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
