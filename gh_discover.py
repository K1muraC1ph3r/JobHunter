#!/usr/bin/env python3
"""
Greenhouse discovery harvester — resumable, 200 companies per batch.

What it does:
  1. Builds a master list of Greenhouse company slugs from the Common Crawl
     index (curl-able, free, public) -> greenhouse_slugs.txt  (built once, reused).
  2. Walks that list 200 companies at a time, resuming from a checkpoint note
     (harvest_progress.md) so each run continues where the last left off.
  3. For each company it scrapes the live Greenhouse board and scores every
     posting through jobsearch.py's bridge model (same filters / coverage /
     Apply-Reach-Stretch tiers), so you only ever see roles that match you.

Outputs (accumulate across batches):
  - out/discovered_matches.md / .csv  — matching roles, one section per batch
Checkpoint:
  - harvest_progress.md  — "processed: N", master total, last slug, timestamp

Usage:
  ./gh_discover.py            # process the next 200 companies
  ./gh_discover.py --rebuild  # re-harvest the master slug list from Common Crawl
"""
from __future__ import annotations

import csv
import os
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import jobsearch as js  # one source of truth for the bridge model

BATCH = 200
MAX_AGE_DAYS = int(os.environ.get("JOBHUNT_MAX_AGE_DAYS", "15"))  # default 15 days; env override for broader sweeps
HERE = Path(__file__).parent
MASTER = HERE / "greenhouse_slugs.txt"
PROGRESS = HERE / "harvest_progress.md"
OUT_DIR = HERE / "out"
MATCH_MD = OUT_DIR / "discovered_matches.md"
MATCH_CSV = OUT_DIR / "discovered_matches.csv"

UA = "Mozilla/5.0 (jobhunt-discover)"

# slug noise: greenhouse URLs also embed job ids / hashes, not company boards
_JUNK = {"embed", "v1", "jobs", "job"}
_SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_HEXISH = re.compile(r"^[0-9a-f]{12,}$")


def _get(url: str, timeout: int = 90, retries: int = 4) -> str:
    """GET with retry/backoff — Common Crawl's index servers drop connections
    and rate-limit (HTTP 503) frequently."""
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 — transient network/HTTP errors
            last = e
            time.sleep(2 * (attempt + 1))  # 2s, 4s, 6s backoff
    raise last


def _clean_slug(s: str) -> str | None:
    s = s.strip().lower()
    if not s or s in _JUNK:
        return None
    if s.isdigit() or _HEXISH.match(s):
        return None
    if not _SLUG_OK.match(s):
        return None
    return s


PAGE_CAP = 60  # safety bound on Common Crawl pages per harvest


def _slugs_from_cc_page(text: str) -> set[str]:
    out: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        m = re.search(r"boards\.greenhouse\.io/([^/?#]+)", rec.get("url", ""))
        if m:
            s = _clean_slug(m.group(1))
            if s:
                out.add(s)
    return out


# Both Greenhouse board hosts: the legacy `boards.` and the newer `job-boards.`
# host many companies migrated to. The slug regex in _slugs_from_cc_page matches
# either, since "boards.greenhouse.io/" is a substring of "job-boards...".
_CC_HOSTS = ("boards.greenhouse.io/*", "job-boards.greenhouse.io/*")


def harvest_master(stop_after: str | None = None) -> list[str]:
    """Page Common Crawl for every Greenhouse board slug (full A–Z) across both
    board hosts. Unions with any existing master so the resume cursor stays valid.
    `stop_after`, if given, early-breaks once CC's sorted stream passes that
    prefix (legacy behaviour); the default None harvests the whole alphabet."""
    print("Harvesting Greenhouse slugs from Common Crawl ...")
    idx = json.loads(_get("https://index.commoncrawl.org/collinfo.json", 30))[0]["cdx-api"]
    print(f"  index: {idx}")

    slugs: set[str] = set()
    if MASTER.exists():  # never lose previously harvested companies
        slugs.update(s for s in MASTER.read_text().splitlines() if s.strip())

    for host in _CC_HOSTS:
        base = idx + "?" + urllib.parse.urlencode({"url": host, "output": "json"})
        try:
            npages = int(_get(base + "&showNumPages=true", 30).strip())
        except (ValueError, Exception):
            npages = 1
        target = stop_after or "the full alphabet"
        print(f"  {host}: CC reports {npages} pages; paging through {target}")

        advanced = ""  # furthest slug reached in CC's sorted stream
        for page in range(min(npages, PAGE_CAP)):
            try:
                page_slugs = _slugs_from_cc_page(_get(base + f"&page={page}"))
            except Exception:
                print(f"    page {page + 1}/{npages}: failed after retries — skipping")
                continue
            slugs.update(page_slugs)
            if page_slugs:
                advanced = max(advanced, max(page_slugs))
            print(f"    page {page + 1}/{npages}: {len(slugs)} unique so far (reached '{advanced}')")
            if stop_after and advanced and advanced >= stop_after:
                break

    ordered = sorted(slugs)
    MASTER.write_text("\n".join(ordered) + "\n")
    print(f"  wrote {len(ordered)} unique slugs -> {MASTER.name}")
    return ordered


def load_master() -> list[str]:
    if not MASTER.exists():
        return harvest_master()
    return [s for s in MASTER.read_text().splitlines() if s.strip()]


def read_progress() -> tuple[int, str]:
    if not PROGRESS.exists():
        return 0, ""
    txt = PROGRESS.read_text()
    m = re.search(r"processed:\s*(\d+)", txt)
    s = re.search(r"last_slug:\s*(\S+)", txt)
    return (int(m.group(1)) if m else 0), (s.group(1) if s else "")


def write_progress(processed: int, total: int, last_slug: str,
                   batch_no: int, found: int) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    remaining = max(0, total - processed)
    PROGRESS.write_text(
        f"# Greenhouse harvest progress\n\n"
        f"_Machine-readable cursor below — do not hand-edit the `processed:` line._\n\n"
        f"- ats: greenhouse\n"
        f"- master_total: {total}\n"
        f"- processed: {processed}\n"
        f"- remaining: {remaining}\n"
        f"- last_slug: {last_slug}\n"
        f"- last_batch_no: {batch_no}\n"
        f"- last_batch_matches: {found}\n"
        f"- last_run: {ts}\n\n"
        f"Next run resumes at company #{processed + 1} of {total} "
        f"(batch size {BATCH}).\n")


# ---- tiering: mirrors jobsearch.run() so discovery and the main run agree ----
def score_posting(j: "js.Job") -> dict | None:
    """Return a scored/tiered match dict for a posting, or None if filtered out."""
    sec_title = js.title_matches(j.title) and js.has_security_context(j.title, j.description_text)
    if not sec_title:
        # Not a security role — try the parallel DEV track (entry/mid Python + backend).
        if js.is_dev_role(j.title):
            return score_dev_posting(j)
        return None  # non-security, non-dev noise — never surface
    # Seniority gate (tuned for an early/mid-career search). A Senior/Lead/III/Staff/Principal TITLE
    # signals ~5 yrs even when the JD states no explicit years floor — drop them
    # (otherwise "Senior" / "III" titles can surface with a high coverage %).
    lvl_n, lvl_label = js.title_level(j.title)
    if lvl_n >= 4:
        return None  # III / Senior / Lead / Staff / Principal — above the target level
    off = js.is_offensive_role(j.title)  # pentest/offensive -> tolerate gig postings
    ok, why = js.is_us_remote(j.location, j.description_text, allow_gig=off)
    if not ok:
        return None
    gig = js.gig_flag(j.title, j.location) if off else ""
    if js.is_defense_company(j.company):
        return None  # defense/federal contractor — hard skip by company name
    if js.is_staffing_company(j.company):
        return None  # third-party staffing agency — hard skip (unknown real client)
    if js.is_tier_blocked(j.company):
        return None  # FAANG-tier / household-name — funnel is saturated, pure noise
    if js.is_clearance_required(j.title, j.description_text):
        return None  # clearance-gated / DoD-FedRAMP — hard skip (the idle-waiting trap)
    fed_flag = js.federal_flag_reason(j.title, j.description_text)  # soft: surface + annotate
    if js.jd_drop_reason(j.title, j.description_text):
        return None  # night-shift / macOS / blockchain / stack
    if js.hard_bar_hits(j.description_text, allow_domain_depth=off):
        return None  # above bar (5+ yrs sec, deep cloud build, K8s, etc.)
    if js.long_shift_reason(j.description_text):
        return None  # 12-hour / long-shift schedule — hard skip

    # Freshness: drop stale postings (>=15d). Unknown-date postings are kept but
    # flagged (age_days=None) rather than dropped, so a missing date field doesn't
    # silently hide a fresh role.
    age_days = js.posting_age_days(j.posted)
    if age_days is not None and age_days >= MAX_AGE_DAYS:
        return None  # stale (older than MAX_AGE_DAYS) — hard skip

    # Pay floor: drop roles that LIST a range under $80k; keep unlisted but flag.
    comp = j.comp or js.extract_comp_from_text(j.description_text)
    pay_status, pay_low = js.pay_floor_status(comp)
    if pay_status == "below":
        return None  # under the pay floor — hard skip

    cov = js.coverage(js.extract_requirements(j.description_text))
    pct = cov["pct"]
    tags = [t for _, _, t in cov["breakdown"]]
    if "five_plus_yrs_secops" in tags or "five_plus_yrs_eng_or_security" in tags:
        pct = min(pct, 49)
    # lvl_n / lvl_label already computed above (seniority gate)

    # Grow-in: forgiving / will-train roles you can start in and grow into.
    # An explicit entry TITLE (Associate / Engineer I / SOC Analyst I / junior)
    # qualifies on its own; otherwise require 2+ forgiving JD signals.
    gw_score, gw_hits = js.growin_signal(j.title, j.description_text)
    entry_title = "entry-title" in gw_hits
    is_growin = (entry_title or gw_score >= 2) and lvl_n <= 4

    matched = cov["have"] + cov["partial"] + cov["bridgeable"] + cov["blocker"]
    denom = matched + cov["unknown"]
    conf = (matched / denom) if denom else 0.0
    if matched < 2 or conf < 0.40:
        tier = "STRETCH" if pct >= 50 else "PASS"
    elif pct >= 80 and cov["blocker"] == 0 and cov["bridgeable"] == 0 and lvl_n <= 4:
        tier = "APPLY"
    elif cov["blocker"] == 0 and cov["bridgeable"] >= 1 and cov["edge"] >= 1 and lvl_n <= 5:
        tier = "REACH"
    else:
        tier = "STRETCH" if pct >= 50 else "PASS"

    # GROW-IN overlay: rescue forgiving roles from PASS and float them above the
    # %-match Stretch pile — the gap IS the job here, so don't penalize low %.
    if is_growin and tier in ("PASS", "STRETCH"):
        tier = "GROWIN"

    if tier == "PASS":
        return None  # discovery surfaces Apply / Grow-in / Reach / Stretch only

    return {
        "tier": tier, "pct": pct, "level": lvl_label,
        "have": cov["have"], "partial": cov["partial"],
        "bridgeable": cov["bridgeable"], "blocker": cov["blocker"],
        "edge": cov["edge"], "bridge_tags": cov["bridge_tags"],
        "comp": comp, "pay_status": pay_status,
        "growin": gw_score, "growin_hits": gw_hits, "fed_flag": fed_flag, "gig": gig,
        "on_call": js.on_call_flag(j.title, j.description_text),
        # years_min: titles alone hide seniority — Bishop Fox
        # "Penetration Tester" and Cobalt "Core Pentester" are both title_level=3
        # (not Senior) but demand 4-5 yrs in the body. Surfacing it lets the
        # shortlist be triaged without opening every posting.
        "years_min": js.years_required(j.description_text),
        "posted": j.posted, "age_days": age_days,
        "company": j.company, "title": j.title, "location": j.location, "url": j.url,
    }


def score_dev_posting(j: "js.Job") -> dict | None:
    """DEV-track path: entry/mid Python + backend/automation dev roles. Non-security,
    so the security coverage model doesn't apply — instead require Python relevance
    and report a light toolkit-fit signal. Same remote/fresh/pay/level/hard-skip gates."""
    # Pure Python dev track. Drops front-end / full-stack / Java-primary roles
    # even if they name-drop Python once (Python-only by design).
    if not js.dev_is_python_centric(j.title, j.description_text):
        return None
    if not js.dev_level_ok(j.title, j.description_text):
        return None  # above Software Engineer II, or JD demands >3 yrs
    ok, why = js.is_us_remote(j.location, j.description_text)
    if not ok:
        return None
    if js.is_tier_blocked(j.company):
        return None  # FAANG-tier / household-name — funnel is saturated, pure noise
    if js.is_defense_company(j.company) or js.is_staffing_company(j.company):
        return None
    if js.is_clearance_required(j.title, j.description_text):
        return None
    fed_flag = js.federal_flag_reason(j.title, j.description_text)
    if js.jd_drop_reason(j.title, j.description_text):
        return None
    if js.long_shift_reason(j.description_text):
        return None
    age_days = js.posting_age_days(j.posted)
    if age_days is not None and age_days >= MAX_AGE_DAYS:
        return None
    comp = j.comp or js.extract_comp_from_text(j.description_text)
    pay_status, _ = js.pay_floor_status(comp)
    if pay_status == "below":
        return None

    pct, hits = js.dev_fit(j.description_text)
    _, lvl_label = js.title_level(j.title)
    return {
        "tier": "DEV", "pct": pct, "level": lvl_label,
        "have": len(hits), "partial": 0, "bridgeable": 0, "blocker": 0,
        "edge": 0, "bridge_tags": [],
        "comp": comp, "pay_status": pay_status,
        "growin": 0, "growin_hits": hits, "fed_flag": fed_flag, "gig": "",
        "on_call": js.on_call_flag(j.title, j.description_text),
        # years_min: titles alone hide seniority — Bishop Fox
        # "Penetration Tester" and Cobalt "Core Pentester" are both title_level=3
        # (not Senior) but demand 4-5 yrs in the body. Surfacing it lets the
        # shortlist be triaged without opening every posting.
        "years_min": js.years_required(j.description_text),
        "posted": j.posted, "age_days": age_days,
        "company": j.company, "title": j.title, "location": j.location, "url": j.url,
    }


def scrape_company(slug: str) -> list[dict]:
    if js.is_blocked_company(slug):
        return []
    try:
        raw = js.fetch_greenhouse(slug)
        jobs = js.parse_greenhouse("discovered", slug, slug, raw)
    except Exception:
        return []
    out = []
    for j in jobs:
        rec = score_posting(j)
        if rec:
            out.append(rec)
    return out


def append_results(batch_no: int, matches: list[dict]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    rank = {"APPLY": 0, "GROWIN": 1, "REACH": 2, "STRETCH": 3, "DEV": 4}
    # Grow-in sorts by how forgiving it is; other tiers by coverage.
    matches.sort(key=lambda m: (rank.get(m["tier"], 9),
                                -m.get("growin", 0) if m["tier"] == "GROWIN" else 0,
                                -m["pct"],
                                m["age_days"] if m.get("age_days") is not None else 9999,
                                -m["edge"]))

    def pay_cell(m: dict) -> str:
        if m.get("pay_status") == "ok" and m.get("comp"):
            return m["comp"]
        if m.get("pay_status") == "unlisted":
            return "pay-unlisted"
        return m.get("comp", "")

    new_csv = not MATCH_CSV.exists()
    with MATCH_CSV.open("a", newline="") as f:
        w = csv.writer(f)
        if new_csv:
            w.writerow(["batch", "tier", "coverage_pct", "have", "partial",
                        "bridgeable", "blocker", "edge", "growin", "fed_flag", "gig", "on_call",
                        "bridge", "company", "title", "level", "years_min", "comp",
                        "pay_status", "posted", "age_days", "location", "url"])
        for m in matches:
            w.writerow([batch_no, m["tier"], m["pct"], m["have"], m["partial"],
                        m["bridgeable"], m["blocker"], m["edge"], m.get("growin", 0),
                        m.get("fed_flag", ""), m.get("gig", ""), m.get("on_call", ""),
                        "; ".join(m["bridge_tags"]),
                        m["company"], m["title"], m["level"],
                        m.get("years_min") or "", m.get("comp", ""),
                        m.get("pay_status", ""), (m.get("posted") or "")[:10],
                        m.get("age_days", ""), m["location"], m["url"]])

    with MATCH_MD.open("a") as f:
        f.write(f"\n## Batch {batch_no} — {ts} — {len(matches)} matches\n\n")
        for m in matches:
            bridge = "; ".join(js.PROOF_ARTIFACTS.get(t, t) for t in m["bridge_tags"])
            pay = pay_cell(m)
            pay_str = f" · 💲 {pay}" if pay else ""
            if m.get("pay_status") == "unlisted":
                pay_str = " · 💲 ⚠️ pay-unlisted (verify ≥$80k)"
            fed = f" · 🇺🇸 {m['fed_flag']}" if m.get("fed_flag") else ""
            gig = f" · ⏳ {m['gig']}" if m.get("gig") else ""
            oncall = f" · 📟 {m['on_call']}" if m.get("on_call") else ""
            age = m.get("age_days")
            if age is not None:
                posted = (m.get("posted") or "")[:10]
                age_str = f" · 📅 {posted} ({age}d ago)"
            else:
                age_str = " · 📅 date-unknown"
            f.write(f"### [{m['tier']}] {m['company']} — {m['title']}  ({m['pct']}%)\n")
            f.write(f"- {m['level']} · `{m['location']}`{pay_str}{fed}{gig}{oncall}{age_str}\n")
            if m["tier"] == "DEV":
                f.write(f"- **Dev-track** (non-security) · toolkit match {m['pct']}%: "
                        f"{', '.join(m.get('growin_hits') or []) or 'n/a'}\n")
            else:
                f.write(f"- {m['have']}✅ {m['partial']}⚠️ {m['bridgeable']}🟡 "
                        f"{m['blocker']}⛔ · {m['edge']}⚔️ edge\n")
            if m["tier"] == "GROWIN" and m.get("growin_hits"):
                f.write(f"- **Grow-in signals ({m.get('growin', 0)}):** "
                        f"{', '.join(m['growin_hits'])}\n")
            if bridge:
                f.write(f"- **Bridge:** {bridge}\n")
            f.write(f"- {m['url']}\n\n")


def main() -> None:
    if "--rebuild" in sys.argv:
        harvest_master()
        return

    # optional: --until <prefix> processes companies up to (not including) the first
    # slug at/after that prefix, instead of a fixed BATCH. e.g. --until g stops at G.
    until = None
    if "--until" in sys.argv:
        i = sys.argv.index("--until")
        if i + 1 < len(sys.argv):
            until = sys.argv[i + 1].strip().lower()

    master = load_master()
    total = len(master)
    processed, last_done = read_progress()
    # resume by last processed slug (robust to the list growing on --rebuild);
    # fall back to the count if that slug isn't present.
    if last_done and last_done in master:
        start = master.index(last_done) + 1
    else:
        start = processed
    if start >= total:
        print(f"Done — all {total} discovered companies processed. "
              f"Run with --rebuild to harvest more.")
        return

    if until:
        end = start
        while end < total and master[end] < until:
            end += 1
        batch_slugs = master[start:end]
        if not batch_slugs:
            print(f"Already at/past prefix '{until}' "
                  f"(next company '{master[start]}'). Nothing to do.")
            return
        scope = f"until prefix '{until}'"
    else:
        batch_slugs = master[start:start + BATCH]
        scope = f"batch size {BATCH}"

    batch_no = start // BATCH + 1
    last_slug = batch_slugs[-1]
    print(f"Batch {batch_no} ({scope}): companies {start + 1}-{start + len(batch_slugs)} "
          f"of {total} (last in batch: {last_slug})")

    matches: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(scrape_company, s): s for s in batch_slugs}
        done = 0
        for fut in as_completed(futs):
            done += 1
            matches.extend(fut.result())
            if done % 50 == 0:
                print(f"  ...{done}/{len(batch_slugs)} companies probed")

    append_results(batch_no, matches)
    processed = start + len(batch_slugs)
    write_progress(processed, total, last_slug, batch_no, len(matches))

    by_tier = {}
    for m in matches:
        by_tier[m["tier"]] = by_tier.get(m["tier"], 0) + 1
    print(f"\nBatch {batch_no} done. Matches: {len(matches)} "
          f"({', '.join(f'{k} {v}' for k, v in sorted(by_tier.items())) or 'none'})")
    print(f"Results appended to {MATCH_MD.name} / {MATCH_CSV.name}")
    print(f"Checkpoint: processed {processed}/{total}; "
          f"last company '{last_slug}'. Next run continues from #{processed + 1}.")


if __name__ == "__main__":
    main()
