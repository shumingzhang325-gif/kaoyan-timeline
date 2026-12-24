#!/usr/bin/env python3
"""Fetch recent Chinese current-affairs headlines and merge exam-worthy items into shizheng.json.

Python 3 standard library only. Typical usage:

  python3 scripts/update_shizheng.py --self-test
  python3 scripts/update_shizheng.py --fetch-only
  python3 scripts/update_shizheng.py --dry-run
  DEEPSEEK_API_KEY=... python3 scripts/update_shizheng.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "shizheng.json"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-chat"
SHANGHAI = timezone(timedelta(hours=8))
USER_AGENT = (
    "Mozilla/5.0 (compatible; KaoyanTimelineBot/1.0; "
    "+https://github.com/shumingzhang325-gif/kaoyan-timeline)"
)
ALLOWED_CATS = {"talk", "meet", "tech", "intl"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATE_LABEL_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}(?:[—\-]\d{2})?$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,40}$")
LOOKBACK_DAYS = 14
MAX_CANDIDATES = 45
FETCH_TIMEOUT = 18

# Official / wire feeds verified to return current Chinese headlines.
# Each group is tried in order; later groups are fallbacks if earlier ones fail.
FEED_GROUPS = [
    [
        {"name": "中国政府网政策", "url": "https://www.gov.cn/pushinfo/v150203/pushinfo.json", "kind": "govjson"},
        {"name": "中新网时政", "url": "https://www.chinanews.com.cn/rss/china.xml", "kind": "rss"},
        {"name": "中新网要闻", "url": "https://www.chinanews.com.cn/rss/importnews.xml", "kind": "rss"},
        {"name": "中新网国际", "url": "https://www.chinanews.com.cn/rss/world.xml", "kind": "rss"},
        {"name": "中新网财经", "url": "https://www.chinanews.com.cn/rss/finance.xml", "kind": "rss"},
    ],
    [
        {"name": "Google新闻·习近平", "url": "https://news.google.com/rss/search?q=%E4%B9%A0%E8%BF%91%E5%B9%B3&hl=zh-CN&gl=CN&ceid=CN:zh-Hans", "kind": "rss"},
        {"name": "Google新闻·国务院", "url": "https://news.google.com/rss/search?q=%E5%9B%BD%E5%8A%A1%E9%99%A2&hl=zh-CN&gl=CN&ceid=CN:zh-Hans", "kind": "rss"},
        {"name": "Google新闻·航天科技", "url": "https://news.google.com/rss/search?q=%E4%B8%AD%E5%9B%BD+%E8%88%AA%E5%A4%A9+%E7%A7%91%E6%8A%80&hl=zh-CN&gl=CN&ceid=CN:zh-Hans", "kind": "rss"},
        {"name": "Google新闻·时政", "url": "https://news.google.com/rss/search?q=%E4%B8%AD%E5%9B%BD+%E6%97%B6%E6%94%BF&hl=zh-CN&gl=CN&ceid=CN:zh-Hans", "kind": "rss"},
    ],
    [
        {"name": "人民日报数字报", "url": "https://feedx.net/rss/people.xml", "kind": "rss"},
        {"name": "联合国新闻", "url": "https://news.un.org/feed/subscribe/zh/news/all/rss.xml", "kind": "rss"},
        {"name": "中新网滚动", "url": "https://www.chinanews.com.cn/rss/scroll-news.xml", "kind": "rss"},
    ],
]

NOISE_RE = re.compile(
    r"(娱乐|明星|综艺|票房|足球|篮球|彩票|天气预报|降温|降雨|油价|金价|"
    r"电视剧|电影节|演唱会|电竞|游戏|时尚|美食|旅游攻略|潮牌|微讲堂|"
    r"理论中心组|校党委)"
)
EXAM_HINT_RE = re.compile(
    r"(习近平|李强|赵乐际|王沪宁|蔡奇|丁薛祥|李希|国务院|中共中央|全国人大|"
    r"全国政协|中央经济工作会议|全会|规划|意见|条例|白皮书|外交|会见|"
    r"国事访问|联合国|航天|卫星|嫦娥|天宫|神舟|长征|科技|人工智能|"
    r"一带一路|上合|金砖|亚太|台湾|国防|军队|法治|民营经济|乡村振兴|"
    r"高质量发展|中国式现代化|人类命运共同体)"
)
SOURCE_WEIGHT = {
    "中国政府网政策": 50,
    "中新网时政": 40,
    "中新网要闻": 38,
    "人民日报数字报": 36,
    "Google新闻·习近平": 34,
    "Google新闻·国务院": 32,
    "中新网国际": 28,
    "Google新闻·时政": 24,
    "Google新闻·航天科技": 24,
    "中新网财经": 20,
    "联合国新闻": 18,
    "中新网滚动": 8,
}
PREP_RE = re.compile(
    r"(肖秀荣|腿姐|徐涛|王吉|米鹏|石磊|陆寓丰|新东方|文都|海文|中公教育|"
    r"考研帮|粉笔考研|启航考研|万学海文|考研政治辅导)"
)


def today_shanghai() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d")


def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url: str, timeout: int = FETCH_TIMEOUT) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, application/json, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def local_tag(tag: str) -> str:
    return tag.split("}")[-1] if tag else ""


def parse_date(value: str):
    text = (value or "").strip()
    if not text:
        return None
    for candidate in (text, text.replace("Z", "+00:00")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=SHANGHAI)
            return dt
        except ValueError:
            pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError, OverflowError):
        pass
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=SHANGHAI)
    m = re.match(r"^(\d{4})(\d{2})(\d{2})", text)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=SHANGHAI)
    return None


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&#\d+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_rss(raw: bytes) -> list[dict]:
    root = ET.fromstring(raw)
    items = []
    for el in root.iter():
        if local_tag(el.tag) not in {"item", "entry"}:
            continue
        title = date = summary = link = ""
        for child in list(el):
            tag = local_tag(child.tag)
            text = "".join(child.itertext()).strip() if child is not None else ""
            if tag == "title" and text:
                title = strip_html(text)
            elif tag in {"pubDate", "published", "updated", "date"} and text and not date:
                date = text
            elif tag in {"description", "summary", "content"} and text and not summary:
                summary = strip_html(text)[:280]
            elif tag == "link" and not link:
                link = child.get("href") or text
        if title:
            items.append({"title": title, "date": date, "summary": summary, "link": link})
    return items


def parse_govjson(raw: bytes) -> list[dict]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("gov.cn payload is not a list")
    items = []
    for row in data:
        if not isinstance(row, dict):
            continue
        title = strip_html(str(row.get("title") or ""))
        if not title:
            continue
        items.append(
            {
                "title": title,
                "date": str(row.get("pubDate") or ""),
                "summary": strip_html(str(row.get("description") or ""))[:280],
                "link": str(row.get("link") or ""),
            }
        )
    return items


def fetch_feed(feed: dict) -> list[dict]:
    raw = http_get(feed["url"])
    if feed["kind"] == "govjson":
        parsed = parse_govjson(raw)
    else:
        parsed = parse_rss(raw)
    out = []
    for item in parsed:
        item = dict(item)
        item["source"] = feed["name"]
        out.append(item)
    return out


def collect_news(now: datetime | None = None) -> tuple[list[dict], list[str]]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=LOOKBACK_DAYS)
    collected: list[dict] = []
    notes: list[str] = []
    successful_groups = 0

    for group in FEED_GROUPS:
        group_ok = 0
        for feed in group:
            try:
                items = fetch_feed(feed)
            except Exception as exc:  # noqa: BLE001 — keep going through fallbacks
                notes.append(f"FAIL {feed['name']}: {type(exc).__name__}: {exc}")
                continue
            recent = []
            for item in items:
                dt = parse_date(item.get("date") or "")
                if dt is None:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt < cutoff:
                    continue
                recent.append(item)
            notes.append(f"OK   {feed['name']}: {len(items)} items, {len(recent)} recent")
            if recent:
                group_ok += 1
                collected.extend(recent)
        if group_ok:
            successful_groups += 1
        # Keep going through later groups as extra coverage / fallback.

    if not collected:
        raise RuntimeError("all news feeds failed or returned no recent items")
    notes.append(f"successful feed groups: {successful_groups}/{len(FEED_GROUPS)}")
    collected.sort(key=lambda item: parse_date(item.get("date") or "") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return collected, notes


def normalize_title(title: str) -> str:
    text = strip_html(title).lower()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[《》〈〉“”\"'‘’：:，,。.!！？?、·\-—_（）()【】\[\]]", "", text)
    return text


def existing_keys(items: list[dict]) -> set[tuple[str, str]]:
    keys = set()
    for item in items:
        title = normalize_title(str(item.get("title") or ""))
        date = str(item.get("date") or "")
        if title:
            keys.add((title, date))
            keys.add((title, ""))
    return keys


def is_duplicate(title: str, date: str, keys: set[tuple[str, str]]) -> bool:
    norm = normalize_title(title)
    return (norm, date) in keys or (norm, "") in keys


def candidate_score(item: dict) -> tuple:
    title = item.get("title") or ""
    source = item.get("source") or ""
    hint = 20 if EXAM_HINT_RE.search(title) else 0
    local_penalty = -12 if re.search(r"(省委|市委|县委|大学|学院|我省|我市)", title) and not EXAM_HINT_RE.search(title) else 0
    dt = parse_date(item.get("date") or "")
    ts = dt.timestamp() if dt else 0
    return (SOURCE_WEIGHT.get(source, 10) + hint + local_penalty, ts)


def candidate_headlines(news: list[dict], existing: list[dict]) -> list[dict]:
    keys = existing_keys(existing)
    seen = set()
    ranked = []
    for item in news:
        title = item.get("title") or ""
        if not re.search(r"[\u4e00-\u9fff]", title):
            continue
        if NOISE_RE.search(title):
            continue
        dt = parse_date(item.get("date") or "")
        date = dt.astimezone(SHANGHAI).strftime("%Y-%m-%d") if dt else ""
        norm = normalize_title(title)
        if not norm or norm in seen:
            continue
        if is_duplicate(title, date, keys):
            continue
        seen.add(norm)
        ranked.append(
            {
                "title": title,
                "date": date,
                "summary": item.get("summary") or "",
                "source": item.get("source") or "",
                "link": item.get("link") or "",
            }
        )
    ranked.sort(key=candidate_score, reverse=True)
    return ranked[:MAX_CANDIDATES]


def load_dataset(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"{path} is missing an items array")
    return data


def validate_existing_item(item: dict) -> bool:
    return bool(
        isinstance(item, dict)
        and item.get("id")
        and item.get("title")
        and isinstance(item.get("points"), list)
    )


def validate_new_item(item: dict, used_ids: set[str]) -> str | None:
    if not isinstance(item, dict):
        return "item is not an object"
    item_id = str(item.get("id") or "").strip()
    if not ID_RE.match(item_id):
        return f"invalid id: {item_id!r}"
    if item_id in used_ids:
        return f"duplicate id: {item_id}"
    date = str(item.get("date") or "")
    if not DATE_RE.match(date):
        return f"invalid date: {date!r}"
    label = str(item.get("dateLabel") or "")
    if not DATE_LABEL_RE.match(label):
        return f"invalid dateLabel: {label!r}"
    cat = str(item.get("cat") or "")
    if cat not in ALLOWED_CATS:
        return f"invalid cat: {cat!r}"
    title = str(item.get("title") or "").strip()
    if len(title) < 4:
        return "title too short"
    summary = str(item.get("summary") or "").strip()
    if len(summary) < 4:
        return "summary too short"
    points = item.get("points")
    if not isinstance(points, list) or not (2 <= len(points) <= 5):
        return "points must contain 2–5 strings"
    if any(not str(p).strip() for p in points):
        return "empty point"
    blob = " ".join(
        [title, summary, str(item.get("note") or ""), str(item.get("where") or "")]
        + [str(p) for p in points]
    )
    if PREP_RE.search(blob):
        return "mentions a test-prep teacher or institution"
    where = item.get("where")
    if where is not None and not isinstance(where, str):
        return "where must be a string"
    note = item.get("note")
    if note is not None and not isinstance(note, str):
        return "note must be a string"
    return None


def sanitize_new_item(item: dict, used_ids: set[str], seq_by_date: dict[str, int]) -> dict | None:
    if not isinstance(item, dict):
        return None
    date = str(item.get("date") or "").strip()
    if not DATE_RE.match(date):
        dt = parse_date(date)
        date = dt.astimezone(SHANGHAI).strftime("%Y-%m-%d") if dt else ""
    if not DATE_RE.match(date):
        return None
    seq_by_date[date] = seq_by_date.get(date, 0) + 1
    stamp = date.replace("-", "")
    new_id = f"sz-{stamp}-{seq_by_date[date]}"
    while new_id in used_ids:
        seq_by_date[date] += 1
        new_id = f"sz-{stamp}-{seq_by_date[date]}"
    label = str(item.get("dateLabel") or "").strip()
    if not DATE_LABEL_RE.match(label):
        y, m, d = date.split("-")
        label = f"{y}.{m}.{d}"
    cat = str(item.get("cat") or "").strip()
    points = item.get("points") if isinstance(item.get("points"), list) else []
    clean_points = [str(p).strip() for p in points if str(p).strip()][:5]
    cleaned = {
        "id": new_id,
        "date": date,
        "dateLabel": label.replace("-", "—") if "—" not in label and re.search(r"\d-\d{2}$", label) else label,
        "cat": cat,
        "title": str(item.get("title") or "").strip(),
        "summary": str(item.get("summary") or "").strip(),
        "points": clean_points,
    }
    where = str(item.get("where") or "").strip()
    note = str(item.get("note") or "").strip()
    if where:
        cleaned["where"] = where
    if note:
        cleaned["note"] = note
    err = validate_new_item(cleaned, used_ids)
    if err:
        log(f"skip invalid item {cleaned.get('title')!r}: {err}")
        return None
    return cleaned


def merge_items(existing: list[dict], new_items: list[dict]) -> list[dict]:
    kept = [item for item in existing if validate_existing_item(item)]
    if len(kept) != len(existing):
        raise ValueError("existing shizheng.json contains malformed items; refusing to rewrite")
    keys = existing_keys(kept)
    used_ids = {str(item.get("id")) for item in kept}
    seq_by_date: dict[str, int] = {}
    merged = list(kept)
    for raw in new_items:
        cleaned = sanitize_new_item(raw, used_ids, seq_by_date)
        if not cleaned:
            continue
        if is_duplicate(cleaned["title"], cleaned["date"], keys):
            log(f"skip duplicate: {cleaned['title']}")
            continue
        merged.append(cleaned)
        used_ids.add(cleaned["id"])
        keys.add((normalize_title(cleaned["title"]), cleaned["date"]))
        keys.add((normalize_title(cleaned["title"]), ""))
    merged.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
    return merged


def extract_json_object(text: str) -> dict:
    blob = (text or "").strip()
    if blob.startswith("```"):
        blob = re.sub(r"^```(?:json)?\s*", "", blob)
        blob = re.sub(r"\s*```$", "", blob)
    try:
        data = json.loads(blob)
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"items": data}
    except json.JSONDecodeError:
        pass
    start = blob.find("{")
    end = blob.rfind("}")
    if start >= 0 and end > start:
        data = json.loads(blob[start : end + 1])
        if isinstance(data, dict):
            return data
    raise ValueError("DeepSeek response is not valid JSON")


def call_deepseek(candidates: list[dict], existing: list[dict], api_key: str) -> list[dict]:
    existing_titles = [str(x.get("title") or "") for x in existing[:80]]
    system = (
        "你是考研政治时政编辑。只根据给定新闻候选，筛选对考研政治有价值的国内外时政，"
        "整理成严格 JSON。必须遵守：\n"
        "1. 只保留国内重要讲话、会议政策、科技成就、国际外交，以及同等分量的全国性时政。\n"
        "2. 忽略地方琐事、娱乐体育、社会花边、天气预报、普通事故和广告。\n"
        "3. 不得提及任何考研辅导老师、培训机构或备考品牌。\n"
        "4. 不得编造未出现在候选中的事件；表述须客观、可核对。\n"
        "5. 只输出一个 JSON 对象，不要 Markdown。格式为 {\"items\":[...]}。\n"
        "6. 每条字段：id, date, dateLabel, cat, title, summary, points；where 与 note 可选。\n"
        "7. cat 只能是 talk / meet / tech / intl。\n"
        "8. date 用 YYYY-MM-DD；dateLabel 用 YYYY.MM.DD 或 YYYY.MM.DD—DD。\n"
        "9. points 为 2 到 5 条考试风格短句，重点词用 ==重点词== 标出。\n"
        "10. 若没有合格新闻，返回 {\"items\":[]}。"
    )
    user = {
        "today": today_shanghai(),
        "already_in_bank": existing_titles,
        "candidates": candidates,
        "instruction": "从 candidates 中选出考研政治值得记忆的条目，输出 JSON。",
    }
    payload = {
        "model": DEEPSEEK_MODEL,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ],
    }
    req = urllib.request.Request(
        DEEPSEEK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"DeepSeek HTTP {exc.code}: {detail}") from exc
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected DeepSeek response: {body!r}"[:500]) from exc
    parsed = extract_json_object(content)
    items = parsed.get("items")
    if items is None and isinstance(parsed.get("data"), list):
        items = parsed["data"]
    if not isinstance(items, list):
        raise ValueError("DeepSeek JSON missing items array")
    return items


def atomic_write(path: Path, data: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    parsed = json.loads(text)
    if not isinstance(parsed.get("items"), list) or not parsed["items"]:
        raise ValueError("refusing to write empty or malformed dataset")
    fd, tmp_name = tempfile.mkstemp(prefix="shizheng.", suffix=".json.tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        check = json.loads(Path(tmp_name).read_text(encoding="utf-8"))
        if check.get("updatedAt") != data.get("updatedAt") or len(check.get("items") or []) != len(data["items"]):
            raise ValueError("temp file failed verification")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def run_update(dry_run: bool, fetch_only: bool) -> int:
    dataset = load_dataset(DATA_PATH)
    existing = dataset["items"]
    log(f"loaded {len(existing)} existing items from {DATA_PATH.name}")

    news, notes = collect_news()
    for line in notes:
        log(line)
    log(f"collected {len(news)} recent raw headlines")
    candidates = candidate_headlines(news, existing)
    log(f"{len(candidates)} new candidate headlines after dedup/filter")
    for item in candidates[:12]:
        log(f"  - [{item['date']}] {item['title']} ({item['source']})")

    if fetch_only:
        return 0 if candidates or news else 1

    new_items: list[dict] = []
    if candidates:
        api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not api_key:
            if dry_run:
                log("DEEPSEEK_API_KEY is not set; dry-run stops after news collection")
                return 0
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        new_items = call_deepseek(candidates, existing, api_key)
        log(f"DeepSeek returned {len(new_items)} items")
    else:
        log("no new candidates; keeping existing items")

    merged = merge_items(existing, new_items)
    added = len(merged) - len(existing)
    updated = {
        "updatedAt": today_shanghai(),
        "items": merged,
    }
    log(f"merge result: {len(existing)} existing + {added} new = {len(merged)}; updatedAt={updated['updatedAt']}")

    if dry_run:
        log("dry-run: shizheng.json was not written")
        old_ids = {str(x.get("id")) for x in existing}
        preview = {"updatedAt": updated["updatedAt"], "added": added, "new_titles": [x["title"] for x in merged if str(x.get("id")) not in old_ids][:10]}
        log(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    atomic_write(DATA_PATH, updated)
    log(f"wrote {DATA_PATH}")
    return 0


def run_self_test() -> int:
    failures = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)
            log(f"FAIL {msg}")
        else:
            log(f"OK   {msg}")

    dataset = load_dataset(DATA_PATH)
    check(len(dataset["items"]) >= 49, "existing bank still has at least 49 items")
    check(all(validate_existing_item(x) for x in dataset["items"]), "existing items remain structurally valid")

    good = {
        "id": "tmp",
        "date": "2026-12-24",
        "dateLabel": "2026.12.24",
        "cat": "meet",
        "title": "国务院印发测试规划",
        "where": "北京",
        "summary": "国务院印发测试用规划。",
        "points": ["坚持==高质量发展==。", "目标是推进==中国式现代化==。"],
        "note": "规划类题目常考主题与主线。",
    }
    used = {x["id"] for x in dataset["items"]}
    cleaned = sanitize_new_item(good, used, {})
    check(cleaned is not None and cleaned["id"].startswith("sz-20261224-"), "valid item is accepted and re-ided")

    bad_cat = dict(good, cat="sports")
    check(sanitize_new_item(bad_cat, used, {}) is None, "invalid cat is rejected")
    bad_points = dict(good, points=["只有一条"])
    check(sanitize_new_item(bad_points, used, {}) is None, "too few points are rejected")
    banned = dict(good, note="参见肖秀荣讲义")
    check(sanitize_new_item(banned, used, {}) is None, "test-prep mentions are rejected")

    dup_title = dataset["items"][0]["title"]
    dup_date = dataset["items"][0]["date"]
    merged = merge_items(dataset["items"], [dict(good, title=dup_title, date=dup_date, dateLabel="2026.11.19")])
    check(len(merged) == len(dataset["items"]), "duplicate title+date is not merged")

    merged2 = merge_items(dataset["items"], [good, dict(good, title="另一条合格时政标题")])
    check(len(merged2) == len(dataset["items"]) + 2, "two new unique items are appended")
    check(merged2[0]["date"] >= merged2[-1]["date"], "merged items stay sorted by date descending")
    check(all(any(old["id"] == item["id"] for item in merged2) for old in dataset["items"]), "all original items are preserved")

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "shizheng.json"
        path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        try:
            atomic_write(path, {"updatedAt": "2026-12-24", "items": []})
            check(False, "empty dataset must not be written")
        except ValueError:
            check(path.read_text(encoding="utf-8") == before, "failed write leaves original file intact")
        atomic_write(path, {"updatedAt": "2026-12-24", "items": merged2})
        written = json.loads(path.read_text(encoding="utf-8"))
        check(written["updatedAt"] == "2026-12-24" and len(written["items"]) == len(merged2), "atomic write stores valid JSON")

    sample_rss = """<?xml version="1.0"?><rss><channel>
      <item><title>国务院印发测试文件</title><pubDate>Thu, 24 Dec 2026 09:00:00 +0800</pubDate>
      <description>摘要</description></item></channel></rss>""".encode("utf-8")
    parsed = parse_rss(sample_rss)
    check(parsed and parsed[0]["title"] == "国务院印发测试文件", "RSS parser reads title")
    gov = parse_govjson(json.dumps([{"title": "国务院批复测试", "pubDate": "2026-12-23", "description": "说明", "link": "https://www.gov.cn/x"}]).encode("utf-8"))
    check(gov and gov[0]["date"] == "2026-12-23", "gov.cn JSON parser reads pubDate")

    if failures:
        log(f"{len(failures)} self-test failure(s)")
        return 1
    log("self-test passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Update shizheng.json from public news feeds and DeepSeek")
    parser.add_argument("--dry-run", action="store_true", help="fetch and merge in memory without writing")
    parser.add_argument("--fetch-only", action="store_true", help="only fetch and print recent headlines")
    parser.add_argument("--self-test", action="store_true", help="run merge/validation checks without network writes")
    args = parser.parse_args(argv)
    try:
        if args.self_test:
            return run_self_test()
        return run_update(dry_run=args.dry_run, fetch_only=args.fetch_only)
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
