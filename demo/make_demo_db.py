#!/usr/bin/env python3
"""Write a SQLite database of synthetic sessions, in the same schema llm_monitoring.py produces.

The screenshots in the README are taken from this data, so they show no real prompts, paths or usage.

    python3 demo/make_demo_db.py /tmp/llm_monitoring_demo.db
"""
import os, random, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import llm_monitoring as ct

rnd = random.Random(7)
NOW = time.time()
PROJECTS = {
    "~/research/pretrain-2b": ["Sweep warmup and peak learning rate on the 2B run", "Why did the loss spike at step 180k?",
                               "Resume from the step-240k checkpoint with the new schedule", "Compare optimizer variants at matched compute"],
    "~/research/eval-harness": ["Rerun the long-context suite on the new checkpoint", "Add a held-out reasoning benchmark to the harness",
                                "Find out why two eval seeds disagree by three points"],
    "~/research/data-mixture": ["Ablate the code, web and synthetic shares of the mixture", "Dedupe the new crawl against the existing shards",
                                "Measure how much the filtered subset changes downstream evals"],
    "~/research/interp-circuits": ["Find the features behind in-context copying in layer 12", "Train sparse autoencoders on the residual stream",
                                   "Check whether the ablation result holds across checkpoints"],
    "~/research/rl-finetune": ["Tune the reward model on the new preference data", "Diagnose the collapse in the third fine-tuning round"],
    "~/research/infra": ["Profile dataloader throughput on the 8-node cluster", "Make checkpoint uploads resumable"],
}
WEIGHT = {"~/research/pretrain-2b": 6, "~/research/eval-harness": 4, "~/research/data-mixture": 3, "~/research/interp-circuits": 3,
          "~/research/rl-finetune": 2, "~/research/infra": 1}
TOOLS = [("Bash", 30, (2, 90)), ("Read", 28, (0.2, 1.5)), ("Edit", 16, (0.3, 2)), ("Grep", 10, (0.2, 2)), ("Write", 6, (0.3, 2)),
         ("WebFetch", 3, (2, 12)), ("WebSearch", 2, (4, 15)), ("mcp__github__create_pull_request", 1, (1, 4))]
INPUTS = {"Bash": ["python train.py --config configs/2b_base.yaml --resume ckpt/step_240000", "sbatch scripts/eval_suite.sh ckpt/step_180000",
                   "python scripts/plot_loss.py runs/sweep_lr_*", "pytest tests/test_dataloader.py -x -q", "squeue -u $USER",
                   "python scripts/dedupe_shards.py --in data/crawl_v4 --against data/shards", "tail -n 50 logs/run_0412/train.log",
                   "python sae/train.py --layer 12 --dict-size 65536"],
          "Read": ["configs/2b_base.yaml", "train.py", "evals/long_context/README.md", "logs/run_0412/metrics.jsonl", "sae/model.py"],
          "Edit": ["train.py", "configs/sweep_lr.yaml", "evals/harness/runner.py", "data/mixture.py"],
          "Grep": ["warmup_steps", "grad_clip", "def collate", "nan"],
          "Write": ["scripts/ablate_mixture.py", "notes/loss_spike_180k.md", "configs/resume_240k.yaml"],
          "WebFetch": ["https://example.com/papers/optimizer-comparison"], "WebSearch": ["sparse autoencoder dead feature resampling"],
          "mcp__github__create_pull_request": ["Add held-out reasoning benchmark"]}
db = {"segments": [], "responses": [], "response_tools": [], "tool_calls": []}
sessions = []


def seg(t, secs, sid, project, agent, cat, detail):
    for a, b in ct.hour_split(t, t + secs):
        db["segments"].append((a, b, b - a, sid, project, agent, ct.CAT_LABEL[cat], detail))
    return t + secs


def respond(t, sid, project, agent, model, ctx, tools):
    """One API response: most of the prompt is read from cache, the newest part is written to it."""
    new = rnd.randint(500, 9000)
    u = {"input_tokens": rnd.randint(1, 12), "cache_read_input_tokens": ctx, "cache_creation_input_tokens": new,
         "cache_creation": {"ephemeral_1h_input_tokens": new if rnd.random() < 0.25 else 0},
         "output_tokens": rnd.randint(150, 3200)}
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


for n in range(400):
    project = rnd.choices(list(PROJECTS), [WEIGHT[p] for p in PROJECTS])[0]
    sid = f"demo-{n:04d}"
    day = rnd.choices(range(14), [14 - d * 0.5 for d in range(14)])[0]
    start = t = NOW - day * 86400 - rnd.uniform(0.5, 9) * 3600
    model = rnd.choices(["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"], [5, 4, 1])[0]
    ctx, subs = rnd.randint(60000, 180000), 0
    for _ in range(rnd.randint(2, 9)):                      # each of your messages starts a turn
        t, ctx = work(t, sid, project, "Main session", model, rnd.randint(5, 30), ctx)
        if rnd.random() < 0.6:                             # hand part of the job to subagents and wait for them
            t0, longest = t, 0
            for _ in range(rnd.randint(3, 9)):
                subs += 1
                kind = rnd.choices(["Subagent: general-purpose", "Subagent: Explore", "Subagent: worker"], [6, 2, 2])[0]
                end, _ = work(t0 + rnd.uniform(1, 5), sid, project, kind, model if kind != "Subagent: Explore" else "claude-haiku-5-5",
                              rnd.randint(25, 110), rnd.randint(30000, 90000))
                longest = max(longest, end - t0)
            t = seg(t0, longest, sid, project, "Main session", "agents", "Idle while subagents were running")
            t, ctx = work(t, sid, project, "Main session", model, rnd.randint(1, 5), ctx)
        if t > NOW - 120:
            break
        t = seg(t, min(rnd.choice([20, 45, 90, 240, 600, 1800]) * rnd.uniform(0.5, 1.5), NOW - 60 - t), sid, project,
                "Main session", "user", "Idle until your next message")
    sessions.append({"id": sid, "project": project, "title": rnd.choice(PROJECTS[project]), "start": start, "end": t,
                     "humans": rnd.randint(2, 9), "subagents": subs})

ct.DB = sys.argv[1] if len(sys.argv) > 1 else "llm_monitoring_demo.db"
ct.write_db(db, sessions)
print(f"{ct.DB}: {len(sessions)} sessions, {len(db['responses'])} responses, ${sum(r[11] for r in db['responses']):,.0f} at list prices")
