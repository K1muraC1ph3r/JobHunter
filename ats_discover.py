#!/usr/bin/env python3
"""
Multi-ATS discovery harvester — same design as gh_discover.py, generalized to
other ATS platforms. Currently powers **Ashby** discovery.

It reuses gh_discover's bridge scorer (`score_posting`) and output writer
(`append_results`) verbatim, so Ashby results land in the SAME
out/discovered_matches.{md,csv} as the Greenhouse run, scored identically
(pay floor, grow-in tier, vuln_recon calibration, security-context gate).

Lever note: jobs.lever.co is NOT indexed by Common Crawl (its robots.txt
disallows crawling board pages — CC only holds robots.txt), so Lever can't be
slug-harvested this way. Curated Lever boards still work via companies.txt in
the main jobsearch.py run.

Usage:
  ./ats_discover.py ashby --rebuild   # (re)harvest the Ashby slug master from CC
  ./ats_discover.py ashby             # process the next 200 companies
  ./ats_discover.py ashby --all       # loop batches until the master is exhausted
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import jobsearch as js
import gh_discover as gh  # one source of truth for scoring + output

HERE = Path(__file__).parent
CC_INDEX = "https://index.commoncrawl.org/collinfo.json"

# Per-ATS config: how to harvest slugs from Common Crawl and how to scrape a board.
ATS = {
    "ashby": {
        "cc_hosts": ["jobs.ashbyhq.com/*"],
        "url_re": re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)"),
        "fetch": js.fetch_ashby,
        "parse": js.parse_ashby,
        "master": HERE / "ashby_slugs.txt",
        "progress": HERE / "harvest_progress_ashby.md",
    },
    "workable": {
        "cc_hosts": ["apply.workable.com/*"],
        "url_re": re.compile(r"apply\.workable\.com/([^/?#]+)"),
        "fetch": js.fetch_workable,
        "parse": js.parse_workable,
        "master": HERE / "workable_slugs.txt",
        "progress": HERE / "harvest_progress_workable.md",
        # non-company path captures from apply.workable.com/{j,api,...}
        "junk": {"j", "api", "widget", "accounts", "spi", "backend", "super", "view"},
    },
    # greenhouse config kept for parity / future unification; the live Greenhouse
    # run is still driven by gh_discover.py against greenhouse_slugs.txt.
    "greenhouse": {
        "cc_hosts": ["boards.greenhouse.io/*", "job-boards.greenhouse.io/*"],
        "url_re": re.compile(r"boards\.greenhouse\.io/([^/?#]+)"),
        "fetch": js.fetch_greenhouse,
        "parse": js.parse_greenhouse,
        "master": HERE / "greenhouse_slugs.txt",
        "progress": HERE / "harvest_progress.md",
    },
}


def harvest_slugs(ats: str) -> list[str]:
    """Page Common Crawl for the ATS board host(s) and write a unioned slug
    master. Full A-Z; unions with any existing master so cursors stay valid."""
    cfg = ATS[ats]
    print(f"Harvesting {ats} slugs from Common Crawl ...")
    idx = json.loads(gh._get(CC_INDEX, 30))[0]["cdx-api"]
    print(f"  index: {idx}")

    slugs: set[str] = set()
    if cfg["master"].exists():
        slugs.update(s for s in cfg["master"].read_text().splitlines() if s.strip())

    for host in cfg["cc_hosts"]:
        base = idx + "?" + urllib.parse.urlencode({"url": host, "output": "json"})
        for page in range(gh.PAGE_CAP):
            try:
                txt = gh._get(base + f"&page={page}")
            except Exception:
                print(f"  {host} page {page}: failed after retries — stopping host")
                break
            found = 0
            for line in txt.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                m = cfg["url_re"].search(rec.get("url", ""))
                if m:
                    s = gh._clean_slug(m.group(1))  # drops robots.txt, hashes, junk
                    if s and s not in cfg.get("junk", ()):
                        slugs.add(s)
                        found += 1
            print(f"  {host} page {page}: +{found} records, {len(slugs)} unique")
            if found == 0:
                break

    ordered = sorted(slugs)
    cfg["master"].write_text("\n".join(ordered) + "\n")
    print(f"  wrote {len(ordered)} unique slugs -> {cfg['master'].name}")
    return ordered


def load_master(ats: str) -> list[str]:
    cfg = ATS[ats]
    if not cfg["master"].exists():
        return harvest_slugs(ats)
    return [s for s in cfg["master"].read_text().splitlines() if s.strip()]


def read_progress(ats: str) -> tuple[int, str]:
    cfg = ATS[ats]
    if not cfg["progress"].exists():
        return 0, ""
    txt = cfg["progress"].read_text()
    m = re.search(r"processed:\s*(\d+)", txt)
    s = re.search(r"last_slug:\s*(\S+)", txt)
    return (int(m.group(1)) if m else 0), (s.group(1) if s else "")


def write_progress(ats: str, processed: int, total: int, last_slug: str,
                   batch_no: int, found: int) -> None:
    cfg = ATS[ats]
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    remaining = max(0, total - processed)
    cfg["progress"].write_text(
        f"# {ats.capitalize()} harvest progress\n\n"
        f"_Machine-readable cursor below — do not hand-edit the `processed:` line._\n\n"
        f"- ats: {ats}\n"
        f"- master_total: {total}\n"
        f"- processed: {processed}\n"
        f"- remaining: {remaining}\n"
        f"- last_slug: {last_slug}\n"
        f"- last_batch_no: {batch_no}\n"
        f"- last_batch_matches: {found}\n"
        f"- last_run: {ts}\n\n"
        f"Next run resumes at company #{processed + 1} of {total} "
        f"(batch size {gh.BATCH}).\n")


def scrape_company(ats: str, slug: str) -> list[dict]:
    cfg = ATS[ats]
    if js.is_blocked_company(slug):
        return []
    try:
        jobs = cfg["parse"]("discovered", slug, slug, cfg["fetch"](slug))
    except Exception:
        return []
    out = []
    for j in jobs:
        rec = gh.score_posting(j)  # identical scoring to the Greenhouse run
        if rec:
            out.append(rec)
    return out


def run_batch(ats: str) -> bool:
    """Process the next BATCH companies. Returns True if more remain."""
    master = load_master(ats)
    total = len(master)
    processed, last_done = read_progress(ats)
    if last_done and last_done in master:
        start = master.index(last_done) + 1
    else:
        start = processed
    if start >= total:
        print(f"Done — all {total} {ats} companies processed. "
              f"Run with --rebuild to harvest more.")
        return False

    batch_slugs = master[start:start + gh.BATCH]
    batch_no = start // gh.BATCH + 1
    last_slug = batch_slugs[-1]
    print(f"[{ats}] Batch {batch_no}: companies {start + 1}-{start + len(batch_slugs)} "
          f"of {total} (last: {last_slug})")

    matches: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(scrape_company, ats, s): s for s in batch_slugs}
        done = 0
        for fut in as_completed(futs):
            done += 1
            matches.extend(fut.result())
            if done % 50 == 0:
                print(f"  ...{done}/{len(batch_slugs)} probed")

    gh.append_results(batch_no, matches)  # same out/discovered_matches.{md,csv}
    processed = start + len(batch_slugs)
    write_progress(ats, processed, total, last_slug, batch_no, len(matches))

    by_tier: dict[str, int] = {}
    for m in matches:
        by_tier[m["tier"]] = by_tier.get(m["tier"], 0) + 1
    print(f"[{ats}] Batch {batch_no} done. Matches: {len(matches)} "
          f"({', '.join(f'{k} {v}' for k, v in sorted(by_tier.items())) or 'none'}); "
          f"processed {processed}/{total}.")
    return processed < total


def main() -> None:
    args = [a for a in sys.argv[1:]]
    ats = next((a for a in args if not a.startswith("-")), None)
    if ats not in ATS:
        print(f"Usage: ./ats_discover.py <{'|'.join(ATS)}> [--rebuild] [--all]")
        return
    if "--rebuild" in args:
        harvest_slugs(ats)
        return
    if "--all" in args:
        while run_batch(ats):
            pass
    else:
        run_batch(ats)


if __name__ == "__main__":
    main()
