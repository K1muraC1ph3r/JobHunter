#!/usr/bin/env bash
# Full security job scan — all three discovery sources, one command.
# Greenhouse + Ashby + Workable -> out/discovered_matches.{md,csv}
# Usage: ./run_scan.sh
set -uo pipefail
cd "$(dirname "$0")"

ts() { date +%H:%M:%S; }
echo "=== JOB SCAN started $(ts) ==="

# 1. archive previous output
mkdir -p out
[ -f out/discovered_matches.md ]  && cp out/discovered_matches.md  "out/discovered_matches.prev.md"
[ -f out/discovered_matches.csv ] && cp out/discovered_matches.csv "out/discovered_matches.prev.csv"
rm -f out/discovered_matches.md out/discovered_matches.csv

# 2. reset all three checkpoints for a clean full pass
python3 -c "import gh_discover as g; m=g.load_master(); g.write_progress(0,len(m),'',0,0)"
python3 -c "import ats_discover as a; [a.write_progress(x,0,len(a.load_master(x)),'',0,0) for x in ('ashby','workable')]"

# 3. Greenhouse (batched loop until the checkpoint is exhausted)
echo "[greenhouse] scanning ..."
for _ in $(seq 1 30); do
  rem=$(grep -oP 'remaining:\s*\K\d+' harvest_progress.md)
  [ "${rem:-0}" -eq 0 ] && break
  python3 gh_discover.py >/dev/null 2>&1
done
echo "[greenhouse] done $(ts)"

# 4. Ashby + Workable (each runs its own batches to completion)
echo "[ashby] scanning ..."
python3 ats_discover.py ashby --all >/dev/null 2>&1
echo "[ashby] done $(ts)"
echo "[workable] scanning ..."
python3 ats_discover.py workable --all >/dev/null 2>&1
echo "[workable] done $(ts)"

# 4b. Curated TARGETS pass. Discovery only walks the Common Crawl-harvested
# slugs; the hand-picked companies in jobsearch.TARGETS (including boutique
# pentest firms that are often missing from the harvested lists) are scanned
# here. Writes matches.md, matches.csv, above_bar.md, pass_audit.md into out/curated/.
echo "[curated] scanning ${CURATED_N:-136} hand-picked targets ..."
python3 jobsearch.py out/curated >out/curated_run.log 2>&1 \
  && echo "[curated] done $(ts)" \
  || echo "[curated] FAILED $(ts) — see out/curated_run.log"

# 5. print the shortlist
echo
echo "=== SHORTLIST (fresh <15d, mid-and-below, all filters applied) ==="
python3 - <<'PY'
import csv, collections, jobsearch as js
try:
    rows = list(csv.DictReader(open("out/discovered_matches.csv")))
except FileNotFoundError:
    rows = []
def src(r):  return "ashby" if "ashbyhq.com" in r["url"] else ("workable" if "workable.com" in r["url"] else "gh")
def age(r):
    try: return int(r["age_days"])
    except: return None
tiers = collections.Counter(r["tier"] for r in rows)
by_src = collections.Counter(src(r) for r in rows)
print(f"{len(rows)} matches  |  tiers: {dict(tiers)}  |  sources: {dict(by_src)}\n")
rank = {"APPLY":0,"GROWIN":1,"REACH":2,"STRETCH":3,"DEV":4}
seen = set()
for r in sorted(rows, key=lambda r:(rank.get(r["tier"],9), age(r) if age(r) is not None else 99)):
    k = (r["company"], r["title"])
    if k in seen: continue
    seen.add(k)
    pay = r["comp"] if r["pay_status"]=="ok" else ("pay?" if r["pay_status"]=="unlisted" else r["comp"])
    fed = " /"+r["fed_flag"] if r.get("fed_flag") else ""
    gig = " /"+r["gig"] if r.get("gig") else ""
    oncall = " /📟"+r["on_call"] if r.get("on_call") else ""
    # years marker: seniority hides in the JD body, not the title.
    # ⏳ = JD demands this many years; compare it to your own years of experience.
    yrs = f" /⏳{r['years_min']}yr" if r.get("years_min") else ""
    print(f"  [{r['tier']}] {r['coverage_pct']:>3}% - {r['company']} - {r['title']}  ({pay}, {age(r)}d, {src(r)}){yrs}{fed}{gig}{oncall}")
if not rows:
    print("  (no roles cleared the filters this run)")
PY

# 6. print the curated-targets shortlist — separate from
# discovery above, since these are the hand-picked companies incl. pentest firms.
echo
echo "=== CURATED TARGETS (hand-picked companies, incl. pentest firms) ==="
python3 - <<'PY'
import csv, collections
try:
    rows = list(csv.DictReader(open("out/curated/matches.csv")))
except FileNotFoundError:
    rows = []
if not rows:
    print("  (no curated roles cleared the filters this run)")
else:
    tiers = collections.Counter(r.get("tier","?") for r in rows if r.get("tier") != "PASS")
    print(f"{sum(tiers.values())} matches  |  tiers: {dict(tiers)}\n")
    rank = {"APPLY":0,"GROWIN":1,"REACH":2,"STRETCH":3,"DEV":4}
    # PASS = under 50% coverage. It stays in matches.csv for audit, but printing
    # it would just add noise to the shortlist.
    for r in sorted((r for r in rows if r.get("tier") != "PASS"),
                    key=lambda r: rank.get(r.get("tier",""),9)):
        pay = r.get("comp") or "pay?"
        age = r.get("age_days","?")
        yrs = f" /⏳{r['years_min']}yr" if r.get("years_min") else ""
        print(f"  [{r.get('tier','?')}] {r.get('coverage_pct','?'):>3}% - {r.get('company','?')} - {r.get('title','?')}  ({pay}, {age}d){yrs}")
PY
echo
echo "=== SCAN COMPLETE $(ts) — discovery: out/discovered_matches.md | curated: out/curated/matches.md ==="
