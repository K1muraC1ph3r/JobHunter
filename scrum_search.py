#!/usr/bin/env python3
"""
Scrum Master / Senior Scrum Master job hunt across niche industries.

Pulls live postings from Greenhouse / Lever / Ashby public APIs, filters to:
  - Strict title: "Scrum Master" or "Senior Scrum Master" only.
    Drops Agile Coach, RTE, Release Manager, Project Manager, Delivery Manager,
    Iteration Manager, TPM, Engineering Manager, Director, etc.
  - Fully remote, US-based (drops hybrid / non-US locations).
  - Posted within 168 hours (7 days).
  - Pay >= $100k. Postings with no disclosed comp are kept (flagged) for
    manual review.
  - JD must NOT mention federal work, security clearance, US-citizen
    requirement, or drug testing.
  - Curated non-mainstream company list across gambling, cannabis, fintech,
    medical / healthtech.

Usage:
  ./scrum_search.py                       # writes out/scrum_results_<date>.md
  ./scrum_search.py path/to/output.md     # custom output path
"""

from __future__ import annotations

import dataclasses
import html
import json
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

UA = "Mozilla/5.0 (jobhunt-scrum)"
TIMEOUT = 20
FRESH_HOURS = 360  # 15 days — scrum roles are rarer, so use a deeper window
PAY_FLOOR = 100_000

NOW = datetime.now(timezone.utc)
CUTOFF = NOW - timedelta(hours=FRESH_HOURS)

# ---------- targets: (industry, company, ats, slug-or-cfg) ----------
# Curated non-mainstream companies that hire Scrum Masters and use a
# Greenhouse / Lever / Ashby / Workday ATS. Slugs that 404 are reported,
# not fatal. Workday entries pass a dict with tenant/sub/site instead of
# a string slug.
TARGETS: list[tuple[str, str, str, object]] = [
    # ---- gambling / iGaming / DFS / prediction markets ----
    ("gambling",  "PrizePicks",              "greenhouse", "prizepicks"),
    ("gambling",  "Underdog Fantasy",        "greenhouse", "underdogfantasy"),
    ("gambling",  "Rush Street Interactive", "greenhouse", "rushstreetinteractive"),
    ("gambling",  "Genius Sports",           "greenhouse", "geniussports"),
    ("gambling",  "Kalshi",                  "greenhouse", "kalshi"),
    ("gambling",  "Polymarket",              "ashby",      "polymarket"),
    ("gambling",  "Sleeper",                 "ashby",      "sleeper"),
    ("gambling",  "Optimove",                "greenhouse", "optimove"),
    ("gambling",  "Aristocrat",              "workday",
        {"tenant": "aristocrat", "sub": "wd3", "site": "AristocratExternalCareersSite"}),

    # ---- cannabis ----
    # Note: many cannabis MSOs drug-test. The JD filter catches stated tests;
    # any survivor still warrants a manual policy check.
    ("cannabis",  "LeafLink",                "greenhouse", "leaflink"),
    ("cannabis",  "Flowhub",                 "ashby",      "flowhub"),
    ("cannabis",  "Cresco Labs",             "greenhouse", "crescolabs"),
    ("cannabis",  "Curaleaf",                "greenhouse", "curaleaf"),
    ("cannabis",  "Green Thumb Industries",  "greenhouse", "greenthumbindustries"),

    # ---- fintech (non-mainstream) ----
    ("fintech",   "Mercury",                 "greenhouse", "mercury"),
    ("fintech",   "Marqeta",                 "greenhouse", "marqeta"),
    ("fintech",   "Lithic",                  "greenhouse", "lithic"),
    ("fintech",   "Modern Treasury",         "ashby",      "moderntreasury"),
    ("fintech",   "Persona",                 "ashby",      "persona"),
    ("fintech",   "Riskified",               "greenhouse", "riskified"),
    ("fintech",   "Alloy",                   "greenhouse", "alloy"),
    ("fintech",   "Sardine",                 "ashby",      "sardine"),
    ("fintech",   "Tipalti",                 "greenhouse", "tipaltisolutions"),
    ("fintech",   "Pie Insurance",           "greenhouse", "pieinsurance"),
    ("fintech",   "Newfront",                "ashby",      "newfront"),
    ("fintech",   "Highnote",                "greenhouse", "highnote"),
    ("fintech",   "Method Financial",        "ashby",      "method"),
    ("fintech",   "Truework",                "greenhouse", "truework"),
    ("fintech",   "Sentilink",               "ashby",      "sentilink"),
    ("fintech",   "Rho",                     "ashby",      "rho"),
    ("fintech",   "Relay",                   "ashby",      "relayfi"),
    ("fintech",   "Found",                   "greenhouse", "found"),
    ("fintech",   "Public.com",              "greenhouse", "public"),
    ("fintech",   "Fiserv",                  "workday",
        {"tenant": "fiserv", "sub": "wd5", "site": "EXT"}),

    # ---- medical / healthtech (non-mainstream) ----
    ("medical",   "Maven Clinic",            "greenhouse", "maven"),
    ("medical",   "Cohere Health",           "greenhouse", "coherehealth"),
    ("medical",   "Komodo Health",           "greenhouse", "komodohealth"),
    ("medical",   "Headway",                 "greenhouse", "headway"),
    ("medical",   "Lyra Health",             "lever",      "lyrahealth"),
    ("medical",   "Sword Health",            "lever",      "swordhealth"),
    ("medical",   "Brightline",              "ashby",      "hellobrightline"),
    ("medical",   "Carbon Health",           "greenhouse", "carbon"),
    ("medical",   "Charlie Health",          "greenhouse", "charliehealth"),
    ("medical",   "Truepill",                "greenhouse", "truepill"),
    ("medical",   "Omada Health",            "greenhouse", "omadahealth"),
    ("medical",   "Vida Health",             "lever",      "vida"),
    ("medical",   "Modern Health",           "greenhouse", "modernhealth"),
    ("medical",   "Octave",                  "greenhouse", "octave"),
    ("medical",   "Tia",                     "greenhouse", "tia"),
    ("medical",   "Equip Health",            "ashby",      "equip"),
    ("medical",   "Galileo",                 "greenhouse", "galileo"),
    ("medical",   "Cityblock Health",        "ashby",      "cityblock"),
    ("medical",   "Strive Health",           "greenhouse", "strivehealth"),
    ("medical",   "Notable",                 "ashby",      "notable"),
    ("medical",   "Abridge",                 "ashby",      "abridge"),
    ("medical",   "Particle Health",         "greenhouse", "particlehealth"),
    ("medical",   "Suki AI",                 "greenhouse", "suki"),
    ("medical",   "Evolent Health",          "workday",
        {"tenant": "evolent", "sub": "wd1", "site": "External"}),

    # ---- gambling additions ----
    ("gambling",  "DraftKings",              "greenhouse", "draftkings"),
    ("gambling",  "Fliff",                   "greenhouse", "fliff"),
    ("gambling",  "Sportradar",              "greenhouse", "sportradar"),
    ("gambling",  "Hard Rock Digital",       "greenhouse", "hardrockdigital"),
    ("gambling",  "BetMGM",                  "greenhouse", "betmgm"),
    ("gambling",  "FanDuel",                 "greenhouse", "fanduel"),

    # ---- cannabis additions ----
    ("cannabis",  "Verano Holdings",         "greenhouse", "verano"),
    ("cannabis",  "Trulieve",                "greenhouse", "trulieve"),
    ("cannabis",  "Dutchie",                 "greenhouse", "dutchie"),
    ("cannabis",  "Weedmaps",                "greenhouse", "weedmaps"),
    ("cannabis",  "Jane Technologies",       "ashby",      "jane"),
    ("cannabis",  "Eaze",                    "greenhouse", "eaze"),

    # ---- fintech additions ----
    ("fintech",   "Bluevine",                "greenhouse", "bluevine"),
    ("fintech",   "Petal",                   "greenhouse", "petal"),
    ("fintech",   "Pagaya",                  "greenhouse", "pagaya"),
    ("fintech",   "Synctera",                "ashby",      "synctera"),
    ("fintech",   "Nova Credit",             "greenhouse", "novacredit"),
    ("fintech",   "Treasury Prime",          "greenhouse", "treasuryprime"),
    ("fintech",   "Esusu",                   "greenhouse", "esusu"),
    ("fintech",   "Cross River",             "greenhouse", "crossriverbank"),
    ("fintech",   "Bilt Rewards",            "greenhouse", "biltrewards"),
    ("fintech",   "Mission Lane",            "greenhouse", "missionlane"),
    ("fintech",   "Earnest",                 "greenhouse", "earnest"),
    ("fintech",   "Acorns",                  "ashby",      "acorns"),
    ("fintech",   "M1 Finance",              "greenhouse", "m1finance"),
    ("fintech",   "Betterment",              "greenhouse", "betterment"),
    ("fintech",   "Stash",                   "greenhouse", "stashinvest"),
    ("fintech",   "Funding Circle",          "ashby",      "fundingcircle"),

    # ---- medical / healthtech additions ----
    ("medical",   "Hims & Hers",             "greenhouse", "hims"),
    ("medical",   "Ro",                      "lever",      "ro"),
    ("medical",   "Talkspace",               "greenhouse", "talkspace"),
    ("medical",   "Spring Health",           "greenhouse", "springhealth"),
    ("medical",   "Hinge Health",            "ashby",      "hinge-health"),
    ("medical",   "Cedar",                   "ashby",      "cedar"),
    ("medical",   "Doximity",                "greenhouse", "doximity"),
    ("medical",   "Wheel",                   "ashby",      "wheel"),
    ("medical",   "Color Health",            "lever",      "color"),
    ("medical",   "SonderMind",              "ashby",      "sondermind"),
    ("medical",   "Hello Heart",             "greenhouse", "helloheart"),
    ("medical",   "Calibrate",               "greenhouse", "calibrate"),
    ("medical",   "Transcarent",             "greenhouse", "transcarent"),
    ("medical",   "Included Health",         "lever",      "includedhealth"),
    ("medical",   "Devoted Health",          "greenhouse", "devotedhealth"),
    ("medical",   "Bicycle Health",          "greenhouse", "bicyclehealth"),
    ("medical",   "Grow Therapy",            "greenhouse", "growtherapy"),
    ("medical",   "Rula",                    "ashby",      "rula"),
    ("medical",   "Tempus AI",               "workday",
        {"tenant": "tempus", "sub": "wd5", "site": "Tempus_Careers"}),

    # ---- insurance (non-mainstream) ----
    ("insurance", "Lemonade",                "ashby",      "lemonade"),
    ("insurance", "Hippo Insurance",         "greenhouse", "hippo"),
    ("insurance", "Root Insurance",          "greenhouse", "root"),
    ("insurance", "Next Insurance",          "greenhouse", "nextinsurance"),
    ("insurance", "Coterie Insurance",       "greenhouse", "coterieinsurance"),
    ("insurance", "Embroker",                "greenhouse", "embroker"),
    ("insurance", "Kin Insurance",           "ashby",      "kin"),
    ("insurance", "Bestow",                  "ashby",      "bestow"),
    ("insurance", "Ethos",                   "greenhouse", "ethoslife"),
    ("insurance", "Openly",                  "greenhouse", "openly"),

    # ---- climate / energy ----
    ("climate",   "Watershed",               "greenhouse", "watershed"),
    ("climate",   "Arcadia",                 "lever",      "arcadia"),
    ("climate",   "Sunrun",                  "workday",
        {"tenant": "sunrun", "sub": "wd5", "site": "Sunrun_Careers"}),
    ("climate",   "Form Energy",             "ashby",      "formenergy"),
    ("climate",   "Crusoe Energy",           "ashby",      "crusoe"),

    # ---- legal tech ----
    ("legaltech", "Ironclad",                "ashby",      "ironcladhq"),
    ("legaltech", "Everlaw",                 "greenhouse", "everlaw"),
    ("legaltech", "Disco",                   "greenhouse", "disco"),

    # ---- more non-mainstream boards ----
    ("legaltech", "Clio",                    "greenhouse", "clio"),
    ("legaltech", "LegalZoom",               "greenhouse", "legalzoom"),
    ("medical",   "Forward",                 "greenhouse", "forward"),
    ("medical",   "BetterHelp",              "greenhouse", "betterhelp"),
    ("medical",   "Carrum Health",           "greenhouse", "carrumhealth"),
    ("medical",   "Cityblock Health",        "ashby",      "cityblock"),
    ("medical",   "Found Health",            "greenhouse", "joinfound"),
    ("medical",   "Memora Health",           "ashby",      "memora"),
    ("fintech",   "Bench",                   "greenhouse", "bench"),
    ("fintech",   "Pilot",                   "greenhouse", "pilotcom"),
    ("fintech",   "ZenBusiness",             "greenhouse", "zenbusiness"),
    ("insurance", "Sure",                    "lever",      "sure"),
    ("insurance", "Branch Insurance",        "greenhouse", "branch"),
    ("climate",   "Pivot Bio",               "greenhouse", "pivotbio"),
    ("climate",   "Twelve",                  "ashby",      "twelve"),
    ("climate",   "Helion Energy",           "ashby",      "helion"),

    # ---- expanded company list ----
    ("cannabis",   "Canopy Growth",            "ashby",       "canopy"),
    ("cannabis",   "Ascend Wellness",          "greenhouse",  "ascend"),
    ("fintech",    "Plaid",                    "lever",       "plaid"),
    ("fintech",    "Affirm",                   "greenhouse",  "affirm"),
    ("fintech",    "Brex",                     "greenhouse",  "brex"),
    ("fintech",    "Ramp",                     "ashby",       "ramp"),
    ("fintech",    "Carta",                    "greenhouse",  "carta"),
    ("fintech",    "Chime",                    "greenhouse",  "chime"),
    ("fintech",    "Toast",                    "greenhouse",  "toast"),
    ("fintech",    "Greenlight",               "lever",       "greenlight"),
    ("fintech",    "Wealthfront",              "lever",       "wealthfront"),
    ("fintech",    "Dave",                     "ashby",       "dave"),
    ("fintech",    "SoFi",                     "greenhouse",  "sofi"),
    ("fintech",    "Better.com",               "lever",       "better"),
    ("medical",    "Talkiatry",                "lever",       "talkiatry"),
    ("medical",    "Two Chairs",               "greenhouse",  "twochairs"),
    ("medical",    "Cerebral",                 "greenhouse",  "cerebral"),
    ("medical",    "Aledade",                  "lever",       "aledade"),
    ("medical",    "Pearl Health",             "ashby",       "pearlhealth"),
    ("medical",    "Nourish",                  "greenhouse",  "usenourish"),
    ("medical",    "Sesame Care",              "lever",       "sesame"),
    ("insurance",  "Coalition",                "greenhouse",  "coalition"),
    ("insurance",  "At-Bay",                   "greenhouse",  "atbay"),
    ("insurance",  "Insurify",                 "greenhouse",  "insurify"),
    ("insurance",  "Ladder",                   "ashby",       "ladder"),
    ("insurance",  "Cowbell Cyber",            "greenhouse",  "cowbellcyber"),
    ("climate",    "Pachama",                  "lever",       "pachama"),
    ("climate",    "Patch",                    "greenhouse",  "patch"),
    ("climate",    "Generate Capital",         "ashby",       "generate"),
    ("legaltech",  "Relativity",               "greenhouse",  "relativity"),
    ("legaltech",  "Onit",                     "lever",       "onit"),
    ("legaltech",  "MyCase",                   "greenhouse",  "mycase"),
]

# ---------- title rules ----------

# Match scrum master / senior scrum master at title start. Allows trailing
# qualifiers ("II", "(Remote)", ", Platform", etc.) but the head MUST be
# Scrum Master.
TITLE_KEEP_RE = re.compile(
    r"^\s*(?:senior\s+|sr\.?\s+|sr\s+)?scrum\s+master\b",
    re.IGNORECASE,
)

# If any of these appear anywhere in the title, drop. Catches the
# adjacent roles that are not actually Scrum Master jobs.
TITLE_DROP_RE = re.compile(
    r"\b("
    r"agile\s+coach|"
    r"agile\s+lead|"
    r"release\s+train|\brte\b|"
    r"release\s+manager|"
    r"delivery\s+manager|delivery\s+lead|delivery\s+head|"
    r"project\s+manager|technical\s+project\s+manager|"
    r"\btpm\b|technical\s+program\s+manager|program\s+manager|"
    r"iteration\s+manager|"
    r"engineering\s+manager|product\s+manager|"
    r"scrum\s+coach|scrum\s+lead|"
    r"staff|principal|director|head\s+of|chief|"
    r"\bvp\b|vice\s+president|"
    r"intern|internship|co-?op"
    r")\b",
    re.IGNORECASE,
)

# ---------- location rules ----------

NON_US_TOKENS = re.compile(
    r"\b(canada|toronto|vancouver|montreal|ottawa|calgary|edmonton|quebec|"
    r"manitoba|alberta|saskatchewan|ontario|"
    r"united kingdom|\buk\b|england|london|"
    r"ireland|dublin|germany|berlin|munich|france|paris|"
    r"spain|madrid|barcelona|portugal|lisbon|"
    r"netherlands|amsterdam|sweden|stockholm|denmark|copenhagen|"
    r"norway|oslo|finland|helsinki|poland|warsaw|romania|bucharest|"
    r"estonia|tallinn|israel|tel aviv|switzerland|zurich|"
    r"australia|sydney|melbourne|new zealand|auckland|"
    r"singapore|japan|tokyo|india|bangalore|bengaluru|mumbai|"
    r"philippines|manila|mexico|brazil|argentina|colombia|"
    r"emea|apac|latam)\b",
    re.IGNORECASE,
)

US_REMOTE_RE = re.compile(
    r"(remote\s*[-,(]?\s*(us|usa|united\s+states)|"
    r"(us|usa|united\s+states)\s*[-,(]?\s*remote|"
    r"\bus[\s\-]remote\b|\bremote[\s\-]us\b|"
    r"anywhere\s+in\s+the\s+(us|united\s+states)|"
    r"remote\s+anywhere\s+in\s+the)",
    re.IGNORECASE,
)

US_HINT_RE = re.compile(
    r"\b(united\s+states|usa|u\.s\.|us\b|us\s+only|us-only)\b",
    re.IGNORECASE,
)

REMOTE_TOKEN_RE = re.compile(r"\bremote\b|\bdistributed\b|\banywhere\b", re.IGNORECASE)
HYBRID_RE = re.compile(
    r"\bhybrid\b|\bin-?office\b|\bonsite\b|\bon-site\b|\bin-person\b|"
    r"\bcommuting\s+distance\b",
    re.IGNORECASE,
)

# ---------- JD content rules ----------

FEDERAL_RE = re.compile(
    r"\bfedramp\b|\bgovcloud\b|\bgov\s+cloud\b|"
    r"\bdod\b|department\s+of\s+defense|"
    r"federal\s+(contract|client|customer|agency|government)|"
    r"\bus\s+citizen(ship)?\b|must\s+be\s+(a\s+)?us\s+citizen|"
    r"\bsecurity\s+clearance\b|public\s+trust|"
    r"\bsecret\s+clearance\b|top\s+secret|"
    r"\bts/sci\b|cleared\s+(personnel|facility)|polygraph",
    re.IGNORECASE,
)

# Match stated drug TESTING (not boilerplate "drug-free workplace" language,
# which doesn't always mean a test).
DRUG_TEST_RE = re.compile(
    r"\bdrug\s+(test|testing|screen|screening)\b|"
    r"\bpre-?employment\s+(drug|substance)\b|"
    r"\bsubstance\s+(test|testing|screen|screening|abuse\s+test)\b|"
    r"\bpass(es|ing)?\s+a\s+drug\b|"
    r"\bdrug\s+and\s+alcohol\s+(test|screen)",
    re.IGNORECASE,
)

# ---------- compensation parsing ----------

# Match $-prefixed salary numbers. Two forms:
#   $110,000  /  $110.000   /   $ 110,000
#   $110k     /  $ 110k
COMP_RE = re.compile(
    r"\$\s*(\d{2,3})[,.](\d{3})\b|\$\s*(\d{2,3})k\b",
    re.IGNORECASE,
)

def parse_pay_max_from_jd(text: str) -> int | None:
    """Highest $-anchored salary number in the JD, in USD."""
    if not text:
        return None
    nums: list[int] = []
    for m in COMP_RE.finditer(text):
        if m.group(1) and m.group(2):
            try:
                v = int(m.group(1) + m.group(2))
            except ValueError:
                continue
        elif m.group(3):
            try:
                v = int(m.group(3)) * 1000
            except ValueError:
                continue
        else:
            continue
        if 30_000 <= v <= 1_000_000:
            nums.append(v)
    return max(nums) if nums else None

def parse_pay_max_from_struct(text: str) -> int | None:
    """Highest salary-shaped number in a structured comp string like
    'USD 110,000-130,000' (no $ required)."""
    if not text:
        return None
    nums: list[int] = []
    for m in re.finditer(r"(\d{2,3})[,.](\d{3})\b|(\d{5,6})\b", text):
        if m.group(1) and m.group(2):
            try:
                v = int(m.group(1) + m.group(2))
            except ValueError:
                continue
        elif m.group(3):
            try:
                v = int(m.group(3))
            except ValueError:
                continue
        else:
            continue
        if 30_000 <= v <= 1_000_000:
            nums.append(v)
    return max(nums) if nums else None

# ---------- HTTP ----------

def _get(url: str, *, method: str = "GET", body: bytes | None = None,
         headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, method=method, data=body)
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()

def _strip_html(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()

def _parse_iso(v) -> datetime | None:
    if not v or not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d

# ---------- data model ----------

@dataclasses.dataclass
class Job:
    industry: str
    company: str
    title: str
    location: str
    url: str
    posted: datetime | None
    comp_text: str
    pay_max: int | None
    description: str
    source: str
    flags: list[str] = dataclasses.field(default_factory=list)

# ---------- fetchers ----------

def fetch_greenhouse(industry: str, company: str, slug: str) -> list[Job]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    data = json.loads(_get(url))
    jobs: list[Job] = []
    for j in data.get("jobs") or []:
        title = j.get("title") or ""
        loc = (j.get("location") or {}).get("name") or ""
        link = j.get("absolute_url") or ""
        content = _strip_html(j.get("content") or "")
        posted = _parse_iso(j.get("updated_at")) or _parse_iso(j.get("first_published"))
        comp_text = ""
        for r in j.get("pay_input_ranges") or []:
            mn, mx = r.get("min_cents"), r.get("max_cents")
            cur = r.get("currency_type") or "USD"
            if mn and mx:
                comp_text = f"{cur} {int(mn)//100:,}-{int(mx)//100:,}"
                break
        pay_max = (parse_pay_max_from_struct(comp_text)
                   if comp_text else parse_pay_max_from_jd(content))
        jobs.append(Job(industry, company, title, loc, link, posted,
                        comp_text, pay_max, content, f"greenhouse:{slug}"))
    return jobs

def fetch_lever(industry: str, company: str, slug: str) -> list[Job]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    data = json.loads(_get(url)) or []
    jobs: list[Job] = []
    for j in data:
        title = j.get("text") or ""
        loc = ((j.get("categories") or {}).get("location")) or ""
        link = j.get("hostedUrl") or ""
        content = _strip_html(j.get("descriptionPlain") or j.get("description") or "")
        posted = None
        ts = j.get("createdAt")
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                posted = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
            except (ValueError, OSError):
                pass
        comp_text = ""
        salary = j.get("salaryRange") or {}
        if salary.get("min") and salary.get("max"):
            comp_text = f"{salary.get('currency','USD')} {int(salary['min']):,}-{int(salary['max']):,}"
        pay_max = (parse_pay_max_from_struct(comp_text)
                   if comp_text else parse_pay_max_from_jd(content))
        jobs.append(Job(industry, company, title, loc, link, posted,
                        comp_text, pay_max, content, f"lever:{slug}"))
    return jobs

def fetch_ashby(industry: str, company: str, slug: str) -> list[Job]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    data = json.loads(_get(url))
    jobs: list[Job] = []
    for j in data.get("jobs") or []:
        title = j.get("title") or ""
        loc = j.get("location") or ""
        link = j.get("jobUrl") or ""
        content = _strip_html(j.get("descriptionHtml") or j.get("descriptionPlain") or "")
        posted = _parse_iso(j.get("publishedDate")) or _parse_iso(j.get("updatedAt"))
        comp_text = ""
        comp_obj = j.get("compensation") or {}
        for tier in comp_obj.get("compensationTierSummary") or []:
            if tier:
                comp_text = tier
                break
        if not comp_text:
            for s in comp_obj.get("summaryComponents") or []:
                mn = s.get("minValue")
                mx = s.get("maxValue")
                cur = s.get("currencyCode", "USD")
                if mn and mx:
                    comp_text = f"{cur} {int(mn):,}-{int(mx):,}"
                    break
        pay_max = (parse_pay_max_from_struct(comp_text)
                   if comp_text else parse_pay_max_from_jd(content))
        jobs.append(Job(industry, company, title, loc, link, posted,
                        comp_text, pay_max, content, f"ashby:{slug}"))
    return jobs

def _parse_workday_date(info: dict) -> datetime | None:
    for k in ("startDate", "createdAt", "endDate", "postedOnDate"):
        d = _parse_iso(info.get(k))
        if d:
            return d
    s = (info.get("postedOn") or "").lower().strip()
    if not s:
        return None
    if "today" in s:
        return NOW
    if "yesterday" in s:
        return NOW - timedelta(days=1)
    m = re.search(r"posted\s+(\d+)\+?\s+days?\s+ago", s)
    if m:
        try:
            return NOW - timedelta(days=int(m.group(1)))
        except ValueError:
            return None
    return None

def fetch_workday(industry: str, company: str, cfg: dict) -> list[Job]:
    """Workday: paginated POST list, then per-match detail fetch.
    Title-filters on the cheap list response so we don't fetch detail
    for every posting (boards can have 500+ jobs)."""
    tenant = cfg["tenant"]
    sub = cfg["sub"]
    site = cfg["site"]
    list_url = f"https://{tenant}.{sub}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"

    candidates: list[tuple[str, str, str]] = []
    offset = 0
    while True:
        body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": offset}).encode()
        try:
            data = json.loads(_get(list_url, method="POST", body=body,
                                   headers={"Content-Type": "application/json"}))
        except Exception:
            break
        postings = data.get("jobPostings") or []
        if not postings:
            break
        for j in postings:
            title = j.get("title") or ""
            if title_matches(title):
                candidates.append((
                    title,
                    j.get("locationsText") or "",
                    j.get("externalPath") or "",
                ))
        total = data.get("total", 0)
        offset += 20
        if offset >= total:
            break
        if offset >= 2000:  # safety cap
            break

    jobs: list[Job] = []
    for title, loc, path in candidates:
        if not path:
            continue
        detail_url = f"https://{tenant}.{sub}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"
        try:
            d = json.loads(_get(detail_url, headers={"Content-Type": "application/json"}))
        except Exception:
            continue
        info = d.get("jobPostingInfo") or {}
        content = _strip_html(info.get("jobDescription") or "")
        posted = _parse_workday_date(info)
        comp_text = info.get("payRangeFromDescription") or ""
        pay_max = (parse_pay_max_from_struct(comp_text) if comp_text
                   else parse_pay_max_from_jd(content))
        public = f"https://{tenant}.{sub}.myworkdayjobs.com/en-US/{site}{path}"
        jobs.append(Job(industry, company, title, loc, public, posted,
                        comp_text, pay_max, content,
                        f"workday:{tenant}/{site}"))
    return jobs

FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever":      fetch_lever,
    "ashby":      fetch_ashby,
    "workday":    fetch_workday,
}

# ---------- filtering ----------

def title_matches(title: str) -> bool:
    if not TITLE_KEEP_RE.search(title):
        return False
    if TITLE_DROP_RE.search(title):
        return False
    return True

def location_ok(loc: str, content: str) -> tuple[bool, str]:
    L = loc.lower()
    C = content[:3000].lower()

    has_us = bool(US_HINT_RE.search(L))

    # Hard exclude: foreign markers in location, unless US is also called out.
    nm = NON_US_TOKENS.search(L)
    if nm and not has_us:
        return False, f"non-US: {nm.group(0)}"

    # Hard exclude: hybrid / onsite in location field.
    if HYBRID_RE.search(L):
        return False, "hybrid/onsite"

    # Positive: explicit US-remote phrasing.
    if US_REMOTE_RE.search(L):
        return True, "us-remote-explicit"

    # "Remote" alone: accept only if US signal is in content.
    if REMOTE_TOKEN_RE.search(L):
        if has_us or US_HINT_RE.search(C):
            if HYBRID_RE.search(C[:1500]):
                return False, "content says hybrid"
            return True, "remote+us-content"
        return True, "remote-unspecified"

    return False, "in-office location"

def is_fresh(posted: datetime | None) -> bool:
    if posted is None:
        return False
    return posted >= CUTOFF

def jd_drop_reason(content: str) -> str:
    m = FEDERAL_RE.search(content)
    if m:
        return f"federal: {m.group(0).strip()[:40]}"
    m = DRUG_TEST_RE.search(content)
    if m:
        return f"drug-test: {m.group(0).strip()[:40]}"
    return ""

def pay_ok(pay_max: int | None) -> bool:
    if pay_max is None:
        return True  # undisclosed -> keep, will be flagged in output
    return pay_max >= PAY_FLOOR

# ---------- main ----------

def fetch_one(industry: str, company: str, ats: str, slug: str):
    fn = FETCHERS.get(ats)
    if not fn:
        return company, ats, slug, [], f"unknown ATS: {ats}"
    try:
        return company, ats, slug, fn(industry, company, slug), ""
    except urllib.error.HTTPError as e:
        return company, ats, slug, [], f"HTTP {e.code}"
    except Exception as e:
        return company, ats, slug, [], f"{type(e).__name__}: {e}"

def run(out_path: Path) -> None:
    results: list[Job] = []
    skipped_boards: list[str] = []
    drop_counts = {"title": 0, "stale": 0, "location": 0, "jd": 0, "pay": 0}

    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(fetch_one, ind, co, ats, slug)
                for ind, co, ats, slug in TARGETS]
        for f in as_completed(futs):
            company, ats, slug, jobs, err = f.result()
            if err:
                skipped_boards.append(f"{ats}:{slug}  {company}  ({err})")
                continue
            for j in jobs:
                if not title_matches(j.title):
                    drop_counts["title"] += 1
                    continue
                if not is_fresh(j.posted):
                    drop_counts["stale"] += 1
                    continue
                ok, lreason = location_ok(j.location, j.description)
                if not ok:
                    drop_counts["location"] += 1
                    continue
                if lreason in ("remote-unspecified",):
                    j.flags.append("verify-US")
                drop = jd_drop_reason(j.description)
                if drop:
                    drop_counts["jd"] += 1
                    continue
                if not pay_ok(j.pay_max):
                    drop_counts["pay"] += 1
                    continue
                if j.pay_max is None:
                    j.flags.append("comp-undisclosed")
                results.append(j)

    results.sort(key=lambda r: (
        r.industry,
        -(r.posted.timestamp() if r.posted else 0),
        r.company,
    ))

    write_md(results, skipped_boards, drop_counts, out_path)

def write_md(results: list[Job], skipped_boards: list[str],
             drops: dict, path: Path) -> None:
    lines: list[str] = []
    lines.append(f"# Scrum Master / Senior Scrum Master")
    lines.append(f"_{NOW.strftime('%Y-%m-%d %H:%M UTC')}_")
    lines.append("")
    lines.append(
        f"**Filters:** posted within {FRESH_HOURS}h · US-remote · "
        f"pay ≥ ${PAY_FLOOR:,} (or undisclosed) · "
        f"no federal / clearance / drug test · strict title."
    )
    lines.append("")
    n_co = len({r.company for r in results})
    lines.append(f"**{len(results)} matches** across {n_co} companies.")
    lines.append("")
    lines.append(
        f"_Filtered out — title:{drops['title']} stale:{drops['stale']} "
        f"location:{drops['location']} jd:{drops['jd']} pay:{drops['pay']}._"
    )
    lines.append(f"_Boards failed: {len(skipped_boards)}._")
    lines.append("")

    if not results:
        lines.append("_No matches in the last 96 hours._")
    else:
        current = None
        for r in results:
            if r.industry != current:
                lines.append("")
                lines.append(f"## {r.industry.upper()}")
                lines.append("")
                current = r.industry
            posted_str = r.posted.strftime("%Y-%m-%d") if r.posted else "?"
            if r.comp_text:
                comp_str = r.comp_text
            elif r.pay_max:
                comp_str = f"~${r.pay_max:,} (parsed from JD)"
            else:
                comp_str = "undisclosed"
            flags = (" [" + ", ".join(r.flags) + "]") if r.flags else ""
            lines.append(f"- **{r.title}** — {r.company} _(posted {posted_str})_{flags}")
            lines.append(f"  - Location: {r.location or '—'}")
            lines.append(f"  - Comp: {comp_str}")
            lines.append(f"  - {r.url}")

    if skipped_boards:
        lines.append("")
        lines.append("---")
        lines.append("")
        lines.append("### Boards that failed")
        for s in sorted(skipped_boards):
            lines.append(f"- {s}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {len(results)} matches to {path}")
    print(f"  drops: {drops}")
    print(f"  failed boards: {len(skipped_boards)}")

if __name__ == "__main__":
    if len(sys.argv) > 1:
        out = Path(sys.argv[1])
    else:
        out = Path(__file__).parent / "out" / f"scrum_results_{NOW.strftime('%Y%m%d')}.md"
    run(out)
