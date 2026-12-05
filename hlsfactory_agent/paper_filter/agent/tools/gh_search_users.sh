#!/usr/bin/env bash
# GitHub user search by real name (counts against the repo-search budget: same search API).
# usage: gh_search_users.sh "<Full Name>" [per_page]
# Searches `fullname:"<Full Name>"`. Do not add affiliation words: they usually match nothing.
# Returns candidate logins only; check a candidate's profile (name, company, bio, blog) with
# tools/gh_api.sh "users/<login>" before using its repos.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
q=$(jq -rn --arg n "$1" '"fullname:\"" + $n + "\"" | @uri')
"$here/gh_api.sh" "search/users?q=$q&per_page=${2:-5}" | jq 'if .items then
  {total_count, items: [.items[] | {login, type}]} else . end'
