"""A small multi-agent launch workflow: a lead plans, specialists draft, checks gate, a person approves.

    python3 gtm_agent.py run examples/reply-assist
    python3 gtm_agent.py approve runs/reply-assist --by "Your Name"
    python3 gtm_agent.py send runs/reply-assist

Runs offline on a stub model by default, so the tests need no key and give the same answer every time.
Add --live to call Claude instead. It reads ANTHROPIC_API_KEY from the environment and never stores it.
Settings (models, prices, retry cap, spend cap, withheld fields) live in config.json.
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STOP = {"with", "from", "your", "that", "this", "their", "they", "into", "than", "what", "when", "were", "have"}


# ---------- Data boundary: what agents may see ----------

def load_sources(folder, config=CONFIG):
    """Read product.md (ids P#) and market.md (ids M#). Withheld fields never leave this function."""
    visible, withheld = [], []
    for name, prefix in (("product.md", "P"), ("market.md", "M")):
        for number, line in enumerate((Path(folder) / name).read_text(encoding="utf-8").splitlines(), 1):
            match = re.match(r"^([a-z_]+):\s*(.+)$", line.strip())
            if not match:
                continue
            row = {"id": f"{prefix}{number}", "field": match.group(1), "text": match.group(2)}
            if row["field"] in config["blocked_fields"]:
                withheld.append({"id": row["id"], "field": row["field"]})
            else:
                visible.append(row)
    return visible, withheld


def field(sources, name):
    return next((s["text"] for s in sources if s["field"] == name), "")


# ---------- The lead writes the plan first ----------

def write_plan(sources, config=CONFIG):
    """The lead's plan. A launch needs the same steps every time, so the plan is a fixed template, not a model's guess."""
    ladder, cap = config["ladder"], config["max_attempts"]
    return {
        "goal": f"Launch copy for {field(sources, 'product')} that a person can approve, with every claim traced to a source line",
        "tasks": [
            {"id": "T1", "agent": "research", "route": ["script"], "max_attempts": 1, "check": "facts_found",
             "goal": "Pull the usable facts and their source lines", "sees": "product file and market notes, minus withheld fields"},
            {"id": "T2", "agent": "positioning", "route": ladder, "max_attempts": cap, "check": "claims_check",
             "goal": "Draft positioning claims, each tied to a source line", "sees": "research facts only"},
            {"id": "T3", "agent": "channel_copy", "route": ladder, "max_attempts": cap, "check": "channel_check",
             "goal": "Write email, LinkedIn and in-app copy from the claims that passed", "sees": "passed claims and channel limits"},
            {"id": "T4", "agent": "reviewer", "route": ["small"], "max_attempts": 1, "check": "rubric",
             "goal": "Review the final copy cold against a yes/no rubric", "sees": "final copy and source lines, never the drafts or their reasoning"},
            {"id": "T5", "agent": "human", "route": ["person"], "max_attempts": 1, "check": "approval",
             "goal": "Approve before anything is sent", "sees": "everything in the run folder"},
        ],
    }


# ---------- Checks (plain rules, no AI) ----------

def words_of(text):
    return re.findall(r"[a-z0-9#]+", text.lower())


def numbers_in(text, config=CONFIG):
    return re.findall(r"\$?\d+(?:\.\d+)?%?", text) + [w for w in words_of(text) if w in config["number_words"]]


def strong_words_in(text, config=CONFIG):
    words = words_of(text)
    return [w for w in config["strong_words"] if w in words]


def check_claim(claim, by_id, config=CONFIG):
    """A claim needs a source line that is evidence and that contains the claim's numbers and strong words."""
    text, problems, cited = claim["text"], [], []
    if not claim["sources"]:
        problems.append(f"No source for: {text}")
    for sid in claim["sources"]:
        source = by_id.get(sid)
        if source is None:
            problems.append(f"{sid} does not exist (cited by: {text})")
        elif source["field"] not in config["evidence_fields"]:
            problems.append(f"{sid} is a {source['field']} line and can't back a claim (cited by: {text})")
        else:
            cited.append(source["text"].lower())
    support = " ".join(cited)
    if claim["sources"]:
        for token in numbers_in(text, config):
            if token.lower() not in support:
                problems.append(f"{token} is not in the cited line (claim: {text})")
    for word in strong_words_in(text, config):
        if word not in words_of(support):
            problems.append(f"{word} needs a source that says it (claim: {text})")
    return problems


def check_positioning(result, sources, config=CONFIG):
    by_id = {s["id"]: s for s in sources}
    claims = result.get("claims")
    if not isinstance(claims, list) or not claims:
        return ["The reply had no claims"]
    problems = [p for claim in claims for p in check_claim(claim, by_id, config)]
    required = field(sources, "required_message")
    if required and not any(c["text"].strip().lower() == required.lower() for c in claims):
        problems.append(f"The required message is missing: {required}")
    return problems


def render(channel):
    return " ".join([s["text"] for s in channel["sentences"]] + [channel.get("cta", "")]).strip()


def check_channels(result, sources, config=CONFIG):
    by_id = {s["id"]: s for s in sources}
    cta, problems = field(sources, "cta"), []
    for name, limit in config["limits"].items():
        channel = result.get(name)
        if not channel:
            problems.append(f"{name} is missing")
            continue
        text = render(channel)
        if len(text) > limit:
            problems.append(f"{name} is {len(text)} characters, over the {limit} limit")
        if name != "email_subject" and cta not in text:
            problems.append(f"{name} has no call to action")
        for sentence in channel["sentences"]:
            if sentence["sources"] or numbers_in(sentence["text"], config) or strong_words_in(sentence["text"], config):
                problems += [f"{name}: {p}" for p in check_claim(sentence, by_id, config)]
        problems += [f"{name} uses a banned word: {w}" for w in config["banned_words"] if w in text.lower()]
    return problems


# ---------- Agents ----------

def overlap_words(text):
    return {w.removesuffix("'s") for w in re.findall(r"[a-z']+", text.lower()) if len(w) > 3 and w not in STOP}


def support_for(text, sources, config=CONFIG):
    """The evidence line that shares the most words with a sentence (it needs at least two)."""
    words = overlap_words(text)
    scored = [(len(words & overlap_words(s["text"])), s["id"]) for s in sources if s["field"] in config["evidence_fields"]]
    best = max(scored, default=(0, None))
    return [best[1]] if best[0] >= 2 else []


def research(sources, config=CONFIG):
    """T1 is a script: no model is needed to list facts that are already written down."""
    facts = [s for s in sources if s["field"] in config["evidence_fields"]]
    return {"facts": facts, "brief": {f: field(sources, f) for f in ("product", "audience", "cta", "required_message")}}


def stub_model(agent, tier, payload, config=CONFIG):
    """A deterministic stand-in for Claude. The small one has a habit real models have: it overclaims."""
    if agent == "positioning":
        brief, facts = payload["brief"], payload["facts"]
        claims = [{"text": f["text"], "sources": [f["id"]]} for f in facts]
        if brief["required_message"]:
            claims.append({"text": brief["required_message"], "sources": support_for(brief["required_message"], facts, config)})
        if tier == "small":
            claims.insert(0, {"text": f"{brief['product']} is the fastest way for support teams to reply.", "sources": []})
            return {"claims": claims, "notes": "Led with speed because the competitor leads with speed."}
        return {"claims": claims, "notes": "Led with what the product does. Kept only claims a source line backs."}
    if agent == "channel_copy":
        claims, cta = payload["claims"], payload["cta"]
        required = [c for c in claims if c["text"] == payload["required_message"]]
        with_numbers = [c for c in claims if numbers_in(c["text"], config) and c not in required][:2]
        return {
            "email_subject": {"sentences": [{"text": f"New: {payload['product']}", "sources": []}], "cta": ""},
            "email_body": {"sentences": claims, "cta": cta},
            "linkedin": {"sentences": required + with_numbers, "cta": cta},
            "in_app": {"sentences": required[:1] or claims[:1], "cta": cta},
        }
    if agent == "reviewer":
        return review_by_rules(payload["copy"], payload["sources"], config)
    raise ValueError(f"The stub has no agent called {agent}")


def review_by_rules(copy, sources, config=CONFIG):
    """The stub reviewer answers the same yes/no rubric the live reviewer gets."""
    evidence = " ".join(s["text"].lower() for s in sources if s["field"] in config["evidence_fields"])
    cta, every = field(sources, "cta"), " ".join(copy.values())
    stray_numbers = sorted({n for n in numbers_in(every, config) if n.lower() not in evidence})
    stray_words = sorted({w for w in strong_words_in(every, config) if w not in words_of(evidence)})
    no_cta = [k for k, v in copy.items() if k != "email_subject" and cta not in v]
    too_long = [k for k, v in copy.items() if len(v) > config["limits"][k]]
    personal = re.findall(r"[\w.]+@[\w.]+|\b\d{3}-\d{4}\b", every)
    rubric = [
        {"q": "Every number traces to an evidence line", "pass": not stray_numbers, "why": ", ".join(stray_numbers)},
        {"q": "No strong words without a source that says them", "pass": not stray_words, "why": ", ".join(stray_words)},
        {"q": "Every channel has the call to action", "pass": not no_cta, "why": ", ".join(no_cta)},
        {"q": "Every channel fits its length limit", "pass": not too_long, "why": ", ".join(too_long)},
        {"q": "No personal data (emails, phone numbers)", "pass": not personal, "why": ", ".join(personal)},
    ]
    verdict = "SHIP" if all(r["pass"] for r in rubric) else ("BLOCK" if not rubric[4]["pass"] else "FIX")
    return {"rubric": rubric, "verdict": verdict}


PROMPTS = {
    "positioning": "You are the positioning agent for a product launch. Using only the facts given, write positioning claims. "
                   "Every claim must cite the id of the fact line that backs it, and you must include the required message word "
                   "for word. If feedback is given, fix every problem it lists. "
                   'Reply with JSON only: {"claims": [{"text": "...", "sources": ["P8"]}], "notes": "your reasoning"}',
    "channel_copy": "You are the channel copy agent. Using only the claims given, write an email subject, email body, LinkedIn post "
                    "and in-app message within the limits given. Keep each claim's sources. End every piece but the subject with "
                    "the call to action, word for word. If feedback is given, fix every problem it lists. "
                    'Reply with JSON only: {"email_subject": {"sentences": [{"text": "...", "sources": []}], "cta": ""}, '
                    '"email_body": {...}, "linkedin": {...}, "in_app": {...}}',
    "reviewer": "You are a reviewer who has not seen any drafts. Answer each rubric question about the final copy using only the "
                "source lines given. Rubric: every number traces to an evidence line; no strong words without a source that says "
                "them; every channel has the call to action; every channel fits its length limit; no personal data. "
                'Reply with JSON only: {"rubric": [{"q": "...", "pass": true, "why": ""}], "verdict": "SHIP or FIX or BLOCK"}',
}


def estimate_tokens(text):
    return math.ceil(len(text) / 4)


def call_claude(model, system, prompt, tries=3):
    """Live mode only. Retries network errors with a short backoff. The key comes from the environment."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        sys.exit("--live needs ANTHROPIC_API_KEY set in the environment.")
    body = json.dumps({"model": model, "max_tokens": 2000, "system": system,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    for attempt in range(tries):
        try:
            request = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
                "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            with urllib.request.urlopen(request, timeout=60) as response:
                reply = json.loads(response.read())
            return reply["content"][0]["text"], reply["usage"]["input_tokens"], reply["usage"]["output_tokens"]
        except OSError:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)


def call_model(agent, tier, payload, live=False, config=CONFIG):
    """One model call. Returns the parsed reply and the numbers the run log needs."""
    prompt = json.dumps(payload, indent=1)
    spec = config["models"][tier]
    if live:
        started = time.time()
        text, tokens_in, tokens_out = call_claude(spec["live"], PROMPTS[agent], prompt)
        ms = round((time.time() - started) * 1000)
        try:
            result = json.loads(text[text.index("{"): text.rindex("}") + 1])
        except ValueError:
            result = {"error": "The reply was not valid JSON"}
    else:
        result = stub_model(agent, tier, payload, config)
        tokens_in = estimate_tokens(PROMPTS[agent] + prompt)
        tokens_out = estimate_tokens(json.dumps(result))
        ms = (350 + 6 * tokens_out) if tier == "small" else (900 + 14 * tokens_out)  # simulated, so runs repeat exactly
    cost = tokens_in * spec["usd_per_mtok_in"] / 1e6 + tokens_out * spec["usd_per_mtok_out"] / 1e6
    model = spec["live"] if live else f"{spec['stub']} (stands in for {spec['live']})"
    return result, {"model": model, "tokens_in": tokens_in, "tokens_out": tokens_out,
                    "cost_usd": round(cost, 6), "ms": ms, "prompt": prompt}


# ---------- The lead runs the plan ----------

class Blocked(Exception):
    pass


def event(step, task, agent, attempt, tier, model, inputs, output, check, problems, stats=None):
    stats = stats or {}
    return {"step": step, "task": task, "agent": agent, "attempt": attempt, "tier": tier, "model": model,
            "inputs": inputs, "output": output, "tokens_in": stats.get("tokens_in", 0),
            "tokens_out": stats.get("tokens_out", 0), "cost_usd": stats.get("cost_usd", 0), "ms": stats.get("ms", 0),
            "check": {"name": check, "passed": not problems, "problems": problems}}


def run(folder, live=False, config=CONFIG):
    """Run the plan. Returns the run record (plan, run log, final copy, review, state) and every prompt sent."""
    sources, withheld = load_sources(folder, config)
    plan = write_plan(sources, config)
    tasks = {t["agent"]: t for t in plan["tasks"]}
    events, prompts, spent = [], [], [0.0]
    record = {"example": Path(folder).name, "mode": "live" if live else "stub", "plan": plan, "events": events,
              "withheld": withheld, "copy": None, "review": None, "state": None, "blocked_reason": None, "outputs": {}}

    def model_step(task, tier, attempt, payload, inputs, checker):
        if spent[0] >= config["spend_cap_usd"]:
            raise Blocked(f"Spend cap of ${config['spend_cap_usd']} reached before {task['id']}")
        result, stats = call_model(task["agent"], tier, payload, live, config)
        spent[0] += stats["cost_usd"]
        prompts.append({"step": len(events) + 1, "agent": task["agent"], "prompt": stats.pop("prompt")})
        problems = [result["error"]] if "error" in result else checker(result)
        output = f"{task['agent']}.attempt{attempt}.json"
        record["outputs"][output] = result
        events.append(event(len(events) + 1, task["id"], task["agent"], attempt, tier, stats["model"], inputs,
                            output, task["check"], problems, stats))
        return result, problems

    def with_retries(task, payload, checker, inputs):
        """Cheap model first. If its check fails, retry once on the bigger model with the problems as feedback."""
        feedback = []
        for attempt in range(1, task["max_attempts"] + 1):
            tier = task["route"][min(attempt - 1, len(task["route"]) - 1)]
            sent = dict(payload, feedback=feedback) if feedback else payload
            result, feedback = model_step(task, tier, attempt, sent, inputs, checker)
            if not feedback:
                return result
        raise Blocked(f"{task['id']} {task['agent']} failed its check {task['max_attempts']} times: " + "; ".join(feedback))

    try:
        found = research(sources, config)
        record["outputs"]["research.json"] = found
        problems = [] if found["facts"] else ["No evidence lines found"]
        events.append(event(1, "T1", "research", 1, "script", "script", ["product.md", "market.md"], "research.json",
                            "facts_found", problems, {"ms": 1}))
        if problems:
            raise Blocked("Research found no evidence lines")
        positioning = with_retries(tasks["positioning"], found, lambda r: check_positioning(r, sources, config),
                                   ["research.json"])
        channel_input = {"claims": positioning["claims"], "cta": found["brief"]["cta"], "product": found["brief"]["product"],
                         "required_message": found["brief"]["required_message"], "limits": config["limits"]}
        channels = with_retries(tasks["channel_copy"], channel_input, lambda r: check_channels(r, sources, config),
                                ["positioning claims that passed"])
        copy = {name: render(channels[name]) for name in config["limits"]}
        # The reviewer gets the finished copy and the source lines. No drafts, notes, feedback or retries.
        review, _ = model_step(tasks["reviewer"], "small", 1, {"copy": copy, "sources": sources},
                               ["final copy", "source lines"],
                               lambda r: [x["q"] for x in r.get("rubric", []) if not x["pass"]])
        record.update(copy=copy, review=review, state="waiting_for_approval")
        events.append(event(len(events) + 1, "T5", "human", 1, "person", "person", ["outbox"], "status.json",
                            "approval", ["Waiting for a person to approve. Nothing has been sent."]))
    except Blocked as reason:
        record.update(state="blocked", blocked_reason=str(reason))
        owner = field(sources, "owner") or "the launch owner"
        events.append(event(len(events) + 1, "STOP", "lead", 1, "script", "script", [], "blocked.md", "failure_path",
                            [f"Stopped before any channel copy or send. Handed to the owner, {owner}, to decide."]))
    record["summary"] = summarize(events, config)
    return record, prompts


def summarize(events, config=CONFIG):
    """Totals for the run. demo.js has the same function, and a test checks the two agree."""
    calls = [e for e in events if e["tier"] in config["models"]]
    large = config["models"]["large"]
    all_large = sum(e["tokens_in"] * large["usd_per_mtok_in"] / 1e6 + e["tokens_out"] * large["usd_per_mtok_out"] / 1e6
                    for e in calls)
    return {"steps": len(events), "model_calls": len(calls),
            "retries": sum(1 for e in events if e["attempt"] > 1),
            "failed_checks": sum(1 for e in calls if not e["check"]["passed"]),
            "tokens": sum(e["tokens_in"] + e["tokens_out"] for e in events),
            "cost_usd": round(sum(e["cost_usd"] for e in events), 6),
            "cost_if_all_large_usd": round(all_large, 6),
            "ms": sum(e["ms"] for e in events)}


# ---------- Saving, approval and the dry-run send ----------

def save(record, prompts, out):
    out = Path(out)
    (out / "outbox").mkdir(parents=True, exist_ok=True)
    for old in (out / "outbox").glob("*.txt"):
        old.unlink()
    (out / "plan.json").write_text(json.dumps(record["plan"], indent=2))
    (out / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in record["events"]))
    (out / "prompts.jsonl").write_text("".join(json.dumps(p) + "\n" for p in prompts))
    status = {"state": record["state"], "review": (record["review"] or {}).get("verdict"), "approved_by": None}
    (out / "status.json").write_text(json.dumps(status, indent=2))
    (out / "outputs").mkdir(exist_ok=True)
    for name, result in record["outputs"].items():
        (out / "outputs" / name).write_text(json.dumps(result, indent=2))
    for name, text in (record["copy"] or {}).items():
        (out / "outbox" / f"{name}.txt").write_text(text + "\n")
    if record["state"] == "blocked":
        (out / "blocked.md").write_text(f"# Blocked\n\n{record['blocked_reason']}\n\nNo channel copy was written and nothing was sent.\n")


def approve(folder, by):
    path = Path(folder) / "status.json"
    status = json.loads(path.read_text())
    if status["state"] != "waiting_for_approval":
        print(f"Can't approve a run that is {status['state']}.")
        return 2
    status.update(state="approved", approved_by=by, approved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    path.write_text(json.dumps(status, indent=2))
    print(f"Approved by {by}. Run send to release it.")
    return 0


def send(folder):
    """Refuses unless a person approved. Even then it is a dry run: it prints what would go out and sends nothing."""
    status = json.loads((Path(folder) / "status.json").read_text())
    if status["state"] != "approved":
        print(f"Not approved (state: {status['state']}). Nothing sent.")
        return 2
    for item in sorted((Path(folder) / "outbox").glob("*.txt")):
        print(f"[dry run] would send {item.stem}: {item.read_text().strip()[:70]}...")
    return 0


def report(record):
    for e in record["events"]:
        mark = "pass" if e["check"]["passed"] else "FAIL"
        print(f"{e['step']:>2} {e['task']:<4} {e['agent']:<12} try {e['attempt']} {e['model'][:10]:<10} "
              f"{e['tokens_in'] + e['tokens_out']:>5} tok ${e['cost_usd']:.4f} {mark}")
        for problem in e["check"]["problems"][:3]:
            print(f"     - {problem[:110]}")
    s = record["summary"]
    print(f"Withheld from every agent: {', '.join(w['field'] for w in record['withheld'])}")
    print(f"{s['model_calls']} model calls, {s['retries']} retr{'y' if s['retries'] == 1 else 'ies'}, {s['tokens']} tokens, ${s['cost_usd']:.4f} "
          f"(all on the large model: ${s['cost_if_all_large_usd']:.4f})")
    if record["state"] == "blocked":
        print(f"BLOCKED: {record['blocked_reason'][:200]}")
    else:
        print(f"Reviewer: {record['review']['verdict']}. WAITING FOR APPROVAL. Nothing has been sent.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    go = sub.add_parser("run")
    go.add_argument("folder")
    go.add_argument("--out", default="runs")
    go.add_argument("--live", action="store_true", help="call Claude (needs ANTHROPIC_API_KEY)")
    go.add_argument("--record", help="also write the run as one JSON file for the browser replay")
    ok = sub.add_parser("approve")
    ok.add_argument("folder")
    ok.add_argument("--by", required=True)
    out = sub.add_parser("send")
    out.add_argument("folder")
    args = parser.parse_args(argv)
    if args.command == "approve":
        return approve(args.folder, args.by)
    if args.command == "send":
        return send(args.folder)
    record, prompts = run(args.folder, live=args.live)
    save(record, prompts, Path(args.out) / Path(args.folder).name)
    if args.record:
        Path(args.record).write_text(json.dumps(record, indent=1) + "\n")
    report(record)
    return 1 if record["state"] == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
