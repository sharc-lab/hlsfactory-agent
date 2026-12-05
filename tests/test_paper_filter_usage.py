import json

import hlsfactory_agent.paper_filter.usage as usage_mod

from hlsfactory_agent.paper_filter.outputs import build_outputs
from hlsfactory_agent.paper_filter.report import build_report
from hlsfactory_agent.paper_filter.usage import fill_missing_usage, session_usage, total_usage


def _msg(inp, out, cache, cost, rid=None):
    return {"type": "message", "message": {"role": "assistant", "responseId": rid, "usage": {
        "input": inp, "output": out, "cacheRead": cache, "cacheWrite": 0,
        "totalTokens": inp + out + cache, "cost": {"total": cost}}}}


def write_session(d, entries, name="s.jsonl", tail=""):
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("".join(json.dumps(e) + "\n" for e in entries) + tail)


def test_session_usage_sums_assistant_messages(tmp_path):
    d = tmp_path / "sessions"
    write_session(d, [
        {"type": "session", "id": "x"},
        {"type": "message", "message": {"role": "user", "content": "hi"}},
        _msg(100, 10, 0, 0.001),
        _msg(20, 5, 80, 0.0002),
    ], tail='{"type": "message", "mess')  # truncated last line is skipped
    u = session_usage(d)
    assert u["llm_calls"] == 2
    assert (u["input"], u["output"], u["cacheRead"]) == (120, 15, 80)
    assert u["total_tokens"] == 215
    assert abs(u["cost_usd"] - 0.0012) < 1e-9


def test_session_usage_none_without_sessions(tmp_path):
    assert session_usage(tmp_path / "missing") is None
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "s.html").write_text("<html>")  # export, not a session
    assert session_usage(tmp_path / "empty") is None


def test_backfill_totals_and_report(tmp_path):
    run = tmp_path / "run"
    write_session(run / "work" / "p1" / "run_area" / ".pi" / "sessions", [_msg(1000, 100, 0, 0.5)])
    base = {"status": "ok", "outcome": "not_found", "repos": [], "title": "T"}
    results = [
        {**base, "paper_id": "p1"},  # old result: no usage key, backfilled from the session
        {**base, "paper_id": "p2", "usage": {**session_usage(
            run / "work" / "p1" / "run_area" / ".pi" / "sessions"), "cost_usd": 0.25}},
        {**base, "paper_id": "p3", "usage": None},  # e.g. dry run / agent never started
    ]
    fill_missing_usage(run, results)
    assert results[0]["usage"]["cost_usd"] == 0.5
    t = total_usage(results)
    assert t["papers_with_usage"] == 2 and t["cost_usd"] == 0.75 and t["input"] == 2000

    stats = build_outputs(run, results)
    assert stats["llm_usage"]["cost_usd"] == 0.75
    summary = (run / "summary.csv").read_text().splitlines()
    assert summary[0].endswith("llm_cost_usd,llm_tokens") and summary[1].endswith("0.5,1100")
    report = build_report(run, results, stats).read_text()
    assert "$0.75 for 2 papers" in report and "mean $0.3750" in report


class FakeResp:
    def __init__(self, status, cost=None):
        self.status_code, self._cost = status, cost

    def json(self):
        return {"data": {"total_cost": self._cost}}


def test_billed_cost_from_openrouter(tmp_path, monkeypatch):
    billed = {"gen-1": 0.004, "gen-2": 0.006}
    def fake_get(self, url, params, headers, timeout):
        assert headers["Authorization"] == "Bearer k"
        rid = params["id"]
        return FakeResp(200, billed[rid]) if rid in billed else FakeResp(400)

    monkeypatch.setattr(usage_mod.requests.Session, "get", fake_get)
    monkeypatch.setattr(usage_mod.time, "sleep", lambda s: None)
    d = tmp_path / "sessions"
    write_session(d, [_msg(100, 10, 0, 0.001, "gen-1"), _msg(100, 10, 900, 0.002, "gen-2")])
    u = session_usage(d, api_key="k")
    assert u["cost_source"] == "openrouter" and abs(u["cost_usd"] - 0.01) < 1e-9
    assert abs(u["pi_cost_usd"] - 0.003) < 1e-9

    # a failed lookup falls back to pi's number for that call and marks the paper "partial"
    write_session(d, [_msg(100, 10, 0, 0.001, "gen-1"), _msg(1, 1, 0, 0.0005, "gen-bad")])
    u = session_usage(d, api_key="k")
    assert u["cost_source"] == "partial" and u["billed_lookups_failed"] == 1
    assert abs(u["cost_usd"] - 0.0045) < 1e-9


def test_backfill_upgrades_pi_estimate_and_writes_back(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_mod.requests.Session, "get",
                        lambda self, url, params, headers, timeout: FakeResp(200, 0.05))
    run = tmp_path / "run"
    write_session(usage_mod.paper_sessions_dir(run, "p1"), [_msg(10, 1, 0, 0.01, "gen-1")])
    (run / "papers").mkdir(parents=True)
    r = {"paper_id": "p1", "status": "ok", "usage": {"cost_usd": 0.01, "cost_source": "pi_estimate"}}
    (run / "papers" / "p1.json").write_text(json.dumps(r))
    assert fill_missing_usage(run, [r], api_key="k") == 1
    saved = json.loads((run / "papers" / "p1.json").read_text())
    assert saved["usage"]["cost_source"] == "openrouter" and saved["usage"]["cost_usd"] == 0.05
    assert fill_missing_usage(run, [saved], api_key="k") == 0  # already billed: no new lookups
