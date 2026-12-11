# Job-Hunting

Tools for finding job postings that actually fit you, pulled straight from the
public job-board APIs that companies' applicant tracking systems (ATS) publish.

There are two ways to use this repo:

| | What it is | Best for |
| --- | --- | --- |
| **`jobhunt-template.sh`** | A single bash script. You give it a list of companies and some regex filters, and it writes the matching roles to a text file. | Getting started quickly, or tracking a short list of companies |
| **The Python pipeline** | `jobsearch.py` plus the discovery scripts. Scans thousands of companies, scores every posting against *your* skills, and sorts the results into tiers. | A serious, ongoing search |

The prefilled values (filters, skill profile, company lists) are tuned for an
early-career, remote, US-based **security engineering** search. They're there
so you can see how everything works. Replace them with choices that fit your
own search.

---

## Responsible use — please read first

These scripts use the **public, documented** job-board APIs that Greenhouse,
Lever, Ashby, Workable, SmartRecruiters, Recruitee and Workday publish so
listings can be syndicated to candidates and aggregators. Used the way they're
intended, a personal search run once or twice a day, that's normal use.

**Do:**
- Be a polite client: keep the built-in timeouts and batch sizes, and don't
  retry-storm a board that's failing.
- Run the scans at a sensible pace: by hand, or at most a couple of times a
  day on a personal cron job.

**Do not:**
- Run this in a tight loop (every few seconds or minutes).
- Wrap it in a service that scans boards continuously without first reading
  each ATS provider's API terms.
- Redistribute the fetched listings commercially or as your own dataset.
- Strip this notice when sharing the code.

These endpoints exist because companies *want* their job posts seen. Don't give
the ATS providers a reason to lock them down.

---

## Requirements

- **Python 3.10+**, standard library only (no `pip install` needed)
- **bash** and **curl** for `run_scan.sh`
- **jq** only if you use `jobhunt-template.sh` (`sudo apt install curl jq`, or `brew install jq` on macOS)

---

## The Python pipeline

### Files

| File | Role |
| --- | --- |
| `jobsearch.py` | The core. It holds the fetchers for each ATS, all the filters, your `RESUME_PROFILE`, the requirement scoring and tiering, and a hand-picked `TARGETS` company list. Run it directly to scan the curated targets. |
| `gh_discover.py` | Discovery for **Greenhouse**. Walks `greenhouse_slugs.txt` 200 companies at a time and scores every posting with `jobsearch.py`'s logic. It can resume where it left off. |
| `ats_discover.py` | The same discovery process for **Ashby** and **Workable**. |
| `run_scan.sh` | One command that runs all of the above and prints a ranked shortlist. |
| `greenhouse_slugs.txt`, `ashby_slugs.txt`, `workable_slugs.txt` | The master company lists the discovery scripts walk, about 9,000 boards in total. |
| `scrum_search.py`, `scrum_discover.py` | A separate, self-contained example of the same approach for **Scrum Master** roles. It's useful as a model if you're hunting for a non-security job. |

### Quick start

```bash
# 1. Make the pipeline yours (see "Customizing" below). At minimum,
#    edit RESUME_PROFILE in jobsearch.py.

# 2. Run the full scan: curated targets + Greenhouse/Ashby/Workable discovery
./run_scan.sh

# Or run pieces individually:
python3 jobsearch.py out/curated       # curated TARGETS only
python3 gh_discover.py                 # next 200 Greenhouse companies
python3 ats_discover.py ashby --all    # every Ashby company, in batches
python3 ats_discover.py workable       # next 200 Workable companies
```

A full discovery pass takes a while because it walks every slug list. Progress
is saved to `harvest_progress*.md` after every batch, so you can stop and pick
up later.

### Output

Everything lands in `out/` (git-ignored):

- `out/discovered_matches.md` / `.csv`: discovery results from all three ATSs
- `out/curated/matches.md` / `.csv`: results for the hand-picked `TARGETS`
- `out/curated/above_bar.md`: roles that fit the theme but ask for experience
  you don't have yet, kept there so you know what to build toward
- `out/curated/pass_audit.md`: roles that were filtered out, and why, so you
  can check the filters aren't too aggressive

`run_scan.sh` also prints the shortlist to the terminal. It looks like this:

```
[APPLY]  78% - ExampleCo - Security Engineer  ($110k-$140k, 3d, gh) /⏳3yr
```

That line shows the tier, how much of the posting you cover, the company and
title, pay, posting age, source ATS, and the years of experience the posting
asks for.

### How scoring works

1. **Hard filters** drop roles you'd never take. They check the title
   (`TITLE_INCLUDE` / `TITLE_EXCLUDE`), location (US-remote only by default),
   clearance and federal work, staffing agencies, pay floor (`PAY_FLOOR`),
   posting age, and deal-breakers in the job description (`JD_DROP_PATTERNS`).
2. **Requirement extraction** pulls the requirement bullets out of the job
   description.
3. **Tagging**: each bullet is matched against `REQUIREMENT_PATTERNS` and given
   a skill tag (`python`, `kubernetes`, `five_plus_yrs_secops`, ...).
4. **Coverage**: each tag is looked up in your `RESUME_PROFILE` as
   `have` / `partial` / `bridgeable` / `miss`, which produces a coverage
   percentage.
5. **Tiering**: coverage, hard-bar hits (`HARD_BAR_PATTERNS`), years required
   and "will train" signals decide whether a role is **APPLY**, **GROWIN**
   (a forgiving role you can grow into), **REACH**, **STRETCH**, **DEV**
   (the Python developer track) or **PASS**.

### Customizing

All of this is in `jobsearch.py` unless noted.

| What | Where |
| --- | --- |
| Your skills | `RESUME_PROFILE`. **The shipped values are a fictional example**, so rate every key for yourself. |
| Which job titles count | `TITLE_INCLUDE`, `TITLE_EXCLUDE` |
| Where you can work | `US_REMOTE_POS`, `US_LOCATION_KEYWORDS`, `NON_US_LOCATION_KEYWORDS` |
| Deal-breakers in the job description | `JD_DROP_PATTERNS`, `CLEARANCE_PATTERNS` |
| "Too senior for me" signals | `HARD_BAR_PATTERNS` |
| Minimum pay | `PAY_FLOOR` (also the pay check in `gh_discover.py`) |
| Maximum posting age | `JOBHUNT_MAX_AGE_DAYS` env var (default 15) |
| Companies to never show | `COMPANY_BLOCKLIST`, `TIER_BLOCKLIST`, `DEFENSE_BLOCKLIST`, `STAFFING_BLOCKLIST` |
| Your hand-picked companies | `TARGETS` |

### Refreshing the slug lists

The slug lists are built from the free, public
[Common Crawl](https://commoncrawl.org/) index. To rebuild them:

```bash
python3 gh_discover.py --rebuild
python3 ats_discover.py ashby --rebuild
python3 ats_discover.py workable --rebuild
```

Lever boards can't be harvested this way, because Lever's `robots.txt` keeps
them out of Common Crawl. Add Lever companies by hand to `TARGETS` instead.

---

## The bash template: `jobhunt-template.sh`

This is a lighter option with no Python and no scoring. It runs regex filters
over a company list you curate yourself.

```bash
./jobhunt-template.sh                            # uses companies.txt, results.txt, skipped.txt
./jobhunt-template.sh mylist.txt out.txt skip.txt
```

`companies.txt` has one entry per line in the form `<ats>:<slug>`, where
`<ats>` is `greenhouse`, `lever` or `ashby`. Lines starting with `#` are
ignored. The included `companies.txt` is an example list.

### Finding a company's slug

Click into any job on the company's careers page and look at the URL:

| ATS | URL looks like | Verify with |
| --- | --- | --- |
| Greenhouse | `boards.greenhouse.io/<slug>/jobs/<id>` | `https://boards-api.greenhouse.io/v1/boards/<slug>/jobs` |
| Lever | `jobs.lever.co/<slug>/<id>` | `https://api.lever.co/v0/postings/<slug>?mode=json` |
| Ashby | `jobs.ashbyhq.com/<slug>/<uuid>` | `https://api.ashbyhq.com/posting-api/job-board/<slug>` |

If the verify URL returns JSON, the slug is right. If it returns a 404 or
HTML, it's wrong, and the company will end up in `skipped.txt`.

### Tuning

Edit the `CONFIG` block at the top of the script. Every filter is a
case-insensitive POSIX extended regex, with a comment explaining it.
The `JD_DROP_*` filters drop roles. The `JD_FLAG_*` filters only tag them in
the output.

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Lots of skipped boards | Wrong slugs, or the company has moved to a different ATS. Re-verify the slug. |
| No results at all | The filters are too aggressive, or `RESUME_PROFILE` is mostly `miss`. Check `out/curated/pass_audit.md` to see what's being dropped. |
| A discovery run seems stuck | Some boards are slow, and every request has a timeout, so the run will move on. Progress is saved after each batch. |
| Results look stale | Slugs change as companies switch ATS, get acquired or rebrand. Rebuild the slug lists every few months. |
