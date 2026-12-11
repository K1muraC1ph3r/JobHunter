#!/usr/bin/env python3
"""
Scrum Master discovery — runs scrum_search.py's filters/scoring against the full
A-Z discovery masters (Greenhouse + Ashby + Workable, ~9k companies) instead of
scrum_search's ~130 curated TARGETS.

Reuses scrum_search verbatim as the single source of truth: its Job model,
Greenhouse/Ashby fetchers, and all filters (strict Scrum-Master-only title,
US-remote, 7-day freshness, $100k floor, federal/drug-test exclusion). Adds a
Workable fetcher in the same Job format.

Usage:
  ./scrum_discover.py            # scan all masters, write out/scrum_discovered_<date>.md
"""
from __future__ import annotations

import json
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import scrum_search as ss  # one source of truth for scrum filters + Job model

# Per-ATS concurrency — Workable rate-limits hard (HTTP 429), so throttle it.
WORKERS = {"greenhouse": 12, "ashby": 10, "workable": 5}

HERE = Path(__file__).parent
MASTER_FILES = {
    "greenhouse": HERE / "greenhouse_slugs.txt",
    "ashby": HERE / "ashby_slugs.txt",
    "workable": HERE / "workable_slugs.txt",
}


def _load(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [s for s in path.read_text().splitlines() if s.strip()]


def fetch_workable(industry: str, company: str, slug: str) -> list[ss.Job]:
    """Workable board -> scrum_search.Job list (mirrors ss.fetch_* shape)."""
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    data = json.loads(ss._get(url))
    jobs: list[ss.Job] = []
    for j in data.get("jobs") or []:
        title = j.get("title") or ""
        parts = [p for p in (j.get("city"), j.get("state"), j.get("country")) if p]
        loc = ", ".join(parts)
        if j.get("telecommuting"):
            loc = f"Remote - {loc}" if loc else "Remote"
        link = j.get("url") or j.get("shortlink") or j.get("application_url") or ""
        content = ss._strip_html(j.get("description") or "")
        posted = ss._parse_iso(j.get("published_on") or j.get("created_at"))
        pay_max = ss.parse_pay_max_from_jd(content)  # Workable API exposes no comp
        jobs.append(ss.Job(industry, company, title, loc, link, posted,
                           "", pay_max, content, f"workable:{slug}"))
    return jobs


FETCH = {
    "greenhouse": ss.fetch_greenhouse,
    "ashby": ss.fetch_ashby,
    "workable": fetch_workable,
}


def scan_board(ats: str, slug: str, retries: int = 5):
    """Fetch one board; retry with backoff on HTTP 429 (rate limit)."""
    for attempt in range(retries):
        try:
            return FETCH[ats]("discovered", slug, slug), None
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))  # 2,4,6,8s backoff
                continue
            return [], f"HTTP{e.code}"
        except Exception as e:  # noqa: BLE001 — one dead board never breaks the run
            return [], f"{type(e).__name__}"
    return [], "HTTP429"


def main() -> None:
    results: list[ss.Job] = []
    drop = {"title": 0, "stale": 0, "location": 0, "jd": 0, "pay": 0}
    failed: list[str] = []

    # One pass per ATS so each gets its own throttled worker pool.
    for ats, path in MASTER_FILES.items():
        slugs = _load(path)
        workers = WORKERS.get(ats, 8)
        print(f"[{ats}] scanning {len(slugs)} boards ({workers} workers) ...")
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(scan_board, ats, slug): slug for slug in slugs}
            for f in as_completed(futs):
                slug = futs[f]
                done += 1
                if done % 1000 == 0:
                    print(f"  [{ats}] ...{done}/{len(slugs)}, {len(results)} matches so far")
                jobs, err = f.result()
                if err:
                    failed.append(f"{ats}:{slug} ({err})")
                    continue
                for j in jobs:
                    if not ss.title_matches(j.title):
                        drop["title"] += 1; continue
                    if not ss.is_fresh(j.posted):
                        drop["stale"] += 1; continue
                    ok, lreason = ss.location_ok(j.location, j.description)
                    if not ok:
                        drop["location"] += 1; continue
                    if lreason == "remote-unspecified":
                        j.flags.append("verify-US")
                    if ss.jd_drop_reason(j.description):
                        drop["jd"] += 1; continue
                    if not ss.pay_ok(j.pay_max):
                        drop["pay"] += 1; continue
                    if j.pay_max is None:
                        j.flags.append("comp-undisclosed")
                    results.append(j)

    results.sort(key=lambda r: (-(r.posted.timestamp() if r.posted else 0), r.company))
    out = HERE / "out" / f"scrum_discovered_{datetime.now().strftime('%Y%m%d')}.md"
    ss.write_md(results, failed, drop, out)
    print(f"\nWrote {len(results)} matches to {out}")
    print(f"  drops: {drop} | failed boards: {len(failed)}")


if __name__ == "__main__":
    main()
