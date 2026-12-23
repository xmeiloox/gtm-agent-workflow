// Replays a recorded run of gtm_agent.py step by step in the browser. No model calls, no server.
// summarize() matches summarize() in gtm_agent.py, and a test checks they agree on both recorded runs.
function summarize(events, config) {
  const calls = events.filter((e) => e.tier in config.models);
  const large = config.models.large;
  const round6 = (x) => Math.round(x * 1e6) / 1e6;
  const sum = (list, f) => list.reduce((total, e) => total + f(e), 0);
  return {
    steps: events.length,
    model_calls: calls.length,
    retries: events.filter((e) => e.attempt > 1).length,
    failed_checks: calls.filter((e) => !e.check.passed).length,
    tokens: sum(events, (e) => e.tokens_in + e.tokens_out),
    cost_usd: round6(sum(events, (e) => e.cost_usd)),
    cost_if_all_large_usd: round6(sum(calls, (e) => (e.tokens_in * large.usd_per_mtok_in) / 1e6 + (e.tokens_out * large.usd_per_mtok_out) / 1e6)),
    ms: sum(events, (e) => e.ms),
  };
}

// Everything below only runs in a browser page that has the elements demo.html defines.
function esc(text) {
  return String(text).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
}

function startReplay(run, config, root) {
  let shown = 0;
  const totals = { tokens: 0, cost: 0, ms: 0 };
  root.querySelector("#plan").innerHTML = run.plan.tasks
    .map((t) => `<tr><td class="code">${t.id}</td><td>${t.agent}</td><td>${esc(t.goal)}</td><td>${t.route.join(" then ")}</td><td>${esc(t.sees)}</td></tr>`)
    .join("");
  root.querySelector("#withheld").textContent = run.withheld.map((w) => w.field).join(", ");
  const flow = root.querySelector("#flow");
  if (flow) {
    flow.innerHTML = run.plan.tasks.map((t) =>
      `<div class="node" data-task="${t.id}"><span class="code">${t.id}</span><b>${t.agent.replace("_", " ")}</b><small>${t.route.join(" then ")}</small><i></i></div>`)
      .join('<div class="arrow"></div>') +
      '<div class="node stop" data-task="STOP"><span class="code">STOP</span><b>failure path</b><small>to the owner</small><i></i></div>';
  }
  root.querySelector("#log").innerHTML = "";
  root.querySelector("#result").innerHTML = "";

  function step() {
    if (shown >= run.events.length) return false;
    const e = run.events[shown++];
    totals.tokens += e.tokens_in + e.tokens_out;
    totals.cost += e.cost_usd;
    totals.ms += e.ms;
    const state = e.check.passed ? "pass" : e.tier === "person" ? "wait" : "fail";
    const node = flow && flow.querySelector(`[data-task="${e.task}"]`);
    if (node) {
      for (const n of flow.querySelectorAll(".node")) n.classList.remove("now");
      node.classList.remove("pass", "fail", "wait");
      node.classList.add("now", state);
      const mark = node.querySelector("i");
      mark.textContent = (e.attempt > 1 ? mark.textContent + ", " : "") + `try ${e.attempt} ${state.toUpperCase()}`;
    }
    const notes = ((run.outputs || {})[e.output] || {}).notes;
    const problems = e.check.problems.map((p) => `<li>${esc(p)}</li>`).join("") +
      (notes ? `<li>Draft notes, which the reviewer never sees: ${esc(notes)}</li>` : "");
    root.querySelector("#log").insertAdjacentHTML("beforeend",
      `<div class="event ${state}"><div class="row"><span class="code">${String(e.step).padStart(2, "0")} ${e.task}</span>
       <b>${e.agent}</b> <span>try ${e.attempt}</span> <span class="mono">${esc(e.model)}</span>
       <span class="mono">${e.tokens_in + e.tokens_out} tok</span> <span class="mono">$${e.cost_usd.toFixed(4)}</span>
       <span class="mono">${e.ms} ms</span> <span class="tag">${e.check.name}: ${state.toUpperCase()}</span></div>
       ${problems ? `<ul>${problems}</ul>` : ""}</div>`);
    root.querySelector("#totals").textContent =
      `${totals.tokens} tokens · $${totals.cost.toFixed(4)} · ${(totals.ms / 1000).toFixed(1)} s simulated`;
    if (shown === run.events.length) finish();
    return true;
  }

  function finish() {
    const s = summarize(run.events, config);
    const out = root.querySelector("#result");
    if (run.state === "blocked") {
      out.innerHTML = `<h3>Blocked</h3><p>${esc(run.blocked_reason)}</p><p>No channel copy was written and nothing was sent.</p>`;
    } else {
      const copy = Object.entries(run.copy).map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
      const rubric = run.review.rubric.map((r) => `<li>${r.pass ? "Yes" : "No"}: ${esc(r.q)}</li>`).join("");
      out.innerHTML = `<h3>Reviewer verdict: ${run.review.verdict}</h3><ul>${rubric}</ul><dl>${copy}</dl>
        <p><button id="approve">Approve as a person</button> <span id="gate">Waiting for approval. Nothing has been sent.</span></p>`;
      out.querySelector("#approve").onclick = () => {
        out.querySelector("#gate").textContent = "Approved in this page only. The real send is a dry run that prints what would go out.";
        const gate = flow && flow.querySelector('[data-task="T5"]');
        if (gate) { gate.classList.remove("wait"); gate.classList.add("pass"); gate.querySelector("i").textContent = "APPROVED"; }
      };
    }
    out.insertAdjacentHTML("beforeend",
      `<p class="mono">${s.model_calls} model calls · ${s.retries} ${s.retries === 1 ? "retry" : "retries"} · $${s.cost_usd.toFixed(4)} with routing · $${s.cost_if_all_large_usd.toFixed(4)} if every call used the large model</p>`);
  }
  return step;
}

if (typeof module !== "undefined") module.exports = { summarize };
