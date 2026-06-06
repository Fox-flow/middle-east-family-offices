#!/usr/bin/env python3
"""Discover LinkedIn company/profile URLs via DataForSEO Google Organic SERP.

Reads queries from a text file (one per line). Optional per-query location:
  site:linkedin.com/company "family office" Dubai|United Arab Emirates

Credentials: DATAFORSEO_LOGIN + DATAFORSEO_PASSWORD in env or Family_Offices/.env

Usage:
  python scrape_linkedin_serp.py
  python scrape_linkedin_serp.py --live --limit 3          # quick test (pricier)
  python scrape_linkedin_serp.py --depth 50 --resume
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_QUERIES = SCRIPT_DIR / "middle_east_linkedin_queries.txt"
DEFAULT_OUTPUT = SCRIPT_DIR / "linkedin_family_offices.csv"
DEFAULT_CACHE = SCRIPT_DIR / "cache" / "serp"
ENV_FILE = SCRIPT_DIR / ".env"

LINKEDIN_RE = re.compile(
    r"https?://(?:[\w-]+\.)?linkedin\.com/(?P<kind>company|in)/(?P<slug>[\w%-]+)",
    re.I,
)

FIELDNAMES = [
    "query",
    "location",
    "linkedin_type",
    "linkedin_slug",
    "title",
    "url",
    "description",
    "rank_absolute",
    "domain",
]


def load_env() -> None:
    if not ENV_FILE.is_file():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key:
            os.environ[key] = value


def parse_query_line(line: str, default_location: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "|" in line:
        keyword, location = line.rsplit("|", 1)
        return keyword.strip(), location.strip()
    return line, default_location


def normalize_linkedin_url(url: str) -> str | None:
    m = LINKEDIN_RE.search(url or "")
    if not m:
        return None
    kind = m.group("kind").lower()
    slug = m.group("slug").rstrip("/").lower()
    return f"https://www.linkedin.com/{kind}/{slug}"


def cache_key(keyword: str, location: str, depth: int) -> str:
    raw = f"{keyword}|{location}|{depth}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def extract_rows(
    keyword: str,
    location: str,
    items: list[dict[str, Any]],
    seen: set[str],
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for item in items:
        if (item.get("type") or "").lower() != "organic":
            continue
        url = normalize_linkedin_url(item.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        m = LINKEDIN_RE.search(url)
        rows.append(
            {
                "query": keyword,
                "location": location,
                "linkedin_type": (m.group("kind") if m else "").lower(),
                "linkedin_slug": (m.group("slug") if m else "").lower(),
                "title": (item.get("title") or "").strip(),
                "url": url,
                "description": (item.get("description") or "").strip(),
                "rank_absolute": str(item.get("rank_absolute") or item.get("rank_group") or ""),
                "domain": (item.get("domain") or urlparse(url).netloc).strip(),
            }
        )
    return rows


def items_from_response(resp: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    tasks = getattr(resp, "tasks", None) or []
    for task in tasks:
        status = getattr(task, "status_code", None)
        if status and status >= 40000:
            msg = getattr(task, "status_message", "task failed")
            raise RuntimeError(f"DataForSEO task error {status}: {msg}")
        for result in getattr(task, "result", None) or []:
            for item in getattr(result, "items", None) or []:
                if hasattr(item, "to_dict"):
                    items.append(item.to_dict())
                elif isinstance(item, dict):
                    items.append(item)
                else:
                    items.append(
                        {
                            "type": getattr(item, "type", None),
                            "url": getattr(item, "url", None),
                            "title": getattr(item, "title", None),
                            "description": getattr(item, "description", None),
                            "rank_absolute": getattr(item, "rank_absolute", None),
                            "rank_group": getattr(item, "rank_group", None),
                            "domain": getattr(item, "domain", None),
                        }
                    )
    return items


def task_ready(serp_api: Any, task_id: str) -> bool:
    ready = serp_api.google_organic_tasks_ready()
    for task in getattr(ready, "tasks", None) or []:
        for row in getattr(task, "result", None) or []:
            if getattr(row, "id", None) == task_id:
                return True
    return False


def fetch_task_serp(
    serp_api: Any,
    keyword: str,
    location: str,
    *,
    depth: int,
    language: str,
    poll_seconds: int,
    poll_interval: float,
) -> list[dict[str, Any]]:
    from dataforseo_client.models.serp_task_request_info import SerpTaskRequestInfo

    post = serp_api.google_organic_task_post(
        [
            SerpTaskRequestInfo(
                keyword=keyword,
                location_name=location,
                language_name=language,
                depth=depth,
                device="desktop",
                os="windows",
            )
        ]
    )
    task = (getattr(post, "tasks", None) or [None])[0]
    if not task:
        raise RuntimeError("No task returned from task_post")
    status = getattr(task, "status_code", None)
    if status and status >= 40000:
        raise RuntimeError(getattr(task, "status_message", "task_post failed"))
    task_id = getattr(task, "id", None)
    if not task_id:
        raise RuntimeError("task_post returned no task id")

    deadline = time.time() + poll_seconds
    while time.time() < deadline:
        if task_ready(serp_api, task_id):
            break
        time.sleep(poll_interval)
    else:
        raise TimeoutError(f"Task {task_id} not ready within {poll_seconds}s")

    resp = serp_api.google_organic_task_get_advanced(id=task_id)
    return items_from_response(resp)


def fetch_live_serp(
    serp_api: Any,
    keyword: str,
    location: str,
    *,
    depth: int,
    language: str,
) -> list[dict[str, Any]]:
    from dataforseo_client.models.serp_google_organic_live_advanced_request_info import (
        SerpGoogleOrganicLiveAdvancedRequestInfo,
    )

    resp = serp_api.google_organic_live_advanced(
        [
            SerpGoogleOrganicLiveAdvancedRequestInfo(
                keyword=keyword,
                location_name=location,
                language_name=language,
                depth=depth,
                device="desktop",
                os="windows",
            )
        ]
    )
    return items_from_response(resp)


def main() -> int:
    load_env()
    login = os.environ.get("DATAFORSEO_LOGIN", "").strip()
    password = os.environ.get("DATAFORSEO_PASSWORD", "").strip()
    if not login or not password:
        print(
            "Set DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD in env or Family_Offices/.env",
            file=sys.stderr,
        )
        return 2

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("--location", default="United Arab Emirates", help="Default SERP location")
    ap.add_argument("--language", default="English")
    ap.add_argument("--depth", type=int, default=100)
    ap.add_argument("--live", action="store_true", help="Use live SERP endpoint (faster, ~3x cost)")
    ap.add_argument("--limit", type=int, default=0, help="Only run first N queries (0 = all)")
    ap.add_argument("--resume", action="store_true", help="Skip queries with cache files present")
    ap.add_argument("--poll-seconds", type=int, default=300)
    ap.add_argument("--poll-interval", type=float, default=5.0)
    args = ap.parse_args()

    if not args.queries.is_file():
        print(f"Missing queries file: {args.queries}", file=sys.stderr)
        return 1

    parsed: list[tuple[str, str]] = []
    for line in args.queries.read_text(encoding="utf-8").splitlines():
        item = parse_query_line(line, args.location)
        if item:
            parsed.append(item)
    if args.limit > 0:
        parsed = parsed[: args.limit]

    if not parsed:
        print("No queries to run.", file=sys.stderr)
        return 1

    from dataforseo_client import api_client as dfs_api_provider
    from dataforseo_client import configuration as dfs_config
    from dataforseo_client.api.serp_api import SerpApi

    cfg = dfs_config.Configuration(username=login, password=password)
    seen: set[str] = set()
    all_rows: list[dict[str, str]] = []

    with dfs_api_provider.ApiClient(cfg) as client:
        serp_api = SerpApi(client)
        for i, (keyword, location) in enumerate(parsed, start=1):
            ck = cache_key(keyword, location, args.depth)
            cache_path = args.cache_dir / f"{ck}.json"

            if args.resume and cache_path.is_file():
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
                items = payload.get("items") or []
                print(f"[{i}/{len(parsed)}] cache hit {ck}")
            else:
                print(f"[{i}/{len(parsed)}] {keyword!r} @ {location}")
                try:
                    if args.live:
                        items = fetch_live_serp(
                            serp_api,
                            keyword,
                            location,
                            depth=args.depth,
                            language=args.language,
                        )
                    else:
                        items = fetch_task_serp(
                            serp_api,
                            keyword,
                            location,
                            depth=args.depth,
                            language=args.language,
                            poll_seconds=args.poll_seconds,
                            poll_interval=args.poll_interval,
                        )
                except Exception as exc:
                    print(f"  ERROR: {exc}", file=sys.stderr)
                    continue

                write_json(
                    cache_path,
                    {
                        "query": keyword,
                        "location": location,
                        "depth": args.depth,
                        "items": items,
                    },
                )

            rows = extract_rows(keyword, location, items, seen)
            all_rows.extend(rows)
            print(f"  +{len(rows)} linkedin urls (total unique {len(seen)})")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(all_rows)

    companies = sum(1 for r in all_rows if r["linkedin_type"] == "company")
    profiles = sum(1 for r in all_rows if r["linkedin_type"] == "in")
    print(f"Wrote {len(all_rows)} rows -> {args.output}")
    print(f"  companies={companies} profiles={profiles}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
