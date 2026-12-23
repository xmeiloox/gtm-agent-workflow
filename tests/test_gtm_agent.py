"""Run with: python3 -m pytest -q"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gtm_agent as g  # noqa: E402

HAPPY, OVERCLAIM = ROOT / "examples/reply-assist", ROOT / "examples/reply-assist-overclaim"


def raw_blocked_values(folder):
    values = []
    for name in ("product.md", "market.md"):
        for line in (folder / name).read_text().splitlines():
            key, _, value = line.partition(":")
            if key.strip() in g.CONFIG["blocked_fields"]:
                values.append(value.strip())
    return values


# The plan and the routing

def test_lead_writes_the_plan_before_any_agent_runs():
    record, _ = g.run(HAPPY)
    assert [t["id"] for t in record["plan"]["tasks"]] == ["T1", "T2", "T3", "T4", "T5"]
    assert all({"goal", "route", "check", "sees", "max_attempts"} <= set(t) for t in record["plan"]["tasks"])


def test_script_first_then_cheap_model_then_big_model_only_after_a_failed_check():
    record, _ = g.run(HAPPY)
    route = [(e["agent"], e["tier"], e["check"]["passed"]) for e in record["events"]]
    assert route[:5] == [("research", "script", True), ("positioning", "small", False), ("positioning", "large", True),
                         ("channel_copy", "small", True), ("reviewer", "small", True)]


def test_routing_costs_less_than_running_everything_on_the_big_model():
    s = g.run(HAPPY)[0]["summary"]
    assert s["cost_usd"] < s["cost_if_all_large_usd"]


def test_run_log_has_inputs_outputs_model_tokens_cost_and_time_for_every_step():
    for e in g.run(HAPPY)[0]["events"]:
        assert {"inputs", "output", "model", "tokens_in", "tokens_out", "cost_usd", "ms", "check"} <= set(e)


# Claims check

def test_claims_check_catches_the_unsourced_superlative():
    problems = g.run(HAPPY)[0]["events"][1]["check"]["problems"]
    assert any(p.startswith("No source for") for p in problems)
    assert any(p.startswith("fastest needs a source") for p in problems)


def test_number_must_be_in_the_cited_line():
    sources, _ = g.load_sources(HAPPY)
    by_id = {s["id"]: s for s in sources}
    beta = next(s["id"] for s in sources if "41 minutes" in s["text"])
    assert g.check_claim({"text": "Reply time fell 50%.", "sources": [beta]}, by_id) == [
        "50% is not in the cited line (claim: Reply time fell 50%.)"]


def test_competitor_claims_and_the_brief_cannot_back_a_claim():
    sources, _ = g.load_sources(HAPPY)
    by_id = {s["id"]: s for s in sources}
    rival = next(s["id"] for s in sources if s["field"] == "competitor_claim")
    assert "can't back a claim" in g.check_claim({"text": "Fast replies.", "sources": [rival]}, by_id)[0]


def test_made_up_source_id_is_caught():
    sources, _ = g.load_sources(HAPPY)
    assert g.check_claim({"text": "Helps.", "sources": ["P99"]}, {s["id"]: s for s in sources}) == [
        "P99 does not exist (cited by: Helps.)"]


def test_missing_required_message_fails_positioning():
    sources, _ = g.load_sources(HAPPY)
    fact = next(s for s in sources if s["field"] == "fact")
    problems = g.check_positioning({"claims": [{"text": fact["text"], "sources": [fact["id"]]}]}, sources)
    assert problems == ["The required message is missing: Nothing reaches a customer without an agent's OK."]


# Failure path and caps

def test_two_failed_checks_stop_the_run_and_hand_it_to_the_owner():
    record, _ = g.run(OVERCLAIM)
    assert record["state"] == "blocked" and record["copy"] is None
    assert [e["agent"] for e in record["events"]] == ["research", "positioning", "positioning", "lead"]
    assert "twice is not in the cited line" in record["blocked_reason"]


def test_retries_stop_at_the_cap(monkeypatch):
    config = dict(g.CONFIG, max_attempts=1)
    record, _ = g.run(HAPPY, config=config)
    assert record["state"] == "blocked" and record["summary"]["model_calls"] == 1


def test_spend_cap_is_enforced_in_code():
    config = dict(g.CONFIG, spend_cap_usd=0.005)
    record, _ = g.run(HAPPY, config=config)
    assert record["state"] == "blocked" and "Spend cap" in record["blocked_reason"]


def test_a_reply_that_is_not_json_counts_as_a_failed_check(monkeypatch):
    real = g.stub_model
    monkeypatch.setattr(g, "stub_model", lambda a, t, p, c=g.CONFIG: {"error": "The reply was not valid JSON"}
                        if a == "channel_copy" else real(a, t, p, c))
    record, _ = g.run(HAPPY)
    assert record["state"] == "blocked"
    assert [e["check"]["problems"] for e in record["events"] if e["agent"] == "channel_copy"] == [
        ["The reply was not valid JSON"]] * 2


# Data boundaries and the reviewer's clean context

@pytest.mark.parametrize("folder", [HAPPY, OVERCLAIM])
def test_withheld_fields_never_reach_any_prompt_output_or_log(folder, tmp_path):
    record, prompts = g.run(folder)
    g.save(record, prompts, tmp_path)
    everything = " ".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    values = raw_blocked_values(folder)
    assert len(values) == 5
    for value in values:
        assert value not in everything


def test_reviewer_never_sees_the_drafts_reasoning_or_feedback():
    record, prompts = g.run(HAPPY)
    reviewer = next(p["prompt"] for p in prompts if p["agent"] == "reviewer")
    assert "fastest way for support teams" not in reviewer and "notes" not in reviewer and "feedback" not in reviewer
    assert "Led with" not in reviewer


def test_reviewer_blocks_personal_data():
    sources, _ = g.load_sources(HAPPY)
    copy = {"email_subject": "Hi", "email_body": "Write to sam@example.com. Turn on Reply Assist in Settings.",
            "linkedin": "Turn on Reply Assist in Settings.", "in_app": "Turn on Reply Assist in Settings."}
    assert g.review_by_rules(copy, sources)["verdict"] == "BLOCK"


def test_channel_check_catches_length_and_missing_cta():
    sources, _ = g.load_sources(HAPPY)
    long = {"sentences": [{"text": "x" * 150, "sources": []}], "cta": ""}
    ok = {"sentences": [], "cta": "Turn on Reply Assist in Settings."}
    problems = g.check_channels({"email_subject": {"sentences": [], "cta": ""}, "email_body": ok, "linkedin": ok,
                                 "in_app": long}, sources)
    assert problems == ["in_app is 150 characters, over the 140 limit", "in_app has no call to action"]


# Human gate

def test_nothing_sends_without_approval(tmp_path, capsys):
    record, prompts = g.run(HAPPY)
    g.save(record, prompts, tmp_path)
    assert g.send(tmp_path) == 2
    assert "Nothing sent" in capsys.readouterr().out
    assert g.approve(tmp_path, "Test Approver") == 0
    assert g.send(tmp_path) == 0
    assert "[dry run] would send in_app" in capsys.readouterr().out


def test_a_blocked_run_cannot_be_approved(tmp_path):
    record, prompts = g.run(OVERCLAIM)
    g.save(record, prompts, tmp_path)
    assert g.approve(tmp_path, "Test Approver") == 2


def test_exit_codes(tmp_path):
    for folder, code in ((HAPPY, 0), (OVERCLAIM, 1)):
        done = subprocess.run([sys.executable, "gtm_agent.py", "run", str(folder), "--out", str(tmp_path)],
                              cwd=ROOT, capture_output=True)
        assert done.returncode == code


# The browser replay matches the code

@pytest.mark.parametrize("folder,recorded", [(HAPPY, "recorded_run.json"), (OVERCLAIM, "recorded_run_blocked.json")])
def test_recorded_runs_match_a_fresh_run(folder, recorded):
    fresh, _ = g.run(folder)
    assert json.loads(json.dumps(fresh)) == json.loads((ROOT / "examples" / recorded).read_text())


@pytest.mark.skipif(not shutil.which("node"), reason="Node isn't installed")
@pytest.mark.parametrize("recorded", ["recorded_run.json", "recorded_run_blocked.json"])
def test_browser_totals_match_python(recorded):
    script = ("const {summarize}=require('./demo.js'),fs=require('fs');"
              "const r=JSON.parse(fs.readFileSync(process.argv[1]));"
              "console.log(JSON.stringify(summarize(r.events,JSON.parse(fs.readFileSync('config.json')))))")
    out = subprocess.run(["node", "-e", script, f"examples/{recorded}"], cwd=ROOT, capture_output=True, text=True, check=True)
    run = json.loads((ROOT / "examples" / recorded).read_text())
    assert json.loads(out.stdout) == run["summary"] == g.summarize(run["events"])
