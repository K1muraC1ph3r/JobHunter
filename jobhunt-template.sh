#!/usr/bin/env bash
# ==============================================================================
# jobhunt-template.sh
#
# Pull job postings from Greenhouse, Lever, and Ashby public ATS APIs, then
# filter them down to roles that actually match what you want.
#
# How to use this template:
#   1. Build a companies.txt with one entry per line in the form:
#        greenhouse:airbnb
#        lever:netflix
#        ashby:openai
#      (the slug is the company's identifier on that ATS — usually visible in
#      their careers-page URL). Lines starting with # are treated as comments.
#   2. Edit the regex blocks in the CONFIG section below to match the kind of
#      role you're hunting for. Every pattern is a case-insensitive POSIX ERE.
#   3. Run it:
#        ./jobhunt-template.sh                       # uses defaults
#        ./jobhunt-template.sh mylist.txt out.txt skipped.txt
#
# Output:
#   - results.txt   matching roles, grouped by company
#   - skipped.txt   companies whose ATS feed was unreachable or empty
#
# Requirements: bash, curl, jq, grep, sed (all standard on Linux/macOS).
#
# ------------------------------------------------------------------------------
# Responsible use — please read before running.
#
# This script consumes the PUBLIC, DOCUMENTED job-board APIs that Greenhouse,
# Lever, and Ashby provide so that listings can be syndicated to candidates and
# aggregators. Used at a sensible cadence with a hand-curated company list, it
# is well within normal use of those APIs.
#
# Do NOT:
#   - Run this on a tight loop (every few seconds/minutes). Once or twice a day
#     against a curated list is plenty for a personal job hunt.
#   - Wrap it in a service that scans hundreds or thousands of boards
#     continuously without first reading each ATS provider's API terms.
#   - Redistribute the fetched listings commercially, or as your own dataset,
#     without permission from the ATS provider and the listing companies.
#   - Strip or remove this notice when sharing the script.
#
# Do:
#   - Treat the APIs the same way you'd treat any free public service — be a
#     polite client, fail gracefully, don't retry-storm.
#   - Curate companies.txt by hand. The point is finding roles that fit you,
#     not building an aggregator.
#
# These endpoints exist because companies want their job posts seen. Don't
# give the ATS providers a reason to lock them down.
# ==============================================================================

set -uo pipefail

# ------------------------------------------------------------------------------
# Arguments — override the default file paths positionally if you want.
# ------------------------------------------------------------------------------
COMPANIES_FILE="${1:-companies.txt}"
RESULTS_FILE="${2:-results.txt}"
SKIPPED_FILE="${3:-skipped.txt}"

# ==============================================================================
# CONFIG — edit everything in this block to match your search.
# Each variable is a regex used with `grep -iE` (case-insensitive, extended).
# Use `\b` for word boundaries and `|` to separate alternatives.
# ==============================================================================

# ---- Job title filters -------------------------------------------------------
# TITLE_INCLUDE: at least one of these phrases must appear in the title.
#                If none match, the role is skipped.
TITLE_INCLUDE='security engineer|security automation|security operations engineer|pentester|ethical hacker|junior pentester|junior ethical hacker|secops engineer|vulnerability management|soc engineer|detection engineer|incident response engineer|product security|application security|appsec engineer|security software engineer|security infrastructure engineer'

# TITLE_EXCLUDE: drop the role if any of these appear in the title. Useful for
#                stripping out levels you can't apply to (Staff/Principal),
#                non-IC roles (Manager/Director), or unrelated departments.
TITLE_EXCLUDE='\bstaff\b|\bprincipal\b|\bdirector\b|head of|^vp |senior staff|\bmanager\b|^lead | lead$|\bintern\b|\bspecialist\b|^architect|\banalyst\b|marketing|\bsales\b|recruiter|\blegal\b|^solutions'

# ---- Location filters --------------------------------------------------------
# LOCATION_INCLUDE: keep only roles whose location string matches one of these.
LOCATION_INCLUDE='remote|distributed|anywhere|united states|\busa\b|\bus\b'

# LOCATION_EXCLUDE: drop roles in places you can't or won't work. Covers both
#                   work modes (hybrid, on-site) and geographies.
LOCATION_EXCLUDE='hybrid|in.office|on.site|onsite|canada|vancouver|toronto|montreal|ottawa|calgary|edmonton|quebec|manitoba|alberta|saskatchewan|ontario|\bbc\b|\bca\b|united kingdom|\buk\b|emea|apac|singapore|tokyo|tel aviv|israel|germany|france|netherlands|brazil|\bindia\b|spain|portugal|poland|romania|mexico'

# ---- Job-description hard disqualifiers --------------------------------------
# Any match in the JD text causes the role to be dropped silently.
# Treat these as deal-breakers — things you'd never accept regardless of fit.

# Federal / clearance work — drop if you don't hold (and don't want) clearance.
JD_DROP_FEDERAL='fedramp|govcloud|department of defense|\bdod\b|federal contract|federal client|federal customer|us citizen|citizenship|security clearance|public trust|secret clearance|top secret|cleared personnel'

# On-call / pager rotation — drop if you don't want 24/7 responsibility.
JD_DROP_ONCALL='\bon[- ]?call\b|24/7|24x7|pager rotation|page rotation|off.hours support|after.hours support'

# Years-of-experience gate — drops anything asking for 4+ years (or higher).
# 3 / 3+ years passes through. Tune the digit class to match your floor.
JD_DROP_HIGH_YOE='\b[4-9][0-9]*\+?\s*(years?|yrs?)\b'

# "Expertise" / "expert" / "deep" framed as a hard requirement.
# We strip aspirational uses ("opportunity to become an expert") in the main
# loop before applying this regex, so only requirements should trip it.
JD_DROP_EXPERTISE='\bexpertise (in|with|on|of)|deep expertise|extensive expertise|\bexpert (in|with|level)|\bexpert\s+(understanding|knowledge)|deep (knowledge|experience|understanding) of|extensive (experience|knowledge) (in|with|of)|advanced knowledge of'

# Programming-language gating — drops roles where a language you don't write
# is the primary stack or a stated requirement. Edit the language list to
# match what you DON'T want; remove this filter entirely if you're flexible.
JD_DROP_LANGUAGE='\b(uses|we use|written in|built (in|on|with)|stack (is|includes)|primary language is|coded in|codebase is)\s+(golang|\bgo\b|\brust\b|\bruby\b|\bjava\b|\bkotlin\b|c#|\.net|c\+\+|elixir|scala)\b|(golang|\brust\b|\bruby\b|\bkotlin\b|c#|elixir|scala)\s+(developer|programmer|engineer)\b|fluency (in|with)\s+(golang|\bgo\b|\brust\b|\bruby\b|\bjava\b|\bkotlin\b|c#|elixir|scala)\b|(golang|\brust\b|\bruby\b|\bkotlin\b|c#|elixir|scala)[^.]{0,30}(is required|are required|experience required|required)'

# ---- Job-description soft flags ----------------------------------------------
# Soft flags do NOT drop the role. They tag it in the output so you can spot
# concerns before clicking through (e.g., "this role expects mentorship").
JD_FLAG_LEADERSHIP='\bmentor|technical leadership|technical direction|set technical direction|provide leadership'
JD_FLAG_CUSTOMER_FACING='customer questionnaire|customer.facing|sales support|\brfp\b|\bddq\b|speaking engagement|conference talk|\bpodcast'
JD_FLAG_HYBRID_HINT='commuting distance|come into the office|in.office presence'

# ==============================================================================
# END CONFIG — you shouldn't need to edit below this line for normal tuning.
# ==============================================================================

# ------------------------------------------------------------------------------
# fetch_board: download the raw JSON feed for one company from one ATS.
#   $1 ats provider (greenhouse|lever|ashby)
#   $2 board slug (the company identifier on that ATS)
#   $3 output path for the raw JSON
# Returns non-zero on unsupported provider or curl failure.
# ------------------------------------------------------------------------------
fetch_board() {
  local ats_provider="$1" board_slug="$2" output_path="$3"
  case "$ats_provider" in
    greenhouse) curl -sS -m 25 -o "$output_path" "https://boards-api.greenhouse.io/v1/boards/$board_slug/jobs?content=true" ;;
    lever)      curl -sS -m 25 -o "$output_path" "https://api.lever.co/v0/postings/$board_slug?mode=json" ;;
    ashby)      curl -sS -m 25 -o "$output_path" "https://api.ashbyhq.com/posting-api/job-board/$board_slug" ;;
    *)          return 1 ;;
  esac
}

# ------------------------------------------------------------------------------
# parse_board: turn the raw JSON into TSV rows of `title \t location \t url \t description`.
# Each ATS shapes its payload differently, so we have one jq expression per
# provider. Errors are swallowed so a malformed feed doesn't abort the run.
# ------------------------------------------------------------------------------
parse_board() {
  local ats_provider="$1" input_path="$2"
  case "$ats_provider" in
    greenhouse)
      jq -r '.jobs[] | [.title, (.location.name // ""), .absolute_url, (.content // "")] | @tsv' "$input_path" 2>/dev/null
      ;;
    lever)
      jq -r '.[] | [.text, (.categories.location // ""), .hostedUrl, ((.descriptionPlain // "") + " " + ((.lists // []) | map((.text // "") + " " + (.content // "")) | join(" ")) + " " + (.additionalPlain // ""))] | @tsv' "$input_path" 2>/dev/null
      ;;
    ashby)
      jq -r '.jobs[] | select(.isListed != false) | [.title, (.location // ""), .jobUrl, (.descriptionHtml // "")] | @tsv' "$input_path" 2>/dev/null
      ;;
  esac
}

# ------------------------------------------------------------------------------
# strip_html: collapse HTML tags and common entities into plain text so the
# JD regex filters operate on readable content rather than markup.
# ------------------------------------------------------------------------------
strip_html() {
  sed -E 's/&lt;/</g; s/&gt;/>/g; s/<[^>]+>/ /g; s/&nbsp;/ /g; s/&amp;/\&/g; s/&#39;/'\''/g; s/&quot;/"/g; s/  +/ /g'
}

# ------------------------------------------------------------------------------
# Main loop. Truncate output files, then walk companies.txt one line at a time.
# ------------------------------------------------------------------------------
: > "$RESULTS_FILE"
: > "$SKIPPED_FILE"
matched_role_count=0

while IFS= read -r company_line; do
  # Skip blank lines and # comments in the input file.
  case "$company_line" in ''|\#*) continue ;; esac

  ats_provider="${company_line%%:*}"
  board_slug="${company_line#*:}"
  raw_json_path="/tmp/jobhunt-${ats_provider}-${board_slug//\//_}.json"

  # If the feed is unreachable or empty, log it and move on.
  if ! fetch_board "$ats_provider" "$board_slug" "$raw_json_path" || [ ! -s "$raw_json_path" ]; then
    echo "$company_line | fetch_failed_or_empty" >> "$SKIPPED_FILE"
    continue
  fi

  board_has_match=0
  while IFS=$'\t' read -r title location url description; do
    [ -z "${title:-}" ] && continue

    # --- Title gate ---
    printf '%s' "$title" | grep -qiE "$TITLE_INCLUDE" || continue
    printf '%s' "$title" | grep -qiE "$TITLE_EXCLUDE" && continue

    # --- Location gate ---
    printf '%s' "$location" | grep -qiE "$LOCATION_INCLUDE" || continue
    printf '%s' "$location" | grep -qiE "$LOCATION_EXCLUDE" && continue

    # --- JD hard disqualifiers ---
    description_clean=$(printf '%s' "$description" | strip_html)
    printf '%s' "$description_clean" | grep -qiE "$JD_DROP_FEDERAL"   && continue
    printf '%s' "$description_clean" | grep -qiE "$JD_DROP_ONCALL"    && continue
    printf '%s' "$description_clean" | grep -qiE "$JD_DROP_LANGUAGE"  && continue
    printf '%s' "$description_clean" | grep -qiE "$JD_DROP_HIGH_YOE"  && continue

    # Aspirational mentions of "expert" ("opportunity to become an expert",
    # "you'll grow into an expert") shouldn't disqualify the role, so we mask
    # those phrases out before applying the expertise hard-drop.
    printf '%s' "$description_clean" \
      | sed -E 's/(become|grow|growing|build up|build your|develop your|you.ll|you will|opportunity to|chance to)[^.]{0,80}(expert(ise)?)/PERKS_REDACTED/gi' \
      | grep -qiE "$JD_DROP_EXPERTISE" && continue

    # --- JD soft flags (informational, do not drop) ---
    flags=""
    printf '%s' "$description_clean" | grep -qiE "$JD_FLAG_LEADERSHIP"      && flags="$flags leadership"
    printf '%s' "$description_clean" | grep -qiE "$JD_FLAG_CUSTOMER_FACING" && flags="$flags customer-facing"
    printf '%s' "$description_clean" | grep -qiE "$JD_FLAG_HYBRID_HINT"     && flags="$flags hybrid-language"

    # Print a per-company header the first time a role from that company passes.
    if [ "$board_has_match" = "0" ]; then
      printf '\n=== %s ===\n' "$company_line" >> "$RESULTS_FILE"
      board_has_match=1
    fi
    printf -- '- %s [%s]\n  %s\n  flags:%s\n' \
      "$title" "$location" "$url" "${flags:- none}" >> "$RESULTS_FILE"
    matched_role_count=$((matched_role_count + 1))
  done < <(parse_board "$ats_provider" "$raw_json_path")
done < "$COMPANIES_FILE"

echo "Done. $matched_role_count roles in $RESULTS_FILE; $(wc -l < "$SKIPPED_FILE") boards skipped."
