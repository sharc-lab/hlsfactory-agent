"""LLM token usage and cost for one paper, from pi's session files and OpenRouter billing.

pi writes one JSONL session per run under run_area/.pi/sessions/. Each assistant message carries
`usage` = {input, output, cacheRead, cacheWrite, totalTokens, cost: {..., total}} and the
OpenRouter `responseId`. run_area is wiped before each attempt, so every session there belongs
to the latest attempt.

pi's `cost` comes from its own price table and is NOT what OpenRouter bills: on the 31-paper
run it was ~2x low, mostly because its cached-input price is far below the providers' (and
OpenRouter routes each call to one of several providers whose prices differ ~5x). So the cost
we report is the billed `total_cost` per call from OpenRouter's /generation endpoint; pi's
number is kept as `pi_cost_usd` and used only for calls whose lookup failed (those papers
are looked up again by refresh_billed_cost the next time the outputs are written).
"""

import json
import time
from pathlib import Path

import requests

TOKEN_KEYS = ("input", "output", "cacheRead", "cacheWrite")
GENERATION_URL = "https://openrouter.ai/api/v1/generation"


def empty_usage() -> dict:
    return {**{k: 0 for k in TOKEN_KEYS}, "total_tokens": 0, "llm_calls": 0,
            "pi_cost_usd": 0.0, "cost_usd": 0.0, "cost_source": "pi_estimate"}  # fmt: skip


def _assistant_usages(sessions_dir: Path):
    for f in sorted(Path(sessions_dir).glob("*.jsonl")):
        for line in f.read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a truncated last line if pi was killed mid-write
            msg = entry.get("message") if isinstance(entry, dict) else None
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                yield msg


def fetch_billed_cost(response_id: str, api_key: str, session=None, tries: int = 6) -> float | None:
    """OpenRouter's billed USD for one generation, or None if it cannot be looked up.

    Stats can lag the response by 10+ seconds, so a 404 is retried (waits up to ~30 s in total).
    A paper left `partial` is looked up again the next time the outputs are written.
    """
    http = session or requests
    for attempt in range(tries):
        try:
            r = http.get(GENERATION_URL, params={"id": response_id},
                         headers={"Authorization": f"Bearer {api_key}"}, timeout=30)  # fmt: skip
            if r.status_code == 200:
                cost = (r.json().get("data") or {}).get("total_cost")
                return float(cost) if cost is not None else None
            if r.status_code not in (404, 429) and r.status_code < 500:
                return None
        except (requests.RequestException, ValueError):
            pass
        if attempt < tries - 1:
            time.sleep(2 * (attempt + 1))
    return None


def session_usage(sessions_dir: Path, api_key: str | None = None) -> dict | None:
    """Summed usage over all sessions in sessions_dir; None if there is no session file.

    With api_key, each call's cost is looked up on OpenRouter (cost_source "openrouter", or
    "partial" when some lookups failed and pi's estimate fills in for those calls).
    """
    msgs = list(_assistant_usages(sessions_dir))
    if not msgs and not any(Path(sessions_dir).glob("*.jsonl")):
        return None
    u = empty_usage()
    billed, missing = 0.0, 0
    http = requests.Session() if api_key else None
    for msg in msgs:
        usage = msg["usage"]
        u["llm_calls"] += 1
        for k in TOKEN_KEYS:
            u[k] += int(usage.get(k) or 0)
        u["total_tokens"] += int(usage.get("totalTokens") or 0)
        pi_cost = float((usage.get("cost") or {}).get("total") or 0)
        u["pi_cost_usd"] += pi_cost
        if api_key:
            rid = msg.get("responseId")
            cost = fetch_billed_cost(rid, api_key, http) if rid else None
            if cost is None:
                missing += 1
                cost = pi_cost
            billed += cost
    u["pi_cost_usd"] = round(u["pi_cost_usd"], 6)
    if api_key:
        u["cost_usd"] = round(billed, 6)
        u["cost_source"] = "partial" if missing else "openrouter"
        u["billed_lookups_failed"] = missing
    else:
        u["cost_usd"] = u["pi_cost_usd"]
    return u


def paper_sessions_dir(run_dir: Path, paper_id: str) -> Path:
    return Path(run_dir) / "work" / paper_id / "run_area" / ".pi" / "sessions"


def refresh_billed_cost(run_dir: Path, results: list[dict], api_key: str | None) -> int:
    """Look up the billed cost again for papers whose lookup failed or never ran (cost_source
    other than "openrouter"), e.g. because OpenRouter's stats lagged at the end of a run.
    Writes the updated papers/<id>.json back. Returns how many results were updated."""
    if not api_key:
        return 0
    n = 0
    for r in results:
        u = r.get("usage")
        if not u or u.get("cost_source") == "openrouter":
            continue
        new = session_usage(paper_sessions_dir(run_dir, r["paper_id"]), api_key)
        if new is None:
            continue
        r["usage"] = new
        out = Path(run_dir) / "papers" / f"{r['paper_id']}.json"
        if out.exists():
            out.write_text(json.dumps(r, indent=2))
        n += 1
    return n


def total_usage(results: list[dict]) -> dict:
    t = empty_usage()
    t["papers_with_usage"] = 0
    sources = set()
    for r in results:
        u = r.get("usage")
        if not u:
            continue
        t["papers_with_usage"] += 1
        sources.add(u["cost_source"])
        for k in (*TOKEN_KEYS, "total_tokens", "llm_calls"):
            t[k] += u.get(k, 0)
        t["cost_usd"] += u.get("cost_usd", 0.0)
        t["pi_cost_usd"] += u.get("pi_cost_usd", 0.0)
    t["cost_usd"] = round(t["cost_usd"], 4)
    t["pi_cost_usd"] = round(t["pi_cost_usd"], 4)
    t["cost_source"] = sources.pop() if len(sources) == 1 else ("mixed" if sources else "none")
    return t
