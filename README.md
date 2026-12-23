# GTM agent workflow

A go-to-market (GTM) workflow for product launches. A lead agent writes the plan, four specialist agents draft and check the copy, and nothing goes out until a person approves it.

[Try it in your browser](https://xmeiloox.github.io/work/tool-launch-agent-workflow.html)

![GTM agent workflow running on made-up sample data](docs/demo.png)

```
$ python3 gtm_agent.py run examples/reply-assist
 1 T1   research     try 1 script         0 tok $0.0000 pass
 2 T2   positioning  try 1 stub-small   649 tok $0.0017 FAIL
     - No source for: Deskmere Reply Assist is the fastest way for support teams to reply.
     - fastest needs a source that says it (claim: Deskmere Reply Assist is the fastest way for support teams to repl
 3 T2   positioning  try 2 stub-large   684 tok $0.0049 pass
 4 T3   channel_copy try 1 stub-small   819 tok $0.0024 pass
 5 T4   reviewer     try 1 stub-small   938 tok $0.0013 pass
 6 T5   human        try 1 person         0 tok $0.0000 FAIL
     - Waiting for a person to approve. Nothing has been sent.
Withheld from every agent: internal_pipeline_value, beta_contact_name, beta_contact_email, panel_contact_phone, account_arr
4 model calls, 1 retry, 3090 tokens, $0.0102 (all on the large model: $0.0210)
Reviewer: SHIP. WAITING FOR APPROVAL. Nothing has been sent.
```

`demo.html` replays two recorded runs step by step in the browser: each agent lights up as it works, failed checks turn cobalt, and the last step waits for your approval. To open the demo, run `python3 -m http.server` in this folder and go to http://localhost:8000/demo.html. The page loads the sample files, and browsers block that when the file is opened directly.

## The shape of it

```
                 config.json: models, prices, retry cap, spend cap, withheld fields
                                         |
product.md --+                           v
             +--> [data boundary] --> LEAD writes the plan (T1 to T5), then runs it
market.md ---+     strips 5 fields          |
                                            v
  T1 research      script ............................ facts with source ids (P9, M3)
  T2 positioning   small model --> claims check --+--> pass
                        ^                         |
                        +---- large model <-- fail (once, with the problems)
                                                  +--> fail again: STOP, blocked.md, owner decides
  T3 channel copy  small model --> channel check (limits, call to action, claims again)
  T4 reviewer      small model, clean context: final copy and source lines only
  T5 person        approve --by NAME, then send (a dry run)

  every step --> log.jsonl: inputs, output, model, tokens, cost, time, check result
```

## Who it's for

Marketing engineers and product marketers who want AI to draft launch copy without letting it invent claims, leak customer data or send anything on its own. The made-up launch is Deskmere Reply Assist, an AI reply drafter for a help desk. Every company, person and number in `examples/` is sample data.

## Run it

```
git clone https://github.com/xmeiloox/gtm-agent-workflow
cd gtm-agent-workflow
python3 gtm_agent.py run examples/reply-assist            # passes after one escalation, waits for approval
python3 gtm_agent.py run examples/reply-assist-overclaim  # the brief demands a claim nothing backs, so it stops
python3 gtm_agent.py approve runs/reply-assist --by "Your Name"
python3 gtm_agent.py send runs/reply-assist               # refuses before approval; after it, a dry run
```

Python 3.9 or newer, nothing to install. Only the tests need a package: `pip install pytest`. Node is only needed for the test that compares the browser replay with Python. It runs on a stub model by default, so it works offline and gives the same answer every time. To use Claude, set `ANTHROPIC_API_KEY` in your environment and add `--live`. The key is read from the environment and never written anywhere. Live mode is opt in on purpose: setting a key should never start spending by itself.

Each run writes a folder under `runs/`: the plan, the run log (`log.jsonl`), every prompt sent (`prompts.jsonl`), every agent's output, the outbox, and `status.json`, which says whether a person has approved it.

## Files

- `gtm_agent.py`: the lead, the agents, the checks, the run log and the approval gate, in one file.
- `config.json`: everything you might change without touching code.
- `examples/reply-assist/` and `examples/reply-assist-overclaim/`: sample product files and market notes.
- `examples/recorded_run*.json`: the two runs `demo.html` replays. A test regenerates them and fails if they drift.
- `demo.html` and `demo.js`: the browser replay.

## How it works

1. **The lead writes the plan first** (plain rules). Five tasks, each with a goal, the check it must pass, the models it may use, how many tries it gets, and what data it is allowed to see. A launch needs the same steps every time, so the plan is a fixed template. Letting a model choose the steps would add a way to fail without making the copy better.
2. **Data boundary** (plain rules). Before any agent runs, fields listed in `config.json` under `blocked_fields` are removed: pipeline value, beta customer names and emails, a phone number, an account's revenue. Agents never receive them, and a test scans every prompt, output and log line to check it.
3. **Research agent** (plain rules). Lists the facts, survey results and pricing lines, each with its source id (`P9` is line 9 of the product file, `M3` is line 3 of the market notes). Reading facts that are already written down needs no model.
4. **Positioning agent** (AI, small model first). Drafts claims, and each claim must cite the line that backs it.
5. **Claims check** (plain rules). Every claim needs a source. The source must be evidence: a competitor's ad or the brief's own wish can't back a claim. Every number and every strong word (fastest, only, never) must appear in the cited line. In the sample run the small model opens with an unsourced claim that the product is the fastest, the way models often do when a competitor says it first. The check fails it.
6. **Retry and model routing** (rules decide, AI drafts). A failed check sends the work back once, to the larger model, with the list of problems. A cheap model does the work while it passes; the expensive one is paid for only when a check fails.
7. **Failure path** (plain rules). If the same task fails its check twice, the run stops. It writes `blocked.md` with the reasons, skips the channel copy, and hands the decision to the launch owner named in the product file. In the overclaim example the brief requires the line that Reply Assist resolves tickets twice as fast as a competitor. No source says twice, so both models fail and the run stops instead of shipping the claim. There is also a spend cap in `config.json`, checked in code before every model call.
8. **Channel copy agent** (AI, small model first). Writes the email, LinkedIn post and in-app message from the claims that passed, and only those. A channel check (plain rules) tests length limits, the call to action, banned words and the claims again.
9. **Reviewer** (AI, small model). Reads the finished copy and the source lines cold. It never sees the drafts, the positioning notes, the failed attempts or the feedback, so it can't be talked into agreeing with them. It answers five yes or no questions and returns SHIP, FIX or BLOCK.
10. **A person approves** (you decide). The run ends waiting for approval. `send` refuses until someone runs `approve` with their name, and the approval is recorded with a time. Even then `send` is a dry run that prints what would go out.

Every step goes in the run log with its inputs, output file, model, tokens in and out, cost and time.

## Why it is built this way

- **Rules where a yes or no answer exists, models where writing is needed.** Three of the five checks are code. A model is not asked whether 41 appears in a sentence.
- **Separate agents because their jobs and their data differ.** Each one gets only what it needs. The reviewer's clean context is the reason it exists.
- **Evidence over trust.** A claim either traces to a line or it doesn't ship, and the run log shows which line.
- **Stop, don't improvise.** After two failures the system asks a person instead of trying harder in ways nobody checked.

## How it was tested

`python3 -m pytest -q` runs 25 tests. All 25 pass.

- The sample launch takes 6 steps and 4 model calls. The small model's first positioning draft fails the claims check with 2 problems, the large model's retry passes, and the reviewer answers yes to all 5 questions.
- With routing the run costs $0.0102. The same tokens on the large model would cost $0.0210, so routing cut the cost by about half. These are stub token counts at the sample prices in `config.json`, so treat the ratio as the result, not the dollars.
- The overclaim launch stops after 2 failed checks and writes no channel copy.
- None of the 5 withheld values appears in any prompt, output or log file, for either example.
- Other tests cover the retry cap, the spend cap, a reply that isn't valid JSON, made-up source ids, missing calls to action, personal data in the copy, and that `send` refuses without approval.
- The two recorded runs the browser replays are checked against a fresh run, and the browser's totals are checked against Python's.

These tests show the workflow behaves as designed on sample data. They don't measure how good live Claude copy is.

## What it can't do yet

- Live mode is written but the tests don't call Claude, so it has not been tested against real replies here.
- Nothing is really sent. Sending is a dry run by design.
- The claims check matches numbers and strong words. It can't tell that a sentence twists a true number, for example a percent of a subset presented as a percent of everyone.
- Token counts in stub mode are estimates (characters divided by four), and stub times are simulated so runs repeat exactly.
- One launch at a time, from one product file and one set of market notes.

## How it was made

Built with Claude from Mei's PMM process.

## License

MIT, see [LICENSE](LICENSE).
