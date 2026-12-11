#!/usr/bin/env python3
"""
Pull live security-engineering job listings from public ATS endpoints, filter to
remote-US / mid-or-senior IC / non-federal, and emit a ranked CSV + markdown.

Endpoints used (all public, no auth):
  - Greenhouse:  https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true
  - Lever:       https://api.lever.co/v0/postings/{slug}?mode=json
  - Ashby:       https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true
  - Workday:     POST https://{tenant}.{sub}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs

Every fetcher tolerates network errors; one bad slug never breaks the run.
"""

from __future__ import annotations

import csv
import dataclasses
import html
import json
import re
import sys
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

UA = "Mozilla/5.0 (jobhunt-recon)"
TIMEOUT = 20

# ---------- resume profile ----------
# EDIT THIS. Your skills, rated against what job descriptions ask for.
# Each requirement bullet in a JD is tagged (see REQUIREMENT_PATTERNS below) and
# looked up here to compute "coverage" and the APPLY / REACH / STRETCH tiers.
#
# Statuses:
#   "have"       - on your resume, you can back it up in an interview
#   "partial"    - some real exposure, not a strength
#   "bridgeable" - not on your resume yet, but you could learn it fast and
#                  credibly claim it; makes a role eligible for the REACH tier
#   "miss"       - a genuine gap (treated as a blocker)
# Any tag not listed here counts as "miss".
#
# The values below are a FICTIONAL example (a junior security engineer with a
# few years of general IT/dev experience). Replace every value with your own.
RESUME_PROFILE = {
    # languages
    "python": "have", "sql": "partial", "javascript": "partial",
    "typescript": "miss", "objective_c": "miss", "html_css": "partial",
    "go": "miss", "java": "miss", "ruby": "miss", "rust": "miss",
    "c_cpp": "miss", "kotlin": "miss", "swift": "miss",
    # security domains
    "incident_response": "partial",
    "phishing_ir": "partial",
    "email_auth": "partial",           # SPF / DKIM / DMARC
    "endpoint_encryption": "partial",
    "endpoint_macos": "miss",
    "endpoint_windows": "partial",
    "endpoint_linux": "have",
    "os_internals_hardening": "miss",
    "bug_bounty": "miss",
    "vuln_recon": "partial",           # offensive vuln finding / recon
    "vuln_mgmt_program": "partial",    # running a scanning / remediation program
    "penetration_testing": "partial",
    "ad_internal_pentest": "miss",     # internal Active Directory / lateral movement
    "build_security_tooling_at_scale": "miss",
    "code_authoring_heavy": "partial", # software-engineering-core security roles
    "deep_appsec_expertise": "miss",
    "mentor_junior_engineers": "miss",
    "lead_security_initiatives": "miss",
    "burp_suite": "partial",
    "nmap": "have",
    "kali_linux": "have",
    "report_writing": "have",
    "tryhackme": "have",
    "overthewire": "partial",
    "ctf": "partial",
    "oscp_cert": "miss",               # or any named offensive cert
    "owasp_top10": "have",
    "appsec_code_review": "partial",
    "threat_modeling": "partial",
    "siem_authoring": "bridgeable",    # writing SIEM queries / rules
    "detection_engineering": "bridgeable",
    "service_hardening": "partial",
    "operate_prod_at_scale": "miss",
    "blockchain": "miss",
    "smart_contract": "miss",
    "mobile_security_pro": "miss",
    "iam_idp": "partial",
    "three_four_yrs_secops": "miss",   # 3-4 years of focused security work
    "kubernetes": "miss",
    "docker": "partial",
    "aws_security_build": "bridgeable",
    "gcp_security_build": "miss",
    "security_clearance": "miss",
    # engineering / automation
    "rest_api": "have",
    "automation_pipelines": "partial",
    "github_actions": "partial",
    "ci_cd": "partial",
    "monitoring_alerting": "partial",
    "scripting": "have",
    "soar": "miss",
    "git": "have",
    # process / cross-functional
    "sops_documentation": "have",
    "training_delivery": "partial",
    "scrum_agile": "partial",
    "cross_functional_lead": "partial",
    "ai_assisted_dev": "have",
    # "5+ years of security OR software engineering" style requirements
    "five_plus_yrs_eng_or_security": "miss",
    "infra_as_code": "bridgeable",     # Terraform / policy as code
    # education / signals
    "bachelors": "have",
    "veteran": "miss",
    "sec_plus": "have",
    "tryhackme_pentester": "miss",
    "five_plus_yrs_eng": "miss",       # 5+ years total engineering
    "five_plus_yrs_secops": "miss",    # 5+ years focused security

    # ---------- implementation / workflow automation tracks ----------
    "saas_implementation_yrs": "miss",
    "customer_facing_technical": "partial",
    "data_migration": "partial",
    "json_yaml_config": "have",
    "networking_fundamentals": "have",
    "power_automate": "miss",
    "workato": "miss",
    "zapier": "miss",
    "n8n": "miss",
    "tines": "miss",
    "rpa_uipath": "miss",
    "high_concurrency_project_juggle": "partial",
    "saas_tool_admin": "partial",
    "salesforce_admin": "miss",
}

# Each pattern is checked against a single requirement bullet (case-insensitive).
# First match wins; order most-specific first.
REQUIREMENT_PATTERNS = [
    # OR-clauses ("5+ yrs security OR software engineering"). Lets you rate the combined
    # requirement separately from the strict focused-security one.
    # Match BEFORE the strict secops pattern.
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\b.{0,80}\bor\s+(security[- ]related|application security|app security|product security|software engineering|security related)\b", "five_plus_yrs_eng_or_security"),
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\b.{0,80}\b(software engineering|engineering experience).{0,80}\bor\s+(application security|product security|app security|security)\b", "five_plus_yrs_eng_or_security"),

    # strict years-of-security floor (must catch "X+ years of experience in product security",
    # "X+ years experience in application security", "X years AppSec", etc.)
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\b.{0,60}\b(application security|product security|appsec|prodsec|detection engineering|security engineering|security operations|infosec|information security|offensive security|secops|corporate security)\b", "five_plus_yrs_secops"),
    (r"\b(?:3|4)\s*\+?\s*years?\b.{0,60}\b(application security|product security|appsec|prodsec|detection engineering|security engineering|security operations|infosec|information security|offensive security|secops|corporate security)\b", "three_four_yrs_secops"),
    # generic "5+ years software engineering" (rate it in RESUME_PROFILE["five_plus_yrs_eng"])
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\b.{0,40}\b(software engineering|engineering experience|technical experience|professional experience|software development|building production|developer-?facing)\b", "five_plus_yrs_eng"),

    # infrastructure-as-code / policy-as-code
    (r"\b(infrastructure[- ]as[- ]code|terraform|policy[- ]as[- ]code|open policy agent|opa)\b", "infra_as_code"),

    # Writing-heavy / software-engineering-core demands (NOT review, which is reading).
    # Tagged separately so that if writing code day-to-day isn't your strength, you can
    # rate code_authoring_heavy as a gap and code-authoring roles (AppSec SWE, product
    # security, security SWE, tooling) stop ranking as top matches. Ordered before the
    # language patterns.
    (r"\bwrit(?:e|ing)\s+(?:production\s+|secure\s+)?code\b|\bship(?:ping)?\s+(?:production\s+)?code\b|\bstrong\s+(?:coding|programming|software (?:engineering|development))\s+(?:skills|experience|background|ability|fundamentals)\b|\bhands-?on\s+(?:coding|programming|software development)\b|\b(?:develop|build)\s+(?:and\s+maintain\s+)?(?:security\s+)?(?:software|services|products|platforms|features)\b|\bsoftware engineer(?:ing)?\s+(?:experience|background|role|fundamentals|skills)\b|\bproficien\w*\s+(?:in|with)\s+software development\b|\bproduction-?level code\b|\bcontribut\w+\b.{0,25}\bcode\b|\bwrite and maintain\b.{0,40}\brules?\b|\bdevelop\w*\s+(?:internal\s+)?(?:libraries|frameworks)\b", "code_authoring_heavy"),

    # languages
    (r"\bpython\b", "python"),
    (r"\bgo(?:lang)?\b", "go"),
    (r"\bruby(?: on rails)?\b", "ruby"),
    (r"\brust\b", "rust"),
    (r"\bjava\b(?!script)", "java"),
    (r"\btypescript\b", "typescript"),
    (r"\bjavascript\b", "javascript"),
    (r"\bsql\b", "sql"),

    # cloud / infra
    (r"\bkubernetes\b|\bk8s\b", "kubernetes"),
    (r"\bdocker\b|\bcontainer", "docker"),
    (r"\baws\b", "aws_security_build"),
    (r"\bgcp\b|\bgoogle cloud\b", "gcp_security_build"),
    (r"\bci/?cd\b|\bcontinuous (integration|delivery)\b", "ci_cd"),
    (r"\bgithub actions\b", "github_actions"),

    # core security-eng phrases that used to fall to "unmatched" and inflate scores.
    # service/system hardening
    (r"\b(service|system|host|server|os|endpoint|infrastructure|security)\s+hardening\b|\bharden(?:ing)?\s+(?:systems|services|hosts|servers|infrastructure|production)\b", "service_hardening"),
    # operating production services at scale — genuine experience blocker
    (r"\boperat(?:e|ing)\b.{0,40}\bproduction\b.{0,20}\b(?:services|systems|infrastructure)\b|\bbuild(?:ing)?\s+and\s+operat(?:e|ing)\b.{0,40}\bproduction\b|\bproduction (?:services|systems)\b.{0,15}\bat scale\b", "operate_prod_at_scale"),
    # access management / identity governance → bridgeable IAM
    (r"\baccess management\b|\bidentity (?:and|&) access\b|\bprivileged access\b|\bleast privilege\b|\brbac\b|\babac\b", "iam_idp"),
    # generic cloud security (no provider token) → bridgeable, #1 proof target
    (r"\bcloud security\b|\bsecuring (?:aws|gcp|azure|the cloud|cloud)\b|\bcloud[- ]native security\b|\bcloud infrastructure\b", "aws_security_build"),

    # endpoints — check OR-clauses FIRST so a "Linux/UNIX, macOS or Windows" bullet
    # maps to endpoint_windows (have) instead of endpoint_macos (miss)
    (r"\b(linux|unix)[/, ].*\b(macos|mac os)\b.*\bwindows\b", "endpoint_windows"),
    (r"\b(linux|unix).*\b(or|/)\s*windows\b", "endpoint_linux"),
    (r"\bmacos\b|\bmac os\b|\bjamf\b|\bmosyle\b|\bkandji\b", "endpoint_macos"),
    (r"\bwindows\b.*(security|hardening|endpoint)", "endpoint_windows"),
    (r"\blinux\b.*(security|hardening)", "endpoint_linux"),
    (r"\bbitlocker\b|\bdisk encryption\b|\bfde\b|\bfull[- ]disk encryption\b", "endpoint_encryption"),

    # security domain skills
    # AD / internal-network pentest — a DISTINCT skill from web/bug-bounty testing
    # (internal AD engagements: lateral movement, privesc, Kerberos). Tagged on its own
    # so it isn't classified "unknown" and silently excluded from coverage (inflating %).
    (r"\bactive directory\b|\bkerberos\b|\bmimikatz\b|\bbloodhound\b|\bntlm\b|\bdomain (controller|admin|administrator)\b|\binternal network (penetration|pentest|assessment|testing)\b|\blateral movement\b", "ad_internal_pentest"),
    # Running / supervising engagements = mid+ seniority -> lead_security_initiatives.
    (r"\bcomfort directing\b|\b(directing|supervising|overseeing|mentoring)\s+(and\s+\w+\s+)?(engagements?|assessments?|pentests?|penetration tests?|junior|testers?|consultants?|a team)\b|\blead(?:ing)?\s+(?:security\s+)?(?:engagements?|assessments?|pentests?)\b", "lead_security_initiatives"),
    (r"\bbug bounty\b|\bvulnerability disclosure\b", "bug_bounty"),
    (r"\bpenetration testing\b|\bpentest|\bred team|\boffensive security\b|\bweb app(?:lication)? pentest|\bnetwork pentest", "penetration_testing"),
    (r"\bvulnerability detection\b|\bvulnerability research\b|\bproof[- ]of[- ]concepts?\b|\bpoc development\b", "penetration_testing"),
    (r"\bsast\b|\bdast\b|\bsca\b|\bsoftware composition analysis\b|\bsource code analysis\b|\bstatic application security testing\b|\bdynamic application security testing\b", "appsec_code_review"),
    (r"\badvisory database\b|\badvisory content\b|\bsupply chain (security|ecosystem)\b", "vuln_recon"),
    (r"\broot cause analysis\b|\brca\b", "report_writing"),
    (r"\bburp\s*suite\b|\bburp\b", "burp_suite"),
    (r"\bnmap\b", "nmap"),
    (r"\bkali\s*linux\b", "kali_linux"),
    (r"\bowasp(\s+top\s*10)?\b", "owasp_top10"),
    (r"\boscp\b|\bgpen\b|\bgwapt\b|\boswe\b|\boswa\b|\bcrtp\b|\bcrto\b", "oscp_cert"),
    (r"\btryhackme\b", "tryhackme"),
    (r"\bover\s*the\s*wire\b|\bovertheware\b", "overthewire"),
    (r"\bctf\b|\bcapture[- ]the[- ]flag\b", "ctf"),
    (r"\bvulnerability research\b|\bsecurity research\b", "penetration_testing"),
    (r"\bwriting\s+(pentest|penetration test|technical|security)\s+reports?\b|\breport writing\b", "report_writing"),
    (r"\bsecure code review\b|\bcode review\b", "appsec_code_review"),
    (r"\bthreat model", "threat_modeling"),
    (r"\bsiem\b|\bsplunk\b|\bsentinel\b|\byara-l\b|\bchronicle\b", "siem_authoring"),
    (r"\bdetection engineering\b|\bwrite detection rules\b", "detection_engineering"),
    # Defensive VM-program / scanning asks — checked AFTER threat-model/siem/detection
    # so a multi-ask bullet is tagged by its harder requirement, not this token.
    # Maps to partial (adjacency), NOT vuln_recon (offensive HAVE).
    (r"\bvulnerability management\b|\bvuln(?:erability)? scanning\b", "vuln_mgmt_program"),
    (r"\bincident response\b|\b\bir\b\s+experience\b", "incident_response"),
    (r"\bdkim\b|\bdmarc\b|\bspf\b|\bemail (security|authentication)\b", "email_auth"),
    (r"\bphishing\b", "phishing_ir"),
    (r"\bblockchain\b|\bsolidity\b|\bsmart[- ]contract\b|\bweb3\b|\bevm\b", "blockchain"),
    (r"\biam\b|\bsaml\b|\boauth\b|\boidc\b|\bsso\b|\bokta\b", "iam_idp"),
    (r"\bmobile (application )?security\b|\bios security\b|\bandroid security\b", "mobile_security_pro"),

    # automation / engineering — SOAR is specifically the platform category;
    # generic "automation" should match the broader automation_pipelines tag.
    (r"\bsoar\b|\btines\b|\btorq\b|\bcortex xsoar\b|\bsplunk soar\b", "soar"),
    (r"\b(security )?automation\b|\bworkflow automation\b|\bautomation pipeline|\bautomate (vulnerability|detection|workflow)", "automation_pipelines"),
    (r"\b(build|develop|architect|maintain) (security )?(tooling|tools|pipelines|integrations|frameworks)\b", "automation_pipelines"),
    (r"\brest api\b|\brestful api\b|\bapi integration\b", "rest_api"),
    (r"\bscripting\b", "scripting"),
    (r"\bmonitoring\b.*(alert|integration)|\balert(ing)? pipeline", "monitoring_alerting"),
    (r"\bgit\b\s+(workflows|expertise|proficiency)|\bversion control\b", "git"),

    # cross-functional / process
    (r"\bsop[s]?\b|\bstandard operating procedure", "sops_documentation"),
    (r"\btraining\b|\bmentor", "training_delivery"),
    (r"\bscrum\b|\bagile\b|\bjira\b|\bsafe\b", "scrum_agile"),
    (r"\bcross[- ]functional\b", "cross_functional_lead"),

    # AI-assisted dev (many modern JDs include this)
    (r"\bai[- ](assisted|augmented) (development|workflows?|dev)\b|\bllm[- ]?(assisted|tooling)\b|\bclaude\b|\bcoding agents?\b|\bai-assisted work\b|\buse ai to (improve|accelerate|streamline)\b", "ai_assisted_dev"),

    # education / signals
    (r"\bbachelor", "bachelors"),
    (r"\bveteran|\bmilitary\b", "veteran"),
    (r"\bsecurity\+|\bcompTIA security\b|\bsec\+", "sec_plus"),
    (r"\bus citizen|\bsecurity clearance\b|\bactive clearance\b", "security_clearance"),

    # ---------- Implementation / Workflow Automation patterns ----------
    # Years of SaaS implementation specifically (not general engineering)
    (r"\b(?:3|4|5|6|7)\s*\+?\s*years?\b.{0,60}\b(saas implementation|implementation engineer|implementation consult|technical implementation|customer onboarding|professional services)\b", "saas_implementation_yrs"),
    (r"\b(?:2|3|4)\s*\+?\s*years?\b.{0,60}\b(customer.facing|client.facing).{0,40}\b(technical|engineering|deployment)\b", "customer_facing_technical"),
    # Specific automation platforms
    (r"\bpower automate\b|\bmicrosoft power platform\b|\bpower platform\b", "power_automate"),
    (r"\bworkato\b", "workato"),
    (r"\bzapier\b|\bmake\.com\b", "zapier"),
    (r"\bn8n\b", "n8n"),
    (r"\btines\b|\btorq\b", "tines"),
    (r"\brpa\b|\buipath\b|\bautomation anywhere\b|\bblue prism\b", "rpa_uipath"),
    # Generic implementation/onboarding skills
    (r"\b(json|yaml)\b.{0,30}\b(config|configuration|edit|modify|read)\b", "json_yaml_config"),
    (r"\b(osi model|dns|routing|vpn|tcp/?ip|networking fundamentals)\b", "networking_fundamentals"),
    (r"\bdata migration\b|\bmigrate data\b|\bdata integration\b|\bdata pipelines?\b", "data_migration"),
    (r"\b(saas|product) (configuration|setup|onboarding)\b|\bconfigure.{0,20}(platform|product|tenant)\b", "saas_tool_admin"),
    (r"\b(juggle|manage|balance) (multiple|several|many|high.volume) (projects|customers|implementations|engagements)\b", "high_concurrency_project_juggle"),
    (r"\bsalesforce\b.{0,30}\b(admin|administrator|configure|customization)\b|\bapex\b|\blwc\b|\blightning web component", "salesforce_admin"),
    (r"\bcustomer.facing\b|\bclient.facing\b", "customer_facing_technical"),
]

# ---------- target shape ----------

# Title must contain ONE of these (case-insensitive). Keep broad — the JD
# filters and scoring handle stack/level.
TITLE_INCLUDE = [
    # core engineering
    "security engineer",
    "detection engineer",
    "detection and response",
    "detection & response",
    "security automation",
    "security operations engineer",
    "secops engineer",
    "soc engineer",
    "vulnerability management",
    "vulnerability engineer",
    "application security engineer",
    "appsec engineer",
    "product security engineer",
    "cloud security engineer",
    "platform security engineer",
    "infrastructure security engineer",
    "corporate security engineer",
    "enterprise security engineer",
    "incident response engineer",
    "threat detection",
    "security platform",
    # entry-mid friendly variants
    "associate security engineer",
    "junior security engineer",
    "security engineer i",
    "security engineer ii",
    "security software engineer",
    "it security engineer",
    "endpoint security engineer",
    "soar engineer",
    # "devsecops engineer" / "devsecops" REMOVED: this search targets
    # cybersecurity (SOC / detection / IR / vuln mgmt / secops), not DevSecOps —
    # embedding security into someone else's build pipeline is a different job.
    "compliance automation",
    "grc engineer",
    "compliance engineer",
    "security tools engineer",
    "security tooling engineer",
    "threat intelligence engineer",
    "threat intel engineer",
    "trust and safety engineer",
    "trust & safety engineer",
    "iam engineer",
    "identity engineer",
    "fraud engineer",
    "abuse engineer",
    "anti-abuse engineer",
    "platform abuse",
    "penetration tester",
    "pentest engineer",
    "offensive security engineer",
    "red team",  # broad — Red Team Consultant/Engineer/Operator/Specialist/Analyst
                 # (Senior/Lead/Manager variants still drop at the seniority/exclude gates)
    # Junior / mid pentester variants
    "junior penetration tester",
    "associate penetration tester",
    "pen tester",
    "pentester",
    "associate pentest",
    "junior pentest",
    "application penetration tester",
    "web application pentest",
    "network penetration tester",
    "security researcher",
    "vulnerability researcher",
    "bug bounty engineer",
    "bug bounty triage",
    "vulnerability disclosure",
    "offensive security",  # broad — catches "Offensive Security I", Consultant, etc.
    "security consultant ii",  # some pentest firms use this

    # ---------- SOC / entry-level cybersecurity track ----------
    # Day-shift SOC + entry-level analyst roles. Night-shift JDs are dropped by
    # the night_shift JD filter; the "analyst" title-exclude was removed so these
    # surface. Coverage scoring still ranks them honestly against the resume.
    "soc analyst",
    "security operations center analyst",
    "soc tier 1", "soc tier 2", "soc tier i", "soc tier ii",
    "tier 1 analyst", "tier 2 analyst", "tier 1 soc", "tier 2 soc",
    "security analyst",
    "cyber security analyst", "cybersecurity analyst",
    "information security analyst", "infosec analyst",
    "security operations analyst",
    "threat analyst", "threat intelligence analyst", "threat intel analyst",
    "vulnerability analyst",
    "grc analyst", "compliance analyst", "security compliance analyst",
    "associate security analyst", "junior security analyst",
    "cybersecurity specialist", "cyber security specialist",
    "security specialist",
    "associate soc analyst", "junior soc analyst",

    # ---------- threat hunting / active defense track ----------
    # Feeds into threat hunting — proactive detection, adversary analysis, active
    # defense. Senior variants still drop via the level gate; night-shift IR/MDR
    # rotations drop via the night_shift JD filter.
    # IR / Detection & Response (day-shift only; night rotations drop via the
    # night_shift filter). Base "incident response engineer" / "detection
    # and response" already in this list; adding the analyst/responder variants:
    "incident response analyst", "incident responder",
    "incident response specialist", "detection and response analyst",
    "detection and response engineer", "detection & response engineer",
    "threat hunter", "threat hunting", "threat hunt",
    "malware analyst", "malware researcher", "malware reverse engineer",
    "dfir", "dfir analyst", "digital forensics", "forensic analyst",
    "forensics analyst",
    "purple team", "blue team",
    "cyber defense analyst", "cyber defense engineer", "cyber defense",
    "managed detection", "mdr analyst",
    "adversary emulation", "adversary simulation", "attack simulation",
    "hunt analyst", "threat hunt engineer",

    # ---------- Implementation Engineer track ----------
    # B2B SaaS technical onboarding: SSO, integrations, data migration,
    # JSON/YAML config, light scripting. Customer-facing technical config.
    "implementation engineer",
    "implementation consultant",
    "technical implementation",
    "onboarding engineer",
    "professional services engineer",  # often == implementation at vendors

    # ---------- Workflow / Automation Engineer track ----------
    # NOT test automation. Workflow automation / business systems / glue.
    "automation engineer",          # gated by exclusion of "test automation" / "qa automation"
    "workflow automation",
    "business systems engineer",
    "business systems analyst",     # sometimes holds the automation work
    "integrations engineer",
    "integration engineer",
    "process automation",
    "automation specialist",
    "automation developer",
    "rpa developer",
    "rpa engineer",
    "operations engineer",          # gated by leadership/ops-manager exclusions
    "it automation",
    "systems automation",
]

# Drop these even if title matches — clearly leadership or not-a-fit.
TITLE_EXCLUDE = [
    "manager", "director", "head of", "vp,", "vp ", "vice president",
    "chief", "intern", "internship", "co-op", "coop",
    # "analyst" is NOT excluded so SOC / entry-level cybersecurity analyst roles
    # can surface. Generic non-security analysts still won't pass
    # because the title must first match a TITLE_INCLUDE pattern.
    # NOTE: "consultant" used to be excluded, but pentest firms (Bishop Fox, Cobalt,
    # Praetorian) title their pentesters "Security Consultant", so we don't drop "consultant" categorically — the title_include patterns
    # (penetration tester / pentest / red team / etc.) gate which consultant roles surface.
    "sales engineer", "solutions engineer", "field engineer",
    "support engineer",
    "physical security",
    # Test automation / QA — not the workflow automation track we want
    "test automation", "qa automation", "automation test", "sdet",
    "test engineer", "quality engineer", "qa engineer",
    # Trainer / educator / coach as primary role (post-build handoff is fine; this is for JDs
    # whose title signals teaching others is the primary deliverable)
    "trainer", "instructor", "developer educator", "developer advocate",
    "technical trainer", "agile coach", "scrum coach",
    # Industrial / non-software automation — different career
    "controls engineer", "plc", "manufacturing engineer", "robotics engineer",
    "factory automation", "industrial automation",
    # Hardware / datacenter deployment — different track
    "cluster deployment", "datacenter deployment", "hardware deployment",
    "data center", "datacenter", "hyperscale",
    # Marketing / sales-ops automation — different track
    "marketing automation", "sales automation", "marketing operations",
    "marketing ops", "revops",
    # Forward Deployed Engineer at AI labs == applied research embed; very high bar
    "forward deployed",
    # Incident *Commander* / IR lead titles — command/lead major incidents = senior, not entry
    "incident commander", "incident manager", "head of incident", "incident response lead", "lead incident",
    # Operations Engineer at infra companies often == SRE/on-call. Gate by hard signals.
    "site reliability", "sre engineer", "platform reliability",
    # Hard exclusions — example of domains you don't want (macOS, blockchain)
    "macos", "mac os",
    "blockchain", "smart contract", "smart-contract",
    # IR / Detection-&-Response titles are intentionally NOT blocked here
    # ("and response"/"& response"/"incident response"/"on-call").
    # Night-shift rotations still drop via the night_shift JD filter.
    # Level mismatch — staff/principal are not targets for an early/mid-career search
    "staff ", "staff,", "staff-",      # match "Staff X" not "staffing"
    "principal", "senior staff",
    "lead application", "lead security", "lead detection", "lead product",
    "lead infrastructure", "lead corporate", "lead platform", "tech lead",
    "engineering lead",
]

# Hard federal exclusion — title or description.
# HARD SKIP — clearance-gated / gov-client work. The real disqualifier is the
# clearance process (slow investigations → forced idleness), plus DoD/FedRAMP
# delivery environments that entail it. Any hit drops the role.
CLEARANCE_PATTERNS = [
    r"\bfedramp\b", r"\bgovcloud\b", r"\bgov cloud\b",
    r"\bdedicated for government\b",
    r"\bdod\b", r"\bdepartment of defense\b",
    r"\bsecurity clearance\b", r"\bactive clearance\b",
    r"\btop secret\b", r"\bts/sci\b", r"\bsecret clearance\b",
    r"\bpublic trust\b", r"\bcleared (facility|personnel)\b",
    r"\bclearance (is )?(required|preferred)\b",
    r"\b(ability|able|eligible) to obtain (a )?(security )?clearance\b",
    r"\bfederal contractor\b",
    # Possible-federal placement → drop (no chance of federal work).
    # Catches pooled consulting reqs like GuidePoint's
    # "on-site may be required for Federal positions".
    r"\bfederal position", r"\bfederal (client|customer|agenc|engagement|program|contract)",
    r"\bgovernment (client|customer|agenc|contract|program)\b",
    r"\bpublic sector (client|customer|agenc)", r"\bsupport(ing)? federal\b",
]

# SOFT FLAG — surfaced WITH an annotation, NOT dropped. Clearance-free defense
# work (US-citizen-only, Defense Industrial Base / CMMC compliance) can be fine
# as long as there's no clearance-waiting trap — flag it and decide yourself.
FEDERAL_SOFT_PATTERNS = [
    (r"\bus citizen(ship)? required\b", "us-citizen-only"),
    (r"\bmust be a us citizen\b", "us-citizen-only"),
    (r"\bmust be us citizen\b", "us-citizen-only"),
    (r"\bmust be a u\.s\. citizen\b", "us-citizen-only"),
    (r"\bdefense industrial base\b", "defense-industrial-base"),
    (r"\bdib\b", "defense-industrial-base"),
]

# Locations we accept. "remote" alone is ambiguous; require US-positive signal
# OR no geographic restriction language.
US_REMOTE_POS = [
    "remote - us", "remote, us", "remote (us)", "us remote", "usa remote",
    "remote united states", "united states - remote", "remote, united states",
    "remote (united states)", "remote — us", "remote, usa",
    "remote anywhere in the us", "anywhere in the us", "remote in the us",
    "us-remote", "remote-us",
    # Single-word "remote" with US-only company will be checked via keyword sweep too
]
US_LOCATION_KEYWORDS = [
    "united states", "usa", "u.s.", "u.s ", "us only", "us-only",
]
NON_US_LOCATION_KEYWORDS = [
    "canada", "uk", "united kingdom", "london", "ireland", "dublin",
    "germany", "berlin", "munich", "spain", "madrid", "barcelona",
    "france", "paris", "netherlands", "amsterdam", "sweden", "stockholm",
    "denmark", "copenhagen", "norway", "oslo", "finland", "helsinki",
    "australia", "sydney", "melbourne", "new zealand", "singapore",
    "japan", "tokyo", "india", "bangalore", "bengaluru", "mumbai",
    "philippines", "manila", "mexico", "brazil", "argentina", "colombia",
    "poland", "warsaw", "romania", "bucharest", "estonia", "tallinn",
    "israel", "tel aviv", "switzerland", "zurich",
    "united arab emirates", "uae", "dubai", "abu dhabi",
    "saudi arabia", "riyadh", "qatar", "doha",
    "south africa", "johannesburg", "cape town",
    "egypt", "cairo", "kenya", "nigeria",
    "costa rica", "argentina", "chile", "peru",
    "vietnam", "thailand", "indonesia", "malaysia",
    "taiwan", "hong kong", "korea", "south korea",
    # Eastern/Central/Southern Europe — common eng-remote hubs that were leaking
    "bulgaria", "sofia", "ukraine", "kyiv", "kiev", "hungary", "budapest",
    "czech", "czechia", "prague", "greece", "athens", "portugal", "lisbon",
    "porto", "italy", "rome", "milan", "austria", "vienna", "belgium",
    "brussels", "lithuania", "vilnius", "latvia", "riga", "slovakia",
    "slovenia", "croatia", "serbia", "belgrade", "turkey", "istanbul",
    "cyprus", "malta", "luxembourg", "armenia", "georgia (country)",
    # Asia / LATAM / Africa gaps
    "pakistan", "lahore", "karachi", "bangladesh", "sri lanka", "nepal",
    "china", "shanghai", "beijing", "shenzhen", "uruguay", "ecuador",
    "guatemala", "dominican republic", "panama", "bolivia", "paraguay",
    "venezuela", "morocco", "tunisia", "ghana", "uganda", "tanzania",
    "ethiopia", "rwanda", "zambia", "zimbabwe",
    # Regional shorthands
    "emea", "apac", "latam", "anz",
    "hybrid",
]

# Companies to never surface, regardless of role match. Matched on a NORMALIZED
# key (lowercase, alphanumerics only) so display names ("Abnormal Security"),
# spaced ("abnormal security"), and ATS slugs ("abnormalsecurity") all collapse to
# the same key — important because discovery passes slugs as the company name.
# Kept separate from TARGETS so a blocked company stays blocked even if re-added.
COMPANY_BLOCKLIST = {
    # Add normalized company keys you never want to see, e.g.:
    # "examplecorp",
}

# Company-TIER exclusion (optional). Household-name tech and top-tier security
# vendors get flooded with applicants who have 5-10 years of focused experience,
# so for an early-career search those rows are mostly noise. Names listed here
# are skipped even if they appear in TARGETS. Empty this set to include them.
TIER_BLOCKLIST = {
    "stripe", "coinbase", "gitlab", "twilio", "mongodb", "datadog", "cloudflare",
    "brex", "reddit", "pinterest", "notion", "figma", "vercel", "plaid",
    "discord", "airbnb", "lyft", "robinhood", "block", "okta", "hackerone",
    "bugcrowd",
}

def is_tier_blocked(company: str) -> bool:
    """True if the company is too big/top-tier to be a realistic target."""
    return _norm_company(company) in TIER_BLOCKLIST


def _norm_company(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())

def is_blocked_company(company: str) -> bool:
    return _norm_company(company) in COMPANY_BLOCKLIST

# Defense / federal contractors — hard-skip by COMPANY NAME, regardless of whether
# the JD trips the keyword-based federal filter (a defense company can slip
# through because its posting didn't say "clearance"/"FedRAMP"). Tokens are normalized; a
# company matches if its normalized name equals or starts with a token (so slugs
# like "andurilindustries" / "lockheedmartin" are caught). Edit this set freely.
DEFENSE_BLOCKLIST = {
    "anduril", "palantir", "shieldai", "rebelliondefense", "vannevarlabs",
    "epirus", "saronic", "lockheed", "lockheedmartin", "raytheon", "rtx",
    "northrop", "northropgrumman", "generaldynamics", "baesystems",
    "l3harris", "l3technologies", "boozallen", "boozallenhamilton",
    "leidos", "saic", "caci", "mantech", "peraton", "parsons",
}

def is_defense_company(company: str) -> str:
    """Return a reason string if the company is a defense/federal contractor, else ''."""
    norm = _norm_company(company)
    for token in DEFENSE_BLOCKLIST:
        if norm == token or norm.startswith(token):
            return f"defense/federal contractor ({token})"
    return ""

# Third-party staffing / recruiting agencies — hard-skip by COMPANY NAME. With a
# staffing firm you don't know the real employer/client (could be federal, could
# be a bad placement). Prefer going direct-hire to the end client.
# Normalized, matches equal-or-startswith.
STAFFING_BLOCKLIST = {
    "kforce", "roberthalf", "teksystems", "insightglobal", "randstad",
    "adecco", "kellyservices", "aerotek", "apexsystems", "beaconhill",
    "motionrecruitment", "cybercoders", "judgegroup", "thejudgegroup",
    "collabera", "mindlance", "manpower", "manpowergroup", "experis",
    "modis", "akkodis", "signatureconsultants", "oxford", "diversant",
    "systemone", "vaco", "addisongroup", "hays", "michaelpage",
    "robertwalters", "ettain", "genesis10", "asgn", "populusgroup",
    "nextdeavor", "talentburst", "ustechsolutions", "russelltobin",
    "nttdata", "harveynash", "roberthalftechnology", "brooksource",
    "trisian", "cynet", "optomi", "revolent", "greythorn",
}

def is_staffing_company(company: str) -> str:
    """Return a reason if the company is a known staffing/recruiting agency, else ''."""
    norm = _norm_company(company)
    for token in STAFFING_BLOCKLIST:
        if norm == token or norm.startswith(token):
            return f"staffing agency ({token})"
    return ""

# (vertical, company display name, ATS, slug-or-config)
TARGETS: list[tuple[str, str, str, object]] = [
    # ---- gambling / iGaming ----
    ("gambling", "FanDuel",                 "greenhouse", "fanduel"),
    ("gambling", "DraftKings",              "workday",
        {"tenant": "draftkings", "sub": "wd1", "site": "DraftKings"}),
    ("gambling", "Rush Street Interactive", "greenhouse", "rushstreetinteractive"),
    ("gambling", "Underdog Fantasy",        "greenhouse", "underdogfantasy"),
    ("gambling", "PrizePicks",              "greenhouse", "prizepicks"),
    ("gambling", "Genius Sports",           "greenhouse", "geniussports"),
    ("gambling", "Kalshi",                  "greenhouse", "kalshi"),
    ("gambling", "Polymarket",              "ashby",      "polymarket"),
    ("gambling", "Superbet",                "greenhouse", "superbet"),
    ("gambling", "Optimove",                "greenhouse", "optimove"),
    ("gambling", "Sleeper",                 "ashby",      "sleeper"),

    # ---- cannabis ----
    ("cannabis", "LeafLink",                "greenhouse", "leaflink"),
    ("cannabis", "Cresco Labs",             "greenhouse", "crescolabs"),
    ("cannabis", "Curaleaf",                "greenhouse", "curaleaf"),
    ("cannabis", "Green Thumb Industries",  "greenhouse", "greenthumbindustries"),
    ("cannabis", "Flowhub",                 "ashby",      "flowhub"),

    # ---- fintech ----
    ("fintech", "Stripe",                   "greenhouse", "stripe"),
    ("fintech", "Plaid",                    "ashby",      "plaid"),
    ("fintech", "Block",                    "greenhouse", "block"),
    ("fintech", "Robinhood",                "greenhouse", "robinhood"),
    ("fintech", "Affirm",                   "greenhouse", "affirm"),
    ("fintech", "Marqeta",                  "greenhouse", "marqeta"),
    ("fintech", "Brex",                     "greenhouse", "brex"),
    ("fintech", "Mercury",                  "greenhouse", "mercury"),
    ("fintech", "Carta",                    "greenhouse", "carta"),
    ("fintech", "Toast",                    "greenhouse", "toast"),
    ("fintech", "Chime",                    "greenhouse", "chime"),
    ("fintech", "SoFi",                     "greenhouse", "sofi"),
    ("fintech", "Lithic",                   "greenhouse", "lithic"),
    ("fintech", "Betterment",               "greenhouse", "betterment"),
    ("fintech", "Ramp",                     "ashby",      "ramp"),

    # ---- cybersecurity vendors ----
    ("cybersec", "Cloudflare",              "greenhouse", "cloudflare"),
    ("cybersec", "Datadog",                 "greenhouse", "datadog"),
    ("cybersec", "Okta",                    "greenhouse", "okta"),
    ("cybersec", "Twilio",                  "greenhouse", "twilio"),
    ("cybersec", "PagerDuty",               "greenhouse", "pagerduty"),
    ("cybersec", "Bugcrowd",                "greenhouse", "bugcrowd"),
    ("cybersec", "Tines",                   "greenhouse", "tines"),
    ("cybersec", "Doppel",                  "greenhouse", "doppel"),
    ("cybersec", "Beyond Identity",         "greenhouse", "beyondidentity"),
    ("cybersec", "KnowBe4",                 "greenhouse", "knowbe4"),
    ("cybersec", "Torq",                    "greenhouse", "torq"),
    ("cybersec", "Sumo Logic",              "greenhouse", "sumologic"),
    ("cybersec", "Abnormal Security",       "greenhouse", "abnormalsecurity"),
    ("cybersec", "Drata",                   "ashby",      "drata"),

    # ---- crypto / Web3 ----
    ("crypto", "Coinbase",                  "greenhouse", "coinbase"),
    ("crypto", "Gemini",                    "greenhouse", "gemini"),
    ("crypto", "Fireblocks",                "greenhouse", "fireblocks"),
    ("crypto", "ConsenSys",                 "greenhouse", "consensys"),
    ("crypto", "Aptos Labs",                "greenhouse", "aptoslabs"),
    ("crypto", "Kraken",                    "lever",      "kraken"),

    # ---- healthtech ----
    ("healthtech", "Oscar",                 "greenhouse", "oscar"),
    ("healthtech", "Maven Clinic",          "greenhouse", "maven"),
    ("healthtech", "Komodo Health",         "greenhouse", "komodohealth"),
    ("healthtech", "Doximity",              "greenhouse", "doximity"),
    ("healthtech", "Calm",                  "greenhouse", "calm"),
    ("healthtech", "Cohere Health",         "greenhouse", "coherehealth"),

    # ---- SaaS / dev tools ----
    ("saas", "GitLab",                      "greenhouse", "gitlab"),
    ("saas", "Figma",                       "greenhouse", "figma"),
    ("saas", "Asana",                       "greenhouse", "asana"),
    ("saas", "Postman",                     "greenhouse", "postman"),
    ("saas", "LaunchDarkly",                "greenhouse", "launchdarkly"),
    ("saas", "Vercel",                      "greenhouse", "vercel"),
    ("saas", "Netlify",                     "greenhouse", "netlify"),
    ("saas", "Discord",                     "greenhouse", "discord"),
    ("saas", "Pinterest",                   "greenhouse", "pinterest"),
    ("saas", "Dropbox",                     "greenhouse", "dropbox"),
    ("saas", "Reddit",                      "greenhouse", "reddit"),
    ("saas", "Webflow",                     "greenhouse", "webflow"),
    ("saas", "HubSpot",                     "greenhouse", "hubspot"),
    ("saas", "Anthropic",                   "greenhouse", "anthropic"),
    ("saas", "Scale AI",                    "greenhouse", "scaleai"),
    ("saas", "Linear",                      "ashby",      "linear"),
    ("saas", "Replit",                      "ashby",      "replit"),
    ("saas", "MongoDB",                     "greenhouse", "mongodb"),
    ("saas", "Elastic",                     "greenhouse", "elastic"),
    ("saas", "Khan Academy",                "greenhouse", "khanacademy"),

    # ---- compliance / GRC automation ----
    ("compliance", "Vanta",                 "ashby",      "vanta"),
    ("compliance", "OneTrust",              "greenhouse", "onetrust"),
    ("compliance", "Hyperproof",            "greenhouse", "hyperproof"),
    ("compliance", "LogicGate",             "greenhouse", "logicgate"),
    ("compliance", "ComplyAdvantage",       "greenhouse", "complyadvantage"),
    ("compliance", "Riskified",             "greenhouse", "riskified"),

    # ---- T&S-heavy B2C (entry-mid security teams) ----
    ("trust_safety", "Roblox",              "greenhouse", "roblox"),
    ("trust_safety", "Indeed",              "greenhouse", "indeed"),
    ("trust_safety", "Glassdoor",           "greenhouse", "glassdoor"),

    # ---- gig / e-commerce ----
    ("gig_ecom", "Lyft",                    "greenhouse", "lyft"),
    ("gig_ecom", "Instacart",               "greenhouse", "instacart"),
    ("gig_ecom", "Airbnb",                  "greenhouse", "airbnb"),
    ("gig_ecom", "Twitch",                  "greenhouse", "twitch"),
    ("gig_ecom", "Squarespace",             "greenhouse", "squarespace"),
    ("gig_ecom", "Carvana",                 "greenhouse", "carvana"),
    ("gig_ecom", "ZipRecruiter",            "greenhouse", "ziprecruiter"),

    # ---- additional cybersec vendors ----
    ("cybersec", "Material Security",       "ashby",      "materialsecurity"),
    ("cybersec", "Persona",                 "ashby",      "persona"),

    # ---- pentest-heavy firms ----
    ("pentest", "Bishop Fox",               "greenhouse", "bishopfox"),
    ("pentest", "Cobalt.io",                "greenhouse", "cobaltio"),
    ("pentest", "Praetorian",               "greenhouse", "praetorian"),
    ("pentest", "Veracode",                 "greenhouse", "veracode"),
    ("pentest", "Sprocket Security",        "greenhouse", "sprocketsecurity"),
    ("pentest", "GuidePoint Security",      "greenhouse", "guidepointsecurity"),
    ("pentest", "HackerOne",                "ashby",      "hackerone"),

    # ---- compliance / GRC vendors ----
    ("compliance", "Secureframe",           "lever",      "secureframe"),

    # ---- mid-market SaaS (smaller security teams, II-friendly) ----
    ("midmkt", "Calendly",                  "greenhouse", "calendly"),
    ("midmkt", "Retool",                    "ashby",      "retool"),
    ("midmkt", "Airtable",                  "greenhouse", "airtable"),
    ("midmkt", "Intercom",                  "greenhouse", "intercom"),
    ("midmkt", "Mixpanel",                  "greenhouse", "mixpanel"),
    ("midmkt", "Amplitude",                 "greenhouse", "amplitude"),
    ("midmkt", "Workato",                   "greenhouse", "workato"),
    ("midmkt", "Hightouch",                 "ashby",      "hightouch"),
    ("midmkt", "Stytch",                    "ashby",      "stytch"),
    ("midmkt", "Clerk",                     "ashby",      "clerk"),
    ("midmkt", "WorkOS",                    "ashby",      "workos"),
    ("midmkt", "Smartsheet",                "greenhouse", "smartsheet"),
    ("midmkt", "Lattice",                   "greenhouse", "lattice"),
    ("midmkt", "Pendo",                     "greenhouse", "pendo"),
    ("midmkt", "Greenhouse Software",       "greenhouse", "greenhouse"),
    ("midmkt", "Zip",                       "ashby",      "zip"),
    ("midmkt", "Crusoe",                    "ashby",      "crusoe"),

    # ---- mid-sized boards, non-top-tier ----
    ("trust_safety", "Patreon",             "ashby",      "patreon"),
    ("midmkt", "Notion",                    "ashby",      "notion"),
    ("midmkt", "Gusto",                     "greenhouse", "gusto"),
    ("midmkt", "Justworks",                 "greenhouse", "justworks"),
    ("midmkt", "ClickUp",                   "ashby",      "clickup"),
    ("midmkt", "Algolia",                   "greenhouse", "algolia"),
    ("compliance", "AuditBoard",            "ashby",      "optro"),
    ("pentest", "Synack",                   "greenhouse", "synack"),
    ("cybersec", "Panther Labs",            "greenhouse", "pantherlabs"),
    ("cybersec", "RunZero",                 "greenhouse", "runzero"),
    ("cybersec", "Censys",                  "greenhouse", "censys"),
    ("cybersec", "GreyNoise",               "greenhouse", "greynoiseintelligence"),
    ("cybersec", "ConductorOne",            "ashby",      "c1"),
    ("cybersec", "JumpCloud",               "lever",      "jumpcloud"),
    ("cybersec", "Sysdig",                  "lever",      "sysdig"),
    ("cybersec", "Sublime Security",        "ashby",      "sublime-security"),
    # AI-security / autonomous-pentest / vuln-research niche.
    ("pentest",  "Horizon3.ai",              "ashby",      "horizon3ai"),
    ("cybersec", "HiddenLayer",              "greenhouse", "hiddenlayer"),
    ("cybersec", "Endor Labs",               "greenhouse", "endorlabs"),
    ("cybersec", "Semgrep",                  "ashby",      "semgrep"),
    ("cybersec", "Chainguard",               "greenhouse", "chainguard"),
    ("cybersec", "Dragos",                   "greenhouse", "dragos"),
    ("cybersec", "Snyk",                     "ashby",      "snyk"),
    ("cybersec", "Wiz",                      "ashby",      "wiz"),
    ("cybersec", "Orca Security",            "greenhouse", "orcasecurity"),
    # Broader security / appsec / cloud-security batch. SmartRecruiters candidates were
    # dropped: the SR API returns 200/totalFound:0 for any slug (false positives).
    ("cybersec", "Tailscale",                "greenhouse", "tailscale"),
    ("cybersec", "1Password",                "ashby",      "1password"),
    ("cybersec", "Bitwarden",                "greenhouse", "bitwarden"),
    ("cybersec", "Obsidian Security",        "greenhouse", "obsidiansecurity"),
    ("cybersec", "Corelight",                "greenhouse", "corelight"),
    ("cybersec", "BigID",                    "greenhouse", "bigid"),
    ("cybersec", "Apiiro",                   "greenhouse", "apiiro"),
    ("cybersec", "AppOmni",                  "greenhouse", "appomni"),
    ("cybersec", "Oligo Security",           "ashby",      "oligo"),
    ("cybersec", "Expel",                    "greenhouse", "expel"),
    ("cybersec", "Sentra",                   "ashby",      "sentra"),
    ("cybersec", "StackHawk",                "lever",      "stackhawk"),
]

# ---------- data model ----------

@dataclasses.dataclass
class Job:
    vertical: str
    company: str
    title: str
    location: str
    url: str
    comp: str
    source: str
    description_text: str  # plain text snippet for grep, not for display
    posted: str = ""       # ISO date the posting was first published (age signal)

# ---------- level + years extraction ----------

# Higher number = more senior. Default 3 (mid, no qualifier).
def title_level(title: str) -> tuple[int, str]:
    t = " " + title.lower() + " "
    if "principal" in t:                                 return 7, "Principal"
    if "staff" in t and "senior staff" in t:             return 7, "Senior Staff"
    if "staff" in t:                                     return 6, "Staff"
    if "senior" in t or " sr." in t or " sr " in t:      return 5, "Senior"
    if " lead " in t or "tech lead" in t:                return 5, "Lead"
    if " iii " in t or " iii," in t or " iii." in t:     return 4, "III"
    if " ii " in t or " ii," in t or " ii." in t:        return 3, "II"
    if "intermediate" in t:                              return 3, "Intermediate"
    if "associate" in t:                                 return 2, "Associate"
    if "junior" in t or " jr." in t or " jr " in t:     return 2, "Junior"
    if " i " in t or " i," in t:                         return 2, "I"
    return 3, "—"

YEARS_RE = re.compile(r"(\d+)\s*\+?\s*(?:years?|yrs?)\b", re.I)

def years_required(content: str) -> int | None:
    if not content:
        return None
    # Look for the smallest "X years" mentioned in the first 4000 chars (where reqs live)
    nums = []
    for m in YEARS_RE.finditer(content[:4000]):
        try:
            nums.append(int(m.group(1)))
        except ValueError:
            continue
    nums = [n for n in nums if 1 <= n <= 20]
    return min(nums) if nums else None

# Title archetypes that align strongly with your resume (edit to match yours).
PREFERRED_ARCHETYPES = [
    "security automation", "soar engineer", "automation engineer",
    "vulnerability management", "vulnerability engineer",
    "compliance automation", "grc engineer", "compliance engineer",
    "it security engineer", "corporate security engineer",
    "enterprise security engineer", "endpoint security",
    "incident response engineer",
    # "devsecops" REMOVED from preferred archetypes — don't give a fit-score
    # discount to roles you don't want.
    "detection engineer", "detection and response", "detection & response",
    # SOC / entry-level cybersecurity
    "soc analyst", "security analyst", "cybersecurity analyst",
    "cyber security analyst", "security operations analyst",
    "information security analyst", "threat analyst",
    "trust and safety engineer", "trust & safety engineer",
    "abuse engineer", "anti-abuse",
    "penetration tester", "pentest engineer", "offensive security",
    # Implementation + Workflow Automation tracks
    "implementation engineer", "implementation consultant",
    "technical implementation", "professional services engineer",
    "workflow automation", "business systems engineer",
    "integrations engineer", "integration engineer",
    "process automation", "automation specialist",
]

def is_preferred_archetype(title: str) -> bool:
    t = title.lower()
    return any(p in t for p in PREFERRED_ARCHETYPES)

def fit_score(title: str, lvl: int, yrs: int | None, auto_sig: int = 0) -> int:
    """Lower = better fit. Sort ascending."""
    score = 0
    # Level penalty: mid-friendly (≤3) is best; senior (5) tolerable; staff+ (6+) heavy penalty.
    score += {0:0,1:-2,2:-1,3:0,4:2,5:5,6:10,7:14}.get(lvl, 0)
    # Years penalty: every year above 5 adds 1.5
    if yrs is not None:
        if yrs <= 3:   score -= 2
        elif yrs <= 5: score -= 0
        else:          score += int((yrs - 5) * 1.5)
    # Archetype bonus: roles aligned to your resume strengths get a discount
    if is_preferred_archetype(title):
        score -= 4
    # Automation-language bonus: each keyword hit subtracts 1 from score (better fit)
    score -= auto_sig
    return score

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

# ---------- fetchers ----------

def fetch_greenhouse(slug: str) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    data = json.loads(_get(url))
    return data.get("jobs", []) or []

def parse_greenhouse(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for j in raw:
        title = j.get("title") or ""
        loc = (j.get("location") or {}).get("name") or ""
        url = j.get("absolute_url") or ""
        content_text = _strip_html(j.get("content") or "")
        # comp sometimes lives in pay_input_ranges
        comp = ""
        for r in (j.get("pay_input_ranges") or []):
            mn, mx, cur = r.get("min_cents"), r.get("max_cents"), r.get("currency_type") or "USD"
            if mn and mx:
                comp = f"{cur} {int(mn)//100:,}-{int(mx)//100:,}"
                break
        posted = j.get("first_published") or j.get("updated_at") or ""
        out.append(Job(vertical, company, title, loc, url, comp, f"greenhouse:{slug}", content_text, posted))
    return out

def fetch_lever(slug: str) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    return json.loads(_get(url)) or []

def parse_lever(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for j in raw:
        title = j.get("text") or ""
        loc = ((j.get("categories") or {}).get("location")) or ""
        url = j.get("hostedUrl") or ""
        content_text = _strip_html(j.get("descriptionPlain") or j.get("description") or "")
        # comp not usually exposed in lever public API
        comp = ""
        salary = j.get("salaryRange") or {}
        if salary.get("min") and salary.get("max"):
            comp = f"{salary.get('currency','USD')} {int(salary['min']):,}-{int(salary['max']):,}"
        posted = ""
        if j.get("createdAt"):  # lever gives epoch milliseconds
            try:
                posted = datetime.utcfromtimestamp(int(j["createdAt"]) / 1000).strftime("%Y-%m-%d")
            except (ValueError, TypeError, OSError):
                posted = ""
        out.append(Job(vertical, company, title, loc, url, comp, f"lever:{slug}", content_text, posted))
    return out

def fetch_ashby(slug: str) -> list[dict]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    data = json.loads(_get(url))
    return data.get("jobs", []) or []

def parse_ashby(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for j in raw:
        title = j.get("title") or ""
        loc = j.get("location") or ""
        url = j.get("jobUrl") or ""
        content_text = _strip_html(j.get("descriptionHtml") or j.get("descriptionPlain") or "")
        comp = ""
        comp_obj = j.get("compensation") or {}
        for tier in (comp_obj.get("compensationTierSummary") or []):
            if tier:
                comp = tier
                break
        if not comp:
            summary = comp_obj.get("summaryComponents") or []
            if summary and isinstance(summary, list):
                first = summary[0]
                mn = first.get("minValue")
                mx = first.get("maxValue")
                cur = first.get("currencyCode", "USD")
                if mn and mx:
                    comp = f"{cur} {int(mn):,}-{int(mx):,}"
        posted = j.get("publishedAt") or ""
        out.append(Job(vertical, company, title, loc, url, comp, f"ashby:{slug}", content_text, posted))
    return out

def fetch_workable(slug: str) -> list[dict]:
    # widget API with details=true returns the full JD per posting (no per-job fetch)
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    data = json.loads(_get(url))
    return data.get("jobs", []) or []

def parse_workable(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for j in raw:
        title = j.get("title") or ""
        parts = [p for p in (j.get("city"), j.get("state"), j.get("country")) if p]
        loc = ", ".join(parts)
        if j.get("telecommuting"):
            loc = f"Remote - {loc}" if loc else "Remote"
        url = j.get("url") or j.get("shortlink") or j.get("application_url") or ""
        content_text = _strip_html(j.get("description") or "")
        posted = (j.get("published_on") or j.get("created_at") or "")[:10]
        # Workable public API does not expose compensation
        out.append(Job(vertical, company, title, loc, url, "", f"workable:{slug}", content_text, posted))
    return out

def fetch_workday(cfg: dict) -> list[dict]:
    tenant = cfg["tenant"]; sub = cfg["sub"]; site = cfg["site"]
    base = f"https://{tenant}.{sub}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    out = []
    offset = 0
    while True:
        body = json.dumps({
            "appliedFacets": {},
            "limit": 20,  # Workday caps page size; 50+ returns HTTP 400
            "offset": offset,
        }).encode()
        data = json.loads(_get(base, method="POST", body=body,
                               headers={"Content-Type": "application/json"}))
        postings = data.get("jobPostings", []) or []
        out.extend(postings)
        total = data.get("total", 0)
        offset += 20
        if offset >= total or not postings:
            break
    return out

def parse_workday(vertical: str, company: str, cfg: dict, raw: list[dict]) -> list[Job]:
    tenant = cfg["tenant"]; sub = cfg["sub"]; site = cfg["site"]
    out = []
    for j in raw:
        title = j.get("title") or ""
        loc = j.get("locationsText") or ""
        path = j.get("externalPath") or ""
        # Stash the path in source for later detail fetch
        url = f"https://{tenant}.{sub}.myworkdayjobs.com/en-US/{site}{path}"
        # Workday list endpoint doesn't include description; we'd need a second call per posting.
        out.append(Job(vertical, company, title, loc, url, "",
                       f"workday:{tenant}|sub={sub}|site={site}|path={path}", ""))
    return out

def fetch_workday_detail(source: str) -> str:
    """Given a Workday source string from parse_workday, fetch the JD content."""
    parts = dict(p.split("=", 1) for p in source.split("|") if "=" in p)
    tenant_part = source.split("|", 1)[0]  # "workday:tenant"
    tenant = tenant_part.split(":", 1)[1]
    sub = parts.get("sub", "wd1")
    site = parts.get("site", "")
    path = parts.get("path", "")
    if not path:
        return ""
    # externalPath already begins with "/job/..." — don't double it.
    url = f"https://{tenant}.{sub}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"
    try:
        data = json.loads(_get(url, headers={"Content-Type": "application/json"}))
    except Exception:
        return ""
    info = data.get("jobPostingInfo", {})
    return _strip_html(info.get("jobDescription", "") or "")

# ---------- filtering ----------

def title_matches(title: str) -> bool:
    t = title.lower()
    if not any(p in t for p in TITLE_INCLUDE):
        return False
    if any(p in t for p in TITLE_EXCLUDE):
        return False
    return True

# A role must actually be about security to surface. Broad title tracks
# (Implementation / Automation / Business Systems) match non-security roles that
# score high on generic Python/SQL keywords (e.g. GTM, professional-services,
# business-systems). This gate drops them so that noise never reaches the shortlist.
_SECURITY_CONTEXT_RE = re.compile(
    r"\bsecurity\b|\binfosec\b|\bcyber\b|\bcybersecurity\b|vulnerabilit|"
    r"\bexploit|\bthreat\b|\bmalware\b|ransomware|phishing|incident response|"
    r"\bsoc\b|\bsiem\b|\bsoar\b|\bdetection\b|intrusion|\bids\b|\bips\b|"
    r"\bfirewall\b|\bendpoint\b|\bedr\b|\bxdr\b|\bdfir\b|forensic|"
    r"\bmdr\b|threat hunt|purple team|adversary (emulation|simulation)|"
    r"incident respon|cyber defense|"
    r"\bappsec\b|\bprodsec\b|application security|product security|pentest|"
    r"penetration test|red team|blue team|offensive security|bug bounty|"
    r"attack surface|hardening|\bgrc\b|\bcmmc\b|nist 800|iso 27001|\bsoc 2\b|"
    r"\bsiem\b|encryption|cryptograph|zero trust|identity and access|\biam\b|"
    r"security operations|secops|devsecops|\bsast\b|\bdast\b|\bowasp\b", re.I)


_TIME_RANGE_RE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:-|–|—|to)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)


def shift_span_hours(content: str) -> int:
    """Longest AM/PM time range in the text, in hours (0 if none). '8:00 AM -
    8:00 PM' → 12."""
    best = 0
    for m in _TIME_RANGE_RE.finditer(content or ""):
        h1 = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        h2 = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "pm" else 0)
        span = h2 - h1
        if span < 0:
            span += 24
        best = max(best, span)
    return best


def long_shift_reason(content: str) -> str:
    """Drop reason if the role is a long/12-hour-shift schedule, else ''. Drops
    12-hour-day schedules. Time-span check is gated on schedule/shift context so
    facility/support hours elsewhere in the JD don't false-positive."""
    if not content:
        return ""
    if re.search(r"\b(12|twelve)[\s-]?(?:hour|hr)", content, re.I):
        return "12-hour shift"
    low = content.lower()
    if ("schedule" in low or "shift" in low) and shift_span_hours(content) >= 11:
        return f"{shift_span_hours(content)}-hour shift"
    return ""


def has_security_context(title: str, content: str) -> bool:
    """True only if the TITLE itself names security. Body mentions are unreliable —
    JDs at security vendors (Cobalt, Keyfactor) or crypto firms (Coinbase) are
    saturated with security words even for GTM / business-systems / compliance
    roles. Every role this search targets carries a security term in its title
    (SOC/Security/Cyber/AppSec/Threat/Detection/Pentest/GRC/DevSecOps/…); the
    non-security title tracks (Implementation/Business Systems/GTM/generic
    Automation/plain Compliance) do not, so this drops them cleanly."""
    return bool(_SECURITY_CONTEXT_RE.search(title))


# ---------------------------------------------------------------------------
# DEV TRACK — a parallel, non-security lane to widen the landing surface with
# entry/mid Python + backend/automation dev roles, as a fallback alongside the security search. Kept OUT of the security lane:
# these are exempt from has_security_context but held to a strict entry-mid level
# gate, a Python-relevance requirement, and the same remote/fresh/pay/jd-drop
# gates as everything else. Scope: Python + automation/backend, level ceiling
# entry through Software Engineer II.
DEV_TITLE_INCLUDE = [
    "python developer", "python engineer", "python programmer",
    "software engineer", "software developer",      # gated to entry-mid + python below
    "backend engineer", "back end engineer", "back-end engineer",
    "backend developer", "back end developer", "back-end developer",
    "junior developer", "associate developer", "entry level developer",
    "entry-level developer", "new grad", "new-grad",
    "automation engineer", "automation developer",
    "integration engineer", "integrations engineer",
]
# Non-Python / wrong-track dev roles to drop even when a dev title matches.
DEV_TITLE_EXCLUDE = [
    "frontend", "front end", "front-end", "full stack", "full-stack", "fullstack",
    "ui engineer", "ux ",
    "react", "angular", "vue", "mobile", " ios ", "android", "swift",
    "c++", "golang", " go engineer", " go developer", "java ", "java developer",
    ".net", "c#", "php", "ruby", "rust", "scala", "kotlin", "elixir",
    "salesforce", "servicenow", "sdet", "game", "unity", "unreal",
    "embedded", "firmware", "hardware", "fpga",
    "manager", "director", "head of", "principal", "staff",  # belt-and-suspenders vs level gate
]
# JD stack signals that disqualify a dev role as "not pure Python" — frontend
# frameworks, full-stack, and other primary languages. This track is pure Python only:
# no front-end / full-stack / Java. Applied to the JD body, so a generic
# "Backend Engineer" whose stack is really React/Java gets dropped even if it name-drops
# Python once. Bare javascript/typescript are NOT here (they appear as secondary in many
# genuine Python backend JDs); explicit frontend frameworks and languages are.
DEV_JD_DISQUALIFY = [
    "react", "angular", "vue.js", "vue ", "svelte", "next.js", "redux", "jquery",
    "front-end", "frontend", "front end", "full-stack", "full stack", "fullstack",
    "java ", "java,", "java.", "java/", "java 8", "java 11", "java 17", "spring boot",
    "c#", ".net", "golang", "ruby on rails", " rails ", "php ", "c++", "kotlin", "scala",
    # Data-engineering track — not the Python backend/automation lane. Drops
    # pipeline/orchestration/data-modeling roles (Airflow/Prefect/Dagster, ETL, warehousing).
    "airflow", "prefect", "dagster", "dbt", "data pipeline", "data pipelines",
    "data modeling", "data modelling", "data warehouse", "etl", " elt ", "data engineer",
]

def dev_is_python_centric(title: str, content: str) -> bool:
    """Pure-Python gate: role must feature Python and NOT be a front-end / full-stack /
    other-language role. Drops Java/React/full-stack roles."""
    blob = (title + " " + (content or "")).lower()
    if "python" not in blob:
        return False
    return not any(term in blob for term in DEV_JD_DISQUALIFY)

def is_dev_role(title: str) -> bool:
    """True for an entry/mid Python-or-backend/automation DEV-track title (non-security)."""
    t = " " + title.lower() + " "
    if any(x in t for x in DEV_TITLE_EXCLUDE):
        return False
    return any(p in t for p in DEV_TITLE_INCLUDE)

def dev_level_ok(title: str, content: str) -> bool:
    """Entry through mid (Software Engineer II). Drops III/Senior/Lead/Staff/Principal
    by title, and anything whose JD demands more than 3 years."""
    lvl_n, _ = title_level(title)
    if lvl_n > 3:
        return False
    yrs = years_required(content)
    return not (yrs is not None and yrs > 3)

# Rough "how much of your toolkit this dev role uses" — a display signal for
# the DEV tier, NOT the security coverage model.
DEV_FIT_SIGNALS = [
    "python", "automation", "api", "rest", "sql", "git", "docker",
    "linux", "scripting", "backend", "microservice", "ci/cd", "pytest", "flask",
]
def dev_fit(content: str) -> tuple[int, list[str]]:
    c = (content or "").lower()
    hits = [s for s in DEV_FIT_SIGNALS if s in c]
    return round(100 * len(hits) / len(DEV_FIT_SIGNALS)), hits

_ON_CALL_RE = re.compile(
    r"\bon-call\b|\boncall\b|\bpager\s?duty\b|\bpagerduty\b|"
    r"\bon call (?:rotation|schedule|shift|duty|support|responsibilities|availability)\b|"
    r"\b(?:participate in|join|part of|be available for)\b[^.]{0,20}on.?call\b", re.I)

def on_call_flag(title: str, content: str) -> str:
    """Soft flag if the role involves on-call / pager rotation . Surfaced + annotated, NOT dropped (like the federal/gig flags)."""
    blob = (title + " " + (content or "")).lower()
    if not _ON_CALL_RE.search(blob):
        return ""
    if re.search(r"on-?call rotation|rotation[^.]{0,20}on-?call|on call rotation", blob):
        return "on-call rotation"
    if "pager" in blob:
        return "pager duty"
    return "on-call"

def is_us_remote(loc: str, content: str, allow_gig: bool = False) -> tuple[bool, str]:
    # allow_gig: tolerate freelance/part-time/contract postings (used for
    # offensive-security roles — a short gig at a name pentest firm is a resume
    # line + seat time, so these surface but are flagged as gigs).
    l = loc.lower()
    c = content.lower()

    # If location explicitly includes a US-remote token, allow even if other regions are listed
    # (multi-region postings like "Chicago, US-Remote, Toronto" or "Remote-US, Canada")
    has_us_remote_token = any(tok in l for tok in (
        "us-remote", "us remote", "remote-us", "remote, us", "remote (us)",
        "remote - united states", "remote, united states", "united states - remote",
    ))
    # Also treat a US country signal + "remote" as US-remote, so multi-region
    # postings that spell the US as "U.S." rather than an exact token still count
    # (e.g. Bishop Fox's "U.S. or Mexico Remote" — a US candidate qualifies).
    _loc_toks = set(re.findall(r"[a-z\.]+", l))
    _has_us_signal = bool(_loc_toks & {"us", "u.s.", "u.s", "usa"}) or "united states" in l
    if "remote" in l and _has_us_signal:
        has_us_remote_token = True

    # Hard exclude: clearly non-US-only (skip when an explicit US-remote token is present)
    if not has_us_remote_token:
        for kw in NON_US_LOCATION_KEYWORDS:
            if kw in l and "united states" not in l and "us" not in l.split():
                return False, f"non-US location: {kw}"

    # Multi-region posting that includes the US → accept (US candidate qualifies),
    # unless it's hybrid/onsite/gig, which the checks below still catch.
    _loc_is_gig = any(g in l for g in ("freelanc", "part time", "part-time",
                                       "contractor", "contract "))
    if (has_us_remote_token
            and not any(x in l for x in ("hybrid", "on-site", "onsite", "in-office"))
            and not (_loc_is_gig and not allow_gig)):
        return True, "us-remote-explicit"
    if "hybrid" in l:
        return False, "hybrid"
    is_gig = ("freelanc" in l or "part time" in l or "part-time" in l
              or "contractor" in l or "contract " in l)
    if is_gig and not allow_gig:
        if "contractor" in l or "contract " in l:
            return False, "contract"
        return False, "freelance/part-time"
    if "on-site" in l or "onsite" in l or "in-office" in l:
        # accept if also says remote
        if "remote" not in l:
            return False, "onsite"

    # Positive: explicit US remote phrasing
    for kw in US_REMOTE_POS:
        if kw in l:
            return True, "us-remote-explicit"

    # "Remote" alone — accept only if content gives US-only signal AND no hybrid
    if "remote" in l:
        if any(kw in c for kw in US_LOCATION_KEYWORDS) or any(kw in l for kw in US_LOCATION_KEYWORDS):
            if "hybrid" in c[:2000]:
                return False, "content says hybrid"
            return True, "remote+us-content"
        # Pure "remote" with no US signal — uncertain. For a gig we don't take the
        # benefit of the doubt (would surface non-US freelance reqs); require an
        # explicit US signal. Non-gig roles are still included and flagged.
        if is_gig:
            return False, "gig without US signal"
        return True, "remote-unspecified"

    # Location is a US city/state with no remote — skip (not fully remote)
    return False, "in-office location"


def is_offensive_role(title: str) -> bool:
    """Pentest / offensive-security role by TITLE — these get gig tolerance so a
    short-term engagement (resume bullet + seat time) can surface."""
    return bool(re.search(
        r"\bpen\s*test|\bpenetration test|\boffensive security|\bred team|"
        r"\b(?:attack|adversary) (?:simulation|emulation)",
        title.lower()))


def gig_flag(title: str, loc: str) -> str:
    """Annotation for a surfaced short-term pentest role, else ''."""
    blob = (title + " " + loc).lower()
    if "freelanc" in blob or "part time" in blob or "part-time" in blob:
        return "gig-freelance"
    if "contract" in blob:
        return "gig-contract"
    return ""


def is_clearance_required(title: str, content: str) -> str:
    """Hard-skip reason if the role is clearance-gated / gov-client work, else ''."""
    blob = (title + " " + content).lower()
    for pat in CLEARANCE_PATTERNS:
        if re.search(pat, blob):
            return pat.strip(r"\b")
    return ""


def federal_flag_reason(title: str, content: str) -> str:
    """Soft flag (us-citizen-only / DIB) to ANNOTATE but not drop, else ''."""
    blob = (title + " " + content).lower()
    for pat, label in FEDERAL_SOFT_PATTERNS:
        if re.search(pat, blob):
            return label
    return ""


def is_federal_flagged(title: str, content: str) -> str:
    """Back-compat: now means HARD-SKIP only (clearance-gated). Clearance-free
    citizenship/DIB roles are no longer dropped here — use federal_flag_reason."""
    return is_clearance_required(title, content)

# JD-content patterns that drop the role (responsibility/requirement side).
JD_DROP_PATTERNS = {
    # Night/overnight/rotating-shift work — hard drop. SOC alert-response and
    # plain "24/7" SOC-operating-model language is INTENTIONALLY allowed now
    # (day-shift SOC/analyst roles are wanted); only genuine off-hours shift
    # work is excluded.
    "night_shift": [
        r"\bnight shift\b", r"\bnights?\s+shift\b", r"\bovernight\b",
        r"\bgraveyard\b", r"\bswing shift\b",
        r"\b(2nd|second|3rd|third)\s+shift\b",
        r"\brotating shifts?\b", r"\brotational shift\b",
        r"\bshift work\b", r"\bshift[- ]based\b", r"\bshift schedule\b",
        r"\bweekend shift\b", r"\bwork(?:ing)?\s+nights?\b",
        r"\bwork(?:ing)?\s+(?:weekends|overnight)\b",
        r"\b24/7 shift\b", r"\bdupont schedule\b", r"\bpanama schedule\b",
        r"\bshifts?\b.{0,25}\b(?:overnight|night|weekend)s?\b",
    ],
    # DevSecOps / AppSec-in-the-pipeline — hard drop. This search targets
    # cybersecurity work (SOC, detection, IR, vuln mgmt, secops), not embedding
    # security into an engineering org's SDLC. Title filters can't catch these:
    # they post as plain "Security Engineer" (e.g. one scored 100%
    # on a generic title and was only DevSecOps once you read the body).
    # Deliberately NOT keyed on bare "code review" — that's a partial-coverage
    # skill in the example profile and appears in plenty of wanted roles.
    # NOTE on the first pattern: it requires devsecops TWICE, not once. Measured
    # over 348 security-titled roles: 23 of 34 JDs mentioned it exactly
    # once, always as a nice-to-have bullet ("Familiarity with DevSecOps practices")
    # inside real cybersecurity roles. A single mention is not the job; a repeated
    # one is. Titles are already handled — devsecops is out of TITLE_INCLUDE.
    "devsecops_primary": [
        r"(?s)\bdevsecops\b.*\bdevsecops\b",
        r"\bshift[- ]left\b",
        r"\bsecure sdlc\b",
        r"\bembed(?:ding)?\s+security\b.{0,40}\bsdlc\b",
        r"\bsecurity\b.{0,20}\b(?:into|across)\b.{0,30}\bsdlc\b",
        r"\bsecurity champion",
        r"\bsecurity[- ]by[- ]design\b",
        r"\bpaved road",
        r"\bsecure coding (?:guideline|standard|practice)s?\b",
    ],
    "macos_primary": [
        r"\bmac\s*os(?:\s+endpoint|\s+administration|\s+security)\b",
        r"\bsecuring\s+macos\b", r"\bmacos\s+expertise\b",
        r"\bjamf\b", r"\bmosyle\b", r"\bkandji\b",
    ],
    "blockchain": [
        r"\bsolidity\b", r"\bsmart[- ]contract\b", r"\bevm\b",
        r"\bweb3\b", r"\bweb 3\b", r"\bmetamask\b",
        r"\bon[- ]chain\b",
        r"\bblockchain (security|engineering|expertise)\b",
        r"\bcryptocurrency\s+(wallet|asset|exchange)\b",
        r"\bcrypto(graphic)?\s+key\s+manager\b",  # ConsenSys phrasing
    ],
    "mobile_security_primary": [
        r"\bdeep expertise in mobile application security\b",
        r"\bdeep mobile security expertise\b",
    ],
    "ruby_primary": [
        r"\bruby on rails (with|and)\b",
        r"\b(strong|expert|deep) (in |experience in )?ruby\b",
        r"\b\d+\+?\s*years.*ruby on rails\b",
    ],
    "go_primary": [
        r"\bproficient in go(lang)?\b",
        r"\bstrong (?:in |experience in )?go(lang)? (programming|engineering)\b",
        r"\b\d+\+?\s*years.*\bgo(lang)?\b.*(required|expert)\b",
    ],
    "java_primary": [
        r"\b\d+\+?\s*years.*\bjava\b.*(required|expert)\b",
        r"\b(strong|expert|deep) (?:in |experience in )?java\b",
    ],
    # (Org-embedded D&R/SIRT roles are allowed; night rotations still drop via night_shift.)
    "freelance_contract": [
        # Gig / contract / freelancer roles — this search targets full-time employment
        r"\bfreelancer? part[- ]?time\b",
        r"\b1099 contractor\b",
        r"\bcontractor role\b",
        r"\bcontract position\b",
        r"\bcontract-?to-?hire\b",
    ],
    "vuln_triage_primary": [
        r"\bidentify, triage,? and (provide remediation|remediate)\b",
        r"\btriage (and|,) (incidents|alerts|vulnerabilities)\b",
    ],
    # Strict remote: drop any on-site/hybrid/geo-lock.
    "not_fully_remote": [
        # hybrid WORK arrangement only — NOT "hybrid cloud/environment/infrastructure"
        r"\bhybrid\s+(work|working|schedule|role|position|model|setup|arrangement|remote|onsite|on-?site|in-?office|office)\b",
        r"\b(work|working|schedule|role|position)\s+(model\s+)?is\s+hybrid\b",
        r"\(hybrid\)",
        r"\bhybrid\b[^.]{0,25}(days?\s+(a|per)\s+week|in\s+(the\s+)?office)\b",
        r"\bon-?site (may be |is |will be )?required\b",
        r"\b(may be |required to )?work on-?site\b",
        r"\bin-?office (presence|days|requirement|\d)\b",
        r"\b\d+\s*days?\s*(a|per)\s*week\s*in\s*(the\s*)?office\b",
        r"\bcome into the office\b", r"\bcommuting distance\b",
        # in-office/region lock — but NOT a country-level "must reside in the US"
        # residency requirement, which a US-remote candidate satisfies.
        r"\bmust (be based|reside|be located|live) in\b(?!\s+(?:the\s+)?(?:u\.?s\.?a?\b|united states|america\b))",
        r"\bclient site\b", r"\bon client site\b",
    ],
    # Third-party staffing / consulting placement — you don't know the real
    # employer/client.
    "staffing_placement": [
        r"\bstaff augmentation\b", r"\bstaffing (agency|firm|solutions)\b",
        r"\bcontract-?to-?hire\b", r"\bw-?2 contract\b", r"\bc2c\b",
        r"\b(placed|placement) with (our|the|a) client\b",
        r"\bassigned to (a|the|our|one of our) client",
        r"\bdeployed to (a|the|our|client)\b",
        r"\bon behalf of our client\b", r"\bour client is (seeking|looking|hiring)\b",
        r"\bconsultant will be (placed|assigned|deployed)\b",
    ],
}

def jd_drop_reason(title: str, content: str) -> str:
    blob = (title + " " + content).lower()
    for label, pats in JD_DROP_PATTERNS.items():
        for pat in pats:
            if re.search(pat, blob):
                return f"{label}: {pat.strip(chr(92)+'b')}"
    return ""

# Positive automation signal — boosts fit score (lower is better, so subtract).
AUTOMATION_KEYWORDS = [
    "automation pipelines", "security automation", "soar",
    "tines", "torq", "cortex xsoar", "splunk soar",
    "build security tooling", "build internal tools",
    "automated workflows", "workflow automation",
    "evidence collection", "compliance automation",
    "grc automation", "rest api integrations",
    "scripting and automation", "automate vulnerability",
    "automate detection", "self-service security",
]

def automation_signal(title: str, content: str) -> int:
    """Number of automation positive-signal keywords found (capped at 5)."""
    blob = (title + " " + content[:6000]).lower()
    n = 0
    for kw in AUTOMATION_KEYWORDS:
        if kw in blob:
            n += 1
    return min(n, 5)

# ---------- requirement extraction + coverage scoring ----------

# Section headers we look for in JD content. Order matters — we collect
# bullets after the FIRST matched header, then keep collecting if we hit
# another reqs-flavored header within the next ~2500 chars.
REQ_SECTION_HEADERS = re.compile(
    r"(what you[’']ll bring|what we[’']re looking for|what we look for|"
    r"qualifications|requirements|about you|you have|minimum qualifications|"
    r"preferred qualifications|preferred experience|skills required|"
    r"required experience|required qualifications|you[’']?ll need|"
    r"basic qualifications)",
    re.I,
)

BOILERPLATE_PATTERNS = [
    r"\bequal opportunity\b",
    r"\bdo not discriminate\b",
    r"\baffirmative action\b",
    r"\bregardless of\b.*\b(race|color|religion|sex|gender|national origin|disability|veteran)\b",
    r"\bbase pay range\b|\bbase salary range\b|\bcompensation range\b|\bsalary range\b",
    r"\bwithin the range\b|\bspecific pay range\b|\bjob-related skills, experience\b",
    r"\bcompensation (?:information|reflects|displayed|may vary|determined|tailored)\b",
    r"\bnew hire pay rates\b|\bpublicly traded\b|\bnasdaq:\b|\bnyse:\b",
    r"\bif you require .* accommodation\b|\bcalifornia candidate privacy\b|\bprivacy notice\b",
    r"\bbenefits offerings\b|\bequity grant\b|\bbonus program\b|\bequity refresh\b",
    r"\b401\(k\)\b|\bmedical, vision\b|\bdisability insurance\b",
    r"\bnot eligible for relocation\b|\brelocation assistance\b",
    r"\bin-?person collaboration\b.*\bevery (\d+)?\s*(months?|weeks?)\b",
    r"\bpinflex\b|\bworking model\b",
    r"\bcriminal penalties\b|\blie detector\b",
    r"\bideal environment for work\b|\bday-to-day can vary\b",
    r"^requirements\.?$",
    r"^skills required for the role",
    r"\bplease read more about\b|\bplease visit our\b",
    r"\bpermanent\b\s*$|\bfull-?time\b\s*$|\bexempt\b\s*$|\bremote-?first\b\s*$",
    r"\blocation:\b",
    r"\bzone [a-c]:\b",   # comp zone disclosures
    r"\bgaming license\b.*\bcondition of employment\b",
    r"\bguide you through the process\b",
    r"\bjoin our team\b\s*$",
    r"\bregulated gaming company\b",
    r"\bdrive (smarter decisions|progress)\b|\bone bold step at a time\b",
]
BOILERPLATE_RE = re.compile("|".join(BOILERPLATE_PATTERNS), re.I)

def _is_boilerplate(text: str) -> bool:
    return bool(BOILERPLATE_RE.search(text))

def _bullets_from_html(chunk: str) -> list[str]:
    """Extract bullet texts. Works on HTML or plain text."""
    out = []
    # First try <li> extraction
    for m in re.finditer(r"<li[^>]*>(.*?)</li>", chunk, flags=re.DOTALL | re.I):
        text = _strip_html(m.group(1)).strip()
        if not (8 <= len(text) <= 600):
            continue
        if _is_boilerplate(text):
            continue
        out.append(text)
    if out:
        return out
    # Fallback: split plain-text into bullet-like lines
    plain = _strip_html(chunk)
    for line in re.split(r"(?:\n+|(?<=[\.\!])\s+(?=[A-Z]))", plain):
        line = line.strip(" •-*–·\t")
        if not (12 <= len(line) <= 400):
            continue
        if _is_boilerplate(line):
            continue
        out.append(line)
    return out

def extract_requirements(content: str) -> list[str]:
    """Pull requirement bullets from the JD's qualifications sections."""
    if not content:
        return []
    # Find all section header matches
    matches = list(REQ_SECTION_HEADERS.finditer(content))
    if not matches:
        # Fallback — return bullets from the first 3000 chars
        return _bullets_from_html(content[:3000])[:25]

    bullets = []
    seen = set()
    for m in matches:
        start = m.start()
        # Take ~2200 chars after each header
        chunk = content[start:start + 2200]
        for b in _bullets_from_html(chunk):
            key = b.lower().strip()
            if key in seen:
                continue
            seen.add(key)
            bullets.append(b)
            if len(bullets) >= 30:
                return bullets
    return bullets

def classify_requirement(line: str) -> str:
    """Return the capability tag a requirement maps to, or 'unknown'."""
    s = line.lower()
    for pat, tag in REQUIREMENT_PATTERNS:
        if re.search(pat, s):
            return tag
    return "unknown"

# Hard-bar patterns — JD-content phrases that mean the role is genuinely above
# your current level, regardless of how many other bullets matched. Any hit
# pushes the role to "Above your bar" tier (never Apply, never Stretch).
HARD_BAR_PATTERNS = [
    # Years floors: 5+ yrs of focused security is a blocker (above bar). 3-4 yrs is
    # NOT a hard drop — it classifies as three_four_yrs_secops
    # (bridgeable): adjacent experience can speak to it. Surfaces in the Reach tier.
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\b.{0,120}\b(application security|product security|appsec|prodsec|penetration testing|pentest|detection engineering|security engineering|cloud security|offensive security|infosec|information security|secops|corporate security)\b", "X+ yrs of focused security"),
    (r"\b(?:5|6|7|8|9|10)\s*\+?\s*years?\s+(?:hands-?on\s+)?(?:experience\s+)?(?:in|with|of)\s+(?:security|appsec|prodsec|pentest|penetration|detection|cloud security)\b", "X+ yrs in security"),
    (r"\b(?:3|4|5|6|7|8|9|10)\s*\+?\s*years?\b.{0,30}\b(staff|principal|tech lead|senior level)\b", "X+ yrs at staff/principal scope"),
    # OS internals + hardening (deeper than just having used the OS)
    (r"\binternals\b.{0,40}\b(hardening|security)\b", "OS internals + hardening expertise"),
    (r"\bproactive hardening\b", "proactive hardening expertise"),
    # Compiler / language design
    (r"\bcompilers?\s+(and\s+)?(design|theory)\b", "compiler design expertise"),
    # Building security tooling / detection capabilities at scale
    (r"\bdeveloping\s+(?:or\s+improving\s+)?vulnerability detection capabilit", "building vuln detection at scale"),
    (r"\bbuilding\s+(?:automated\s+)?(?:web\s+)?security testing\b", "building security testing platforms"),
    (r"\bbuild and (?:maintain|operate)\s+detection (?:tools|platforms|pipelines)\b", "building detection at scale"),
    (r"\bbenchmarks?\s+(?:that\s+test|of)\s+the efficacy of\b", "tool efficacy benchmarking"),
    # SAST/DAST/SCA tooling expertise (vendor-level)
    (r"\bsast\b.{0,5}\bdast\b.{0,5}\bsca\b", "SAST/DAST/SCA tooling expertise"),
    (r"\bproduct security tooling such as\b.{0,30}sast\b", "product security tooling expertise"),
    # Senior-flavored depth language
    (r"\bdeep\s+(expertise|understanding|knowledge)\s+(in|of)\b.{0,40}\b(security|cloud|application|pentest|appsec|prodsec|detection)\b", "deep domain expertise"),
    (r"\bextensive\s+experience\s+(in|with)\b.{0,40}\b(security|cloud|application|pentest|appsec|prodsec|detection)\b", "extensive domain experience"),
    (r"\bproven\s+(?:expertise|track record)\s+(?:in|with)\b.{0,40}\b(security|cloud|application|pentest|detection)\b", "proven security track record"),
    # Mentoring junior security engineers as primary expectation
    (r"\bmentor\s+(?:and\s+)?(?:support\s+)?junior\s+engineers?\b", "mentoring junior engineers"),
    (r"\braising\s+the\s+technical\s+bar\s+across\b", "raising technical bar"),
    # Lead/architect at primary level
    (r"\blead\b.{0,30}\b(threat modeling|security architecture|security initiatives|cross-?functional)\b", "lead security architecture"),
    (r"\barchitect\b.{0,40}\b(security solutions|security strategy|secure systems at scale)\b", "architect security at scale"),
    (r"\bdrive\s+(?:critical\s+)?security\s+(initiatives|strategy|architecture)\b", "drive security strategy"),
    # Kubernetes is required (remove if you have it)
    (r"\bkubernetes\b.{0,40}\b(required|expert|hands-?on|deep|strong)\b", "Kubernetes expertise"),
    (r"\bsecuring\s+kubernetes\b", "securing Kubernetes"),
    # Cloud security build at scale
    (r"\b(?:3|4|5|6|7|8|9|10)\s*\+?\s*years?\b.{0,40}\b(aws|gcp|azure|cloud)\b.{0,40}\b(security|build|architect)\b", "X+ yrs cloud security build"),
    (r"\bdesign,?\s+implement,?\s+and\s+maintain\s+secure\s+(aws|gcp|cloud)\b", "design/build secure cloud at scale"),
]
HARD_BAR_RE = [(re.compile(p, re.I), label) for p, label in HARD_BAR_PATTERNS]

def hard_bar_hits(content: str, allow_domain_depth: bool = False) -> list[str]:
    """Return labels for any hard-bar patterns matched. Empty list = within bar.

    allow_domain_depth: for offensive-security roles, don't bar on "deep
    understanding of application security / OWASP" — that's the pentest subject
    matter a newer pentester builds up through bug bounty / OWASP / CTF practice, not a
    seniority bar. The real bars (5+ yrs, Kubernetes, cloud-at-scale) still apply.
    """
    if not content:
        return []
    hits = []
    seen = set()
    for rx, label in HARD_BAR_RE:
        if label == "deep domain expertise" and allow_domain_depth:
            continue
        if rx.search(content) and label not in seen:
            seen.add(label)
            hits.append(label)
    return hits

# Tags you can claim from offensive/hacker experience — these BOOST a role
# (your edge), and gate the Reach tier.
OFFENSIVE_TAGS = {
    "bug_bounty", "penetration_testing", "owasp_top10", "burp_suite", "nmap",
    "kali_linux", "vuln_recon", "ctf", "tryhackme", "overthewire",
}

# For each bridgeable tag, the cheap proof artifact that closes the gap. Named on
# every Reach-tier role so each surfaced job tells you exactly what to go build.
PROOF_ARTIFACTS = {
    "aws_security_build": "cloud security — run a cloud pentest lab (flAWS/CloudGoat) + AWS security basics",
    "gcp_security_build": "cloud security — GCP security lab + IAM basics",
    "service_hardening": "publish a hardening writeup (CIS-benchmark a box, show before/after)",
    "siem_authoring": "publish Sigma/Suricata detection rules on GitHub",
    "detection_engineering": "publish detection rules + a short detection-logic writeup",
    "iam_idp": "do an IAM privesc lab (iam:PassRole / AWS) and write it up",
    "infra_as_code": "ship a small Terraform module on GitHub",
    "oscp_cert": "pursue the named cert (or note an in-progress date)",
    "three_four_yrs_secops": "frame bug bounty + security projects as the security years",
}

# Certs we don't hold. "or obtain within X" / willing-to-pursue → bridgeable;
# hard-mandatory with no obtain window → blocker; otherwise (a-plus/preferred) → bridgeable.
_CERT_OBTAIN_RE = re.compile(
    r"\bor\s+(?:obtain|acquire|earn|get)\b|within\s+\d+\s*(?:months?|days?|year)|"
    r"willing to (?:obtain|pursue|earn|get)|able to obtain|or equivalent", re.I)
_CERT_MANDATORY_RE = re.compile(
    r"\b(?:required|mandatory|must (?:have|hold|possess)|require[ds])\b", re.I)

def _cert_status(text: str) -> str:
    if _CERT_OBTAIN_RE.search(text):
        return "bridgeable"
    if _CERT_MANDATORY_RE.search(text):
        return "miss"        # genuine blocker
    return "bridgeable"      # listed as a plus / preferred — not a wall

def coverage(requirements: list[str]) -> dict:
    """Coverage vs RESUME_PROFILE. Statuses: have / partial / bridgeable / blocker.

    pct gives full credit for have, half credit for partial + bridgeable.
    Returns per-status counts plus the offensive-edge count and the set of
    bridgeable tags (for naming proof artifacts).
    """
    have = partial = bridgeable = blocker = unknown = edge = 0
    bridge_tags: list[str] = []
    breakdown = []
    for r in requirements:
        tag = classify_requirement(r)
        if tag == "unknown":
            unknown += 1
            breakdown.append(("⚪", r, "—"))
            continue
        status = RESUME_PROFILE.get(tag, "miss")
        # certs: status depends on whether the JD allows obtaining it later
        if tag == "oscp_cert":
            status = _cert_status(r)
        if status == "have":
            have += 1; mark = "✅"
            if tag in OFFENSIVE_TAGS:
                edge += 1
        elif status == "partial":
            partial += 1; mark = "⚠️"
        elif status == "bridgeable":
            bridgeable += 1; mark = "🟡"
            if tag not in bridge_tags:
                bridge_tags.append(tag)
        else:  # "miss" or "blocker"
            blocker += 1; mark = "⛔"
        breakdown.append((mark, r, tag))
    matched = have + partial + bridgeable + blocker
    if matched == 0:
        return {"pct": 0, "have": 0, "partial": 0, "bridgeable": 0, "blocker": 0,
                "unknown": unknown, "edge": 0, "bridge_tags": [], "breakdown": breakdown}
    pct = int(round(100 * (have + 0.5 * (partial + bridgeable)) / matched))
    return {"pct": pct, "have": have, "partial": partial, "bridgeable": bridgeable,
            "blocker": blocker, "unknown": unknown, "edge": edge,
            "bridge_tags": bridge_tags, "breakdown": breakdown}

# ---------- compensation parsing from JD ----------

COMP_REGEX = re.compile(
    r"\$?(\d{2,3}),?(\d{3})\s*(?:-|–|to)\s*\$?(\d{2,3}),?(\d{3})",
    re.IGNORECASE,
)

def extract_comp_from_text(text: str) -> str:
    if not text:
        return ""
    m = COMP_REGEX.search(text)
    if not m:
        return ""
    lo = int(m.group(1) + m.group(2))
    hi = int(m.group(3) + m.group(4))
    if 50_000 <= lo <= 500_000 and lo <= hi <= 600_000:
        return f"USD {lo:,}-{hi:,}"
    return ""


# ---------- posting age ----------
def posting_age_days(posted: str) -> int | None:
    """Whole days since a posting's ISO date, or None if unparseable. Tolerates
    'YYYY-MM-DD', full ISO with tz, and trailing 'Z'."""
    if not posted:
        return None
    s = posted.strip().replace("Z", "+00:00")
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    return max(0, delta.days)


# ---------- pay floor ----------
# Pay floor (set PAY_FLOOR to your own minimum). Roles that LIST a
# range topping out under the floor are dropped; roles with no listed pay are
# kept but flagged for manual verification (most good roles still meet it).
PAY_FLOOR = 50_000

_PAY_NUM_RE = re.compile(r"\$?\s*(\d{2,3})(?:,(\d{3})|(k))\b", re.I)


def comp_low(comp: str) -> int | None:
    """Lowest annual dollar figure in a comp string ('USD 80,000-100,000',
    '$80k-$100k'), or None if nothing parseable in a sane salary range."""
    if not comp:
        return None
    nums: list[int] = []
    for m in _PAY_NUM_RE.finditer(comp):
        whole, thou, k = m.group(1), m.group(2), m.group(3)
        n = int(whole) * 1000 if k else int(whole + thou)
        if 30_000 <= n <= 600_000:
            nums.append(n)
    return min(nums) if nums else None


def comp_high(comp: str) -> int | None:
    """Highest annual dollar figure in a comp string (top of the range), or None."""
    if not comp:
        return None
    nums: list[int] = []
    for m in _PAY_NUM_RE.finditer(comp):
        whole, thou, k = m.group(1), m.group(2), m.group(3)
        n = int(whole) * 1000 if k else int(whole + thou)
        if 30_000 <= n <= 600_000:
            nums.append(n)
    return max(nums) if nums else None


def pay_floor_status(comp: str, floor: int = PAY_FLOOR) -> tuple[str, int | None]:
    """('ok'|'below'|'unlisted', low_figure). Accept if the floor falls within (or
    below) the listed range — i.e. drop ONLY when the ENTIRE range tops out under
    the floor (high < floor). 'unlisted' → keep but flag for manual pay check.
    (Judged on the range's top, not its bottom.)"""
    low, high = comp_low(comp), comp_high(comp)
    if high is None:
        return "unlisted", None
    return ("ok" if high >= floor else "below"), low


# ---------- grow-in / trainability signal ----------
# Roles forgiving enough to start in and grow: they hire for trajectory and will
# train, rather than gating on skills you don't have yet. Higher score =
# more willing to take someone green.
_GROWIN_TITLE_RE = re.compile(
    r"\b(junior|jr\.?|associate|entry[- ]level|apprentice|trainee)\b"
    r"|\b(tier|level)\s*(1|i)\b"
    r"|\b(analyst|engineer|specialist)\s+(i|1)\b", re.I)

_GROWIN_JD_PATTERNS = [
    r"will train", r"we.?ll train", r"training (is )?provided", r"paid training",
    r"on[- ]the[- ]job training", r"we.?ll teach you",
    r"no (prior )?experience (is )?(necessary|required|needed)",
    r"entry[- ]level", r"early[- ]career", r"early in (your|their) career",
    r"\b0\s*[-–to]+\s*[23]\s*years?", r"\b1\s*[-–to]+\s*2\s*years?",
    r"up to (2|two) years", r"less than (2|3|two|three) years",
    r"eager to learn", r"willing(ness)? to learn", r"passion for learning",
    r"mentorship", r"you.?ll be mentored", r"mentor(ed|ing)? (you|junior|new|less)",
    r"grow your career", r"grow into (the|this|a)", r"room to grow",
    r"learn on the job", r"career chang", r"new to (security|cyber|the field)",
    r"recent grad", r"new grad", r"bootcamp", r"no degree required",
    r"foundational (knowledge|understanding|skills)",
    r"build (up )?your skills", r"develop your skills", r"strong desire to",
]
_GROWIN_JD_RE = re.compile("|".join(_GROWIN_JD_PATTERNS), re.I)


def growin_signal(title: str, content: str) -> tuple[int, list[str]]:
    """(score, sample_hits) — count distinct forgiving/grow-into-it signals in
    the title and JD body."""
    hits: list[str] = []
    if _GROWIN_TITLE_RE.search(title or ""):
        hits.append("entry-title")
    seen: set[str] = set()
    for m in _GROWIN_JD_RE.finditer(content or ""):
        frag = " ".join(m.group(0).lower().split())
        key = frag[:18]
        if key not in seen:
            seen.add(key)
            hits.append(frag)
    return len(hits), hits[:6]


# ---------- runner ----------

def fetch_smartrecruiters(slug: str) -> list[dict]:
    # Public posting API. Listing carries no JD body, so fetch each posting's
    # detail to get the description for scoring/filters.
    out: list[dict] = []
    offset = 0
    for _ in range(4):  # cap at ~400 postings
        url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}"
        data = json.loads(_get(url))
        content = data.get("content") or []
        if not content:
            break
        for p in content:
            pid = p.get("id")
            detail = {}
            if pid:
                try:
                    detail = json.loads(_get(
                        f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{pid}"))
                except Exception:
                    detail = {}
            merged = dict(p)
            merged["_detail"] = detail
            out.append(merged)
        total = data.get("totalFound") or 0
        offset += 100
        if offset >= total:
            break
    return out

def parse_smartrecruiters(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for p in raw:
        title = p.get("name") or ""
        loc = p.get("location") or {}
        parts = [x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x]
        loc_str = ", ".join(parts)
        if loc.get("remote"):
            loc_str = f"Remote - {loc_str}" if loc_str else "Remote"
        pid = p.get("id") or ""
        url = f"https://jobs.smartrecruiters.com/{slug}/{pid}" if pid else ""
        detail = p.get("_detail") or {}
        sections = (detail.get("jobAd") or {}).get("sections") or {}
        texts = [(sections.get(k) or {}).get("text") or ""
                 for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation")]
        content_text = _strip_html(" ".join(t for t in texts if t))
        posted = (p.get("releasedDate") or detail.get("releasedDate") or "")[:10]
        out.append(Job(vertical, company, title, loc_str, url, "", f"smartrecruiters:{slug}", content_text, posted))
    return out

def fetch_recruitee(slug: str) -> list[dict]:
    url = f"https://{slug}.recruitee.com/api/offers/"
    data = json.loads(_get(url))
    return data.get("offers", []) or []

def parse_recruitee(vertical: str, company: str, slug: str, raw: list[dict]) -> list[Job]:
    out = []
    for j in raw:
        title = j.get("title") or ""
        parts = [x for x in (j.get("city"), j.get("state_name") or j.get("state_code"), j.get("country")) if x]
        loc = ", ".join(parts) or (j.get("location") or "")
        if j.get("remote"):
            loc = f"Remote - {loc}" if loc else "Remote"
        url = j.get("careers_url") or j.get("careers_apply_url") or ""
        content_text = _strip_html((j.get("description") or "") + " " + (j.get("requirements") or ""))
        posted = (j.get("published_at") or j.get("created_at") or "")[:10]
        out.append(Job(vertical, company, title, loc, url, "", f"recruitee:{slug}", content_text, posted))
    return out

FETCHERS = {
    "greenhouse":      (fetch_greenhouse, parse_greenhouse),
    "lever":           (fetch_lever, parse_lever),
    "ashby":           (fetch_ashby, parse_ashby),
    "workday":         (fetch_workday, parse_workday),
    "smartrecruiters": (fetch_smartrecruiters, parse_smartrecruiters),
    "recruitee":       (fetch_recruitee, parse_recruitee),
}

def fetch_one(target):
    vertical, company, ats, slug_or_cfg = target
    fetch, parse = FETCHERS[ats]
    try:
        raw = fetch(slug_or_cfg)
    except urllib.error.HTTPError as e:
        return target, [], f"HTTP {e.code}"
    except Exception as e:
        return target, [], f"{type(e).__name__}: {e}"
    try:
        jobs = parse(vertical, company, slug_or_cfg, raw)
    except Exception as e:
        return target, [], f"parse error: {e}"
    return target, jobs, "ok"

def run(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    all_jobs: list[Job] = []
    log: list[str] = []

    active_targets = [t for t in TARGETS
                      if not is_blocked_company(t[1]) and not is_tier_blocked(t[1])]
    tier_skipped = sorted({t[1] for t in TARGETS if is_tier_blocked(t[1])})
    if tier_skipped:
        print(f"Tier-blocked companies (too big, skipped): {', '.join(tier_skipped)}\n")
    blocked = [t[1] for t in TARGETS if is_blocked_company(t[1])]
    if blocked:
        print(f"Blocked companies (skipped): {', '.join(sorted(set(blocked)))}\n")

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(fetch_one, t) for t in active_targets]
        for f in as_completed(futures):
            target, jobs, status = f.result()
            vertical, company, ats, _ = target
            log.append(f"  [{status:>10}] {vertical:8} {company:25} ({ats}) -> {len(jobs)} postings")
            all_jobs.extend(jobs)

    print("Source fetch:")
    for line in sorted(log):
        print(line)
    print(f"\nTotal raw postings: {len(all_jobs)}\n")

    # Title filter first — cheapest
    title_hits = [j for j in all_jobs if title_matches(j.title)]
    print(f"After title filter (security-engineering): {len(title_hits)}")

    # Same two gates gh_discover.score_posting applies, so the curated pass can't
    # surface what discovery would have dropped (they were missing here, which is
    # how Business Systems Analyst / Professional Services Consultant / Tax &
    # Compliance Analyst and a row of Senior titles reached the shortlist):
    #   1. broad TITLE_INCLUDE entries matching non-security title tracks, and
    #   2. Senior / III / Lead / Staff / Principal titles (~5 yrs implied).
    title_hits = [j for j in title_hits if has_security_context(j.title, j.description_text)]
    print(f"  After security-context gate (title must name security): {len(title_hits)}")
    title_hits = [j for j in title_hits if title_level(j.title)[0] <= 3]
    print(f"  After seniority gate (II / mid and below): {len(title_hits)}")

    # Enrich Workday-sourced hits with their JD content (small subset, parallel)
    workday_hits = [j for j in title_hits if j.source.startswith("workday:") and not j.description_text]
    if workday_hits:
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(fetch_workday_detail, j.source): j for j in workday_hits}
            for f in as_completed(futs):
                j = futs[f]
                try:
                    j.description_text = f.result() or ""
                except Exception:
                    j.description_text = ""
        print(f"  Enriched {len(workday_hits)} Workday postings with JD detail")

    # Location filter
    @dataclasses.dataclass
    class Surfaced:
        job: Job
        why_remote: str
        federal_flag: str
        comp_final: str
        level_num: int
        level_label: str
        years_min: int | None
        score: int
        auto_signal: int
        jd_drop: str

    surfaced: list[Surfaced] = []
    jd_dropped: list[Surfaced] = []
    for j in title_hits:
        ok, why = is_us_remote(j.location, j.description_text,
                               allow_gig=is_offensive_role(j.title))
        if not ok:
            continue
        fed = is_defense_company(j.company) or is_federal_flagged(j.title, j.description_text)
        drop = jd_drop_reason(j.title, j.description_text)
        comp_final = j.comp or extract_comp_from_text(j.description_text)
        lvl_n, lvl_label = title_level(j.title)
        yrs = years_required(j.description_text)
        auto = automation_signal(j.title, j.description_text)
        sc = fit_score(j.title, lvl_n, yrs, auto)
        rec = Surfaced(j, why, fed, comp_final, lvl_n, lvl_label, yrs, sc, auto, drop)
        if drop and not fed:
            jd_dropped.append(rec)
        else:
            surfaced.append(rec)

    print(f"After location filter (US-remote): {len(surfaced) + len(jd_dropped)}")
    print(f"  Dropped on JD content (night-shift/macOS/blockchain): {len(jd_dropped)}")

    # Federal split
    fits = [s for s in surfaced if not s.federal_flag]
    fed_flagged = [s for s in surfaced if s.federal_flag]
    print(f"  Non-federal (surfaced):      {len(fits)}")
    print(f"  Federal-flagged (excluded):    {len(fed_flagged)}\n")

    # ---- coverage scoring ----
    @dataclasses.dataclass
    class Scored:
        rec: object
        cov_pct: int
        cov_breakdown: list
        cov_have: int
        cov_partial: int
        cov_bridgeable: int
        cov_blocker: int
        cov_unknown: int
        cov_edge: int          # offensive-skill matches — your hacker edge
        bridge_tags: list      # bridgeable tags present → proof artifacts to name
        bar_hits: list         # hard-bar reasons; non-empty → role is above your level
        tier: str = ""

    scored: list = []
    above_bar: list = []   # roles dropped solely because of hard-bar hits
    for s in fits:
        reqs = extract_requirements(s.job.description_text)
        cov = coverage(reqs)
        pct = cov["pct"]
        bar = hard_bar_hits(s.job.description_text,
                            allow_domain_depth=is_offensive_role(s.job.title))

        # 5+ yr secops / OR-clause floors are genuine blockers (cheap secondary cap).
        # 3-4 yr floors are NOT capped here — they classify as bridgeable now.
        any_secops_floor = any(tag == "five_plus_yrs_secops"
                               for _, _, tag in cov["breakdown"])
        any_or_clause_floor = any(tag == "five_plus_yrs_eng_or_security"
                                  for _, _, tag in cov["breakdown"])
        if any_secops_floor or any_or_clause_floor:
            pct = min(pct, 49)

        rec = Scored(
            rec=s,
            cov_pct=pct,
            cov_breakdown=cov["breakdown"],
            cov_have=cov["have"],
            cov_partial=cov["partial"],
            cov_bridgeable=cov["bridgeable"],
            cov_blocker=cov["blocker"],
            cov_unknown=cov["unknown"],
            cov_edge=cov["edge"],
            bridge_tags=cov["bridge_tags"],
            bar_hits=bar,
        )
        if bar:
            above_bar.append(rec)
        else:
            scored.append(rec)

    # ---- tier assignment ----
    def assign_tier(x: "Scored") -> str:
        matched = x.cov_have + x.cov_partial + x.cov_bridgeable + x.cov_blocker
        denom = matched + x.cov_unknown
        confidence = (matched / denom) if denom else 0.0
        # Coverage-confidence guard: if we could classify too few of the role's
        # bullets, the % is untrustworthy — never Apply/Reach (kills the old
        # "2 matched bullets, 21 unmatched = 100%" inflation).
        if matched < 2 or confidence < 0.40:
            return "STRETCH" if x.cov_pct >= 50 else "PASS"
        # Years bar: a role demanding years well above your years of security experience
        # is never Apply/Reach, no matter how high skill coverage looks. Catches JDs
        # whose year floor is stated as a plain number (e.g. "10+ years") that didn't
        # register as a coverage blocker.
        if x.rec.years_min and x.rec.years_min >= 5:
            return "STRETCH" if x.cov_pct >= 50 else "PASS"
        # Apply: genuine fit — no blockers, no unproven bridgeable gaps, mid-or-below,
        # and no year floor beyond your reach.
        if (x.cov_pct >= 80 and x.cov_blocker == 0 and x.cov_bridgeable == 0
                and x.rec.level_num <= 4 and (not x.rec.years_min or x.rec.years_min <= 4)):
            return "APPLY"
        # Reach — bridgeable: gaps are all bridgeable (no blockers) AND you bring
        # attacker-edge. Surfaced with the proof artifact to close each gap.
        if (x.cov_blocker == 0 and x.cov_bridgeable >= 1 and x.cov_edge >= 1
                and x.rec.level_num <= 5):
            return "REACH"
        return "STRETCH" if x.cov_pct >= 50 else "PASS"

    for x in scored:
        x.tier = assign_tier(x)

    # Sort: edge-first within Reach; coverage-first elsewhere.
    scored.sort(key=lambda x: (-x.cov_pct, x.rec.score, x.rec.job.company))
    above_bar.sort(key=lambda x: (-x.cov_pct, x.rec.score, x.rec.job.company))

    apply_tier   = [x for x in scored if x.tier == "APPLY"]
    reach_tier   = [x for x in scored if x.tier == "REACH"]
    reach_tier.sort(key=lambda x: (-x.cov_edge, -x.cov_pct, x.rec.score))
    stretch_tier = [x for x in scored if x.tier == "STRETCH"]
    pass_tier    = [x for x in scored if x.tier == "PASS"]

    print(f"  Apply tier   (≥80%, no blockers/bridge, mid):  {len(apply_tier)}")
    print(f"  Reach tier   (bridgeable gaps + your edge):    {len(reach_tier)}")
    print(f"  Stretch tier (≥50%):                           {len(stretch_tier)}")
    print(f"  Pass tier    (<50%):                           {len(pass_tier)}")
    print(f"  Above-bar    (hard-bar hit, dropped):         {len(above_bar)}\n")

    # ---- CSV ----
    csv_path = out_dir / "matches.csv"
    with csv_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["tier", "coverage_pct", "have", "partial", "bridgeable",
                    "blocker", "edge", "bridge", "vertical", "company", "title",
                    "level", "years_min", "location", "comp", "remote_signal", "url"])
        for tier_label, tier_list in [("APPLY", apply_tier),
                                       ("REACH", reach_tier),
                                       ("STRETCH", stretch_tier),
                                       ("PASS", pass_tier)]:
            for x in tier_list:
                s = x.rec
                w.writerow([tier_label, x.cov_pct, x.cov_have, x.cov_partial,
                            x.cov_bridgeable, x.cov_blocker, x.cov_edge,
                            "; ".join(x.bridge_tags),
                            s.job.vertical, s.job.company, s.job.title,
                            s.level_label, s.years_min if s.years_min else "",
                            s.job.location, s.comp_final, s.why_remote, s.job.url])

    def render_role(x: "Scored", f) -> None:
        s = x.rec; j = s.job
        yrs = f"{s.years_min}+ yrs req" if s.years_min else "yrs n/a"
        comp = f" · **{s.comp_final}**" if s.comp_final else ""
        f.write(f"### {j.company} — {j.title}  ({x.cov_pct}% match)\n")
        f.write(f"- {s.level_label} · {yrs}{comp} · `{j.location}`\n")
        f.write(f"- Apply: {j.url}\n")
        f.write(f"- Coverage: {x.cov_have} ✅ have · {x.cov_partial} ⚠️ partial · "
                f"{x.cov_bridgeable} 🟡 bridgeable · {x.cov_blocker} ⛔ blocker · "
                f"{x.cov_unknown} ⚪ unmatched · {x.cov_edge}⚔️ edge\n")
        if x.bridge_tags:
            bridges = "; ".join(PROOF_ARTIFACTS.get(t, t) for t in x.bridge_tags)
            f.write(f"- **Bridge to close the gap:** {bridges}\n")
        if x.cov_breakdown:
            f.write("- Requirement breakdown:\n")
            # Show blockers, then bridgeable, then partial/have, then a few unknowns
            ranked = sorted(x.cov_breakdown,
                            key=lambda b: {"⛔":0,"🟡":1,"⚠️":2,"✅":3,"⚪":4}.get(b[0], 5))
            shown = 0
            for mark, text, tag in ranked:
                if mark == "⚪" and shown >= 12:
                    continue
                # Truncate long bullets
                t = text if len(text) <= 160 else text[:157] + "…"
                tag_part = f" *({tag})*" if tag != "—" else ""
                f.write(f"  - {mark} {t}{tag_part}\n")
                shown += 1
        f.write("\n")

    # ---- main matches.md (Apply + Stretch only) ----
    md_path = out_dir / "matches.md"
    with md_path.open("w") as f:
        f.write("# Security-engineering matches — resume-fit-ranked\n\n")
        f.write(f"_Run produced **{len(apply_tier)} Apply** + **{len(reach_tier)} Reach** + "
                f"**{len(stretch_tier)} Stretch** roles. "
                f"Pass: {len(pass_tier)} (in `pass_audit.md`). "
                f"Above your bar: {len(above_bar)} (in `above_bar.md`). "
                f"Federal-flagged: {len(fed_flagged)}._\n\n")
        f.write("Coverage marks: ✅ have · ⚠️ partial · 🟡 bridgeable (learnable fast via your hacker edge — proof artifact named) · ⛔ blocker (genuine gap) · ⚔️ edge (offensive-skill matches).\n")
        f.write("**Apply** = ≥80%, no blockers, no bridgeable gaps, mid-or-below. **Reach — bridgeable** = no blockers, gaps are all bridgeable AND you bring attacker-edge; each gap shows the cheap proof artifact to close it.\n\n")

        if apply_tier:
            f.write(f"## Apply tier — {len(apply_tier)} roles\n\n")
            for x in apply_tier:
                render_role(x, f)
        else:
            f.write("## Apply tier — 0 roles\n\n"
                    "_No roles met the strict bar (≥80%, no blockers, no bridgeable gaps, mid-or-below). See Reach below — those are within your edge once you build the named proof._\n\n")

        if reach_tier:
            f.write(f"## Reach — bridgeable — {len(reach_tier)} roles (your edge + a gap to prove)\n\n")
            f.write("_No hard blockers. Gaps are all bridgeable and you bring offensive skills the JD values. Build the named proof artifact and you're competitive._\n\n")
            for x in reach_tier:
                render_role(x, f)

        if stretch_tier:
            f.write(f"## Stretch tier — {len(stretch_tier)} roles with 50%+ coverage (gaps shown)\n\n")
            for x in stretch_tier:
                render_role(x, f)

        if fed_flagged:
            f.write("---\n\n## Federal-flagged (excluded)\n\n")
            for s in fed_flagged:
                f.write(f"- {s.job.company} — {s.job.title} — flagged: `{s.federal_flag}` — {s.job.url}\n")
        if jd_dropped:
            f.write("\n---\n\n## Dropped on JD content — on-call / macOS / blockchain / stack\n\n")
            for s in jd_dropped:
                f.write(f"- {s.job.company} — {s.job.title} — drop: `{s.jd_drop}` — {s.job.url}\n")

    # ---- above_bar.md: roles thematically aligned but requiring depth you don't have yet ----
    above_path = out_dir / "above_bar.md"
    with above_path.open("w") as f:
        f.write("# Above your current bar — roles dropped because of explicit JD requirements\n\n")
        f.write(f"_{len(above_bar)} roles. These look thematically aligned (security engineering / pentest / detection) but the JD lists specific requirements that genuinely don't match your resume yet (X+ years of focused security, OS internals + hardening, build vendor-grade tooling, deep AppSec, mentor junior engineers, Kubernetes required, etc.)._\n\n")
        f.write("_Surfaced for transparency. Revisit after you build the missing experience or get OSCP / similar certs._\n\n")
        for x in above_bar:
            j = x.rec.job
            f.write(f"### {j.company} — {j.title}  ({x.cov_pct}% match)\n")
            f.write(f"- {x.rec.level_label} · `{j.location}`\n")
            f.write(f"- URL: {j.url}\n")
            f.write(f"- **Above-bar reasons** ({len(x.bar_hits)}):\n")
            for reason in x.bar_hits:
                f.write(f"  - ❌ {reason}\n")
            f.write("\n")

    # ---- pass_audit.md (Pass tier; for transparency only) ----
    pass_path = out_dir / "pass_audit.md"
    with pass_path.open("w") as f:
        f.write("# Pass tier — roles that fell below 50% coverage\n\n")
        f.write(f"_{len(pass_tier)} roles. Surfaced for audit only — not recommended to apply._\n\n")
        for x in pass_tier:
            render_role(x, f)

    print(f"Wrote {csv_path}")
    print(f"Wrote {md_path}")
    print(f"Wrote {pass_path}")

if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "out"
    run(out)
