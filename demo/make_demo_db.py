#!/usr/bin/env python3
"""Write a SQLite database of synthetic sessions, in the same schema claude_time.py produces.

The screenshots in the README are taken from this data, so they show no real prompts, paths or usage.

    python3 demo/make_demo_db.py /tmp/claude_time_demo.db
"""
import os, random, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import claude_time as ct

rnd = random.Random(7)
NOW = time.time()
PROJECTS = {
    "~/code/storefront-api": ["Add cursor pagination to the orders endpoint", "Fix the flaky checkout integration test",
                              "Migrate the payments client to the v2 SDK", "Profile the slow product search query"],
    "~/code/data-pipeline": ["Backfill the events table for October", "Add schema validation to the ingest job",
                             "Why is the nightly dedupe step so slow?"],
    "~/code/ml-experiments": ["Sweep learning rate and warmup for the small model", "Reproduce the baseline from the paper",
                              "Plot validation loss across the last five runs"],
    "~/code/docs-site": ["Rewrite the quick start guide", "Fix broken links after the restructure"],
    "~/code/mobile-app": ["Add offline caching for the feed", "Upgrade the navigation library"],
}
WEIGHT = {"~/code/storefront-api": 5, "~/code/data-pipeline": 3, "~/code/ml-experiments": 4, "~/code/docs-site": 1, "~/code/mobile-app": 2}
TOOLS = [("Bash", 30, (2, 90)), ("Read", 28, (0.2, 1.5)), ("Edit", 16, (0.3, 2)), ("Grep", 10, (0.2, 2)), ("Write", 6, (0.3, 2)),
         ("WebFetch", 3, (2, 12)), ("WebSearch", 2, (4, 15)), ("mcp__github__create_pull_request", 1, (1, 4))]
INPUTS = {"Bash": ["pytest tests/ -x -q", "npm run build", "git status --short", "python train.py --config configs/small.yaml",
                   "make lint", "cargo test --workspace", "docker compose up -d db && ./scripts/migrate.sh"],
          "Read": ["src/api/orders.py", "README.md", "configs/small.yaml", "src/jobs/ingest.py"],
          "Edit": ["src/api/orders.py", "tests/test_checkout.py", "docs/quickstart.md"], "Grep": ["def paginate", "TODO", "learning_rate"],
          "Write": ["src/api/cursor.py", "docs/quickstart.md"], "WebFetch": ["https://example.com/docs/pagination"],
          "WebSearch": ["cursor pagination best practices"], "mcp__github__create_pull_request": ["Add cursor pagination"]}
db = {"segments": [], "responses": [], "response_tools": [], "tool_calls": []}
sessions = []


def seg(t, secs, sid, project, agent, cat, detail):
    for a, b in ct.hour_split(t, t + secs):
        db["segments"].append((a, b, b - a, sid, project, agent, ct.CAT_LABEL[cat], detail))
    return t + secs


def respond(t, sid, project, agent, model, ctx, tools):
    """One API response: most of the prompt is read from cache, the newest part is written to it."""
    new = rnd.randint(300, 4000)
    u = {"input_tokens": rnd.randint(1, 12), "cache_read_input_tokens": ctx, "cache_creation_input_tokens": new,
         "cache_creation": {"ephemeral_1h_input_tokens": new if rnd.random() < 0.25 else 0},
         "output_tokens": rnd.randint(80, 1400)}
    u["output_tokens_details"] = {"thinking_tokens": int(u["output_tokens"] * rnd.uniform(0.1, 0.5))}
    c = ct.price(model, u)
    db["responses"].append((t, sid, project, agent, model, ", ".join(tools), u["input_tokens"], u["output_tokens"], ctx, new,
                            u["output_tokens_details"]["thinking_tokens"], sum(c), *c))
    for name in tools or ["Reply with no tool call"]:
        w = 1.0 / max(len(tools), 1)
        db["response_tools"].append((t, sid, project, agent, model, name, w, sum(c) * w))
    return ctx + new + u["output_tokens"]


def work(t, sid, project, agent, model, turns, ctx):
    """A run of model output followed by a tool call, repeated."""
    for _ in range(turns):
        t = seg(t, rnd.uniform(0.6, 3), sid, project, agent, "model", "Waiting for the model to start")
        t = seg(t, rnd.uniform(1, 14), sid, project, agent, "model", "Thinking")
        name, _, (lo, hi) = rnd.choices(TOOLS, [w for _, w, _ in TOOLS])[0]
        if name in ct.CODE_TOOLS:
            t = seg(t, rnd.uniform(2, 20), sid, project, agent, "code", "Generating edits")
        else:
            t = seg(t, rnd.uniform(0.5, 3), sid, project, agent, "model", "Composing tool calls")
        ctx = respond(t, sid, project, agent, model, ctx, [name])
        d = rnd.uniform(lo, hi) * (rnd.choice([1, 1, 1, 6]) if name == "Bash" else 1)
        db["tool_calls"].append((t, sid, project, agent, name, d, rnd.choice(INPUTS[name]), int(rnd.random() < 0.03)))
        t = seg(t, d, sid, project, agent, *ct.tool_cat(name))
    t = seg(t, rnd.uniform(3, 12), sid, project, agent, "model", "Writing responses")
    return t, respond(t, sid, project, agent, model, ctx, [])


for n in range(46):
    project = rnd.choices(list(PROJECTS), [WEIGHT[p] for p in PROJECTS])[0]
    sid = f"demo-{n:04d}"
    day = rnd.choices(range(14), [14 - d * 0.5 for d in range(14)])[0]
    start = t = NOW - day * 86400 - rnd.uniform(0.5, 9) * 3600
    model = rnd.choices(["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"], [7, 2, 1])[0]
    ctx, subs = rnd.randint(15000, 30000), 0
    for _ in range(rnd.randint(2, 9)):                      # each of your messages starts a turn
        t, ctx = work(t, sid, project, "Main session", model, rnd.randint(3, 22), ctx)
        if rnd.random() < 0.35:                             # hand part of the job to subagents and wait for them
            t0, longest = t, 0
            for _ in range(rnd.randint(1, 3)):
                subs += 1
                kind = rnd.choices(["Subagent: general-purpose", "Subagent: Explore", "Subagent: worker"], [6, 2, 2])[0]
                end, _ = work(t0 + rnd.uniform(1, 5), sid, project, kind, model if kind != "Subagent: Explore" else "claude-haiku-5-5",
                              rnd.randint(8, 45), rnd.randint(8000, 15000))
                longest = max(longest, end - t0)
            t = seg(t0, longest, sid, project, "Main session", "agents", "Idle while subagents were running")
            t, ctx = work(t, sid, project, "Main session", model, rnd.randint(1, 5), ctx)
        if t > NOW - 120:
            break
        t = seg(t, min(rnd.choice([20, 45, 90, 240, 600, 1800]) * rnd.uniform(0.5, 1.5), NOW - 60 - t), sid, project,
                "Main session", "user", "Idle until your next message")
    sessions.append({"id": sid, "project": project, "title": rnd.choice(PROJECTS[project]), "start": start, "end": t,
                     "humans": rnd.randint(2, 9), "subagents": subs})

ct.DB = sys.argv[1] if len(sys.argv) > 1 else "claude_time_demo.db"
ct.write_db(db, sessions)
print(f"{ct.DB}: {len(sessions)} sessions, {len(db['responses'])} responses, ${sum(r[11] for r in db['responses']):,.0f} at list prices")
