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
# One pretraining codebase focused on optimizer research, with a git worktree per experiment.
PROJECTS = {
    "~/pretrain": ["Add per-layer gradient-norm logging", "Log the update-to-weight ratio per parameter group",
                   "Make the optimizer config a single dataclass"],
    "~/pretrain-wt/muon-vs-adamw": ["Compare Muon and AdamW at matched compute on the 2B proxy",
                                    "Muon diverges with weight decay on the embeddings, find out why",
                                    "Does the Muon gain hold at 8B or shrink with scale?"],
    "~/pretrain-wt/lr-warmup-sweep": ["Sweep peak LR and warmup for both optimizers", "Rank the sweep runs by loss at matched tokens",
                                      "Extend the sweep around the best three settings"],
    "~/pretrain-wt/soap-precond": ["Port SOAP and measure the per-step overhead", "Cut the preconditioner update frequency without losing the gain",
                                   "Why does SOAP use 30% more memory than projected?"],
    "~/pretrain-wt/schedule-free": ["Try schedule-free AdamW against cosine decay", "Why does the schedule-free run lag after step 100k?"],
    "~/pretrain-wt/wd-per-group": ["Sweep weight decay per parameter group", "Should norms and biases be excluded from decay at this scale?"],
    "~/pretrain-wt/loss-spike-0412": ["Why did loss spike at step 180k on run 0412?", "Bisect the spike: LR, epsilon or a bad shard?",
                                      "Rerun steps 170k to 190k with gradient clipping at 0.5"],
}
WEIGHT = {"~/pretrain": 2, "~/pretrain-wt/muon-vs-adamw": 6, "~/pretrain-wt/lr-warmup-sweep": 4, "~/pretrain-wt/soap-precond": 4,
          "~/pretrain-wt/schedule-free": 2, "~/pretrain-wt/wd-per-group": 2, "~/pretrain-wt/loss-spike-0412": 3}
TOOLS = [("Bash", 30, (2, 90)), ("Read", 28, (0.2, 1.5)), ("Edit", 16, (0.3, 2)), ("Grep", 10, (0.2, 2)), ("Write", 6, (0.3, 2)),
         ("WebFetch", 3, (2, 12)), ("WebSearch", 2, (4, 15)), ("mcp__github__create_pull_request", 1, (1, 4))]
INPUTS = {"Bash": ["python train.py --config configs/2b_proxy.yaml --optim muon --resume ckpt/step_060000",
                   "sbatch scripts/launch_sweep.sh configs/sweep_muon_lr.yaml", "python scripts/plot_loss.py runs/muon_* runs/adamw_* --x tokens",
                   "pytest tests/test_muon.py -x -q", "squeue -u $USER", "python scripts/update_ratio.py runs/muon_lr3e-3 --step 60000",
                   "tail -n 50 logs/run_0412/train.log", "python scripts/eval_checkpoint.py ckpt/step_180000 --suite heldout_ppl",
                   "python scripts/replay_steps.py --run 0412 --from 170000 --to 190000 --grad-clip 0.5",
                   "python scripts/profile_step.py --optim soap --precond-every 10"],
          "Read": ["optim/muon.py", "optim/soap.py", "optim/schedule_free.py", "train.py", "model/param_groups.py",
                   "configs/2b_proxy.yaml", "logs/run_0412/metrics.jsonl"],
          "Edit": ["optim/muon.py", "optim/soap.py", "configs/sweep_muon_lr.yaml", "model/param_groups.py", "train.py"],
          "Grep": ["weight_decay", "warmup_steps", "grad_clip", "beta2", "eps=", "nesterov", "precond_every"],
          "Write": ["scripts/update_ratio.py", "notes/loss_spike_180k.md", "configs/sweep_wd_groups.yaml", "scripts/replay_steps.py"],
          "WebFetch": ["https://example.com/papers/muon-optimizer"], "WebSearch": ["SOAP optimizer preconditioner update frequency"],
          "mcp__github__create_pull_request": ["Log update-to-weight ratio per parameter group"]}
TASKS = ["Run the LR sweep at 1/8 scale and summarise the curves", "Bisect the divergence between steps 58k and 62k",
         "Profile the optimizer step and report time per parameter group", "Port the preconditioner update to the new config",
         "Compare loss at matched tokens across the last six runs", "Check the weight-decay exclusions against the reference implementation",
         "Rerun the failing seeds with gradient clipping", "Find where the update-to-weight ratio first exceeds 1e-2"]
db = {"segments": [], "responses": [], "response_tools": [], "tool_calls": [], "events": [], "runs": {}}
sessions = []
last_response = {}                     # run id -> time of its previous response, to decide whether the prompt cache is still warm


def seg(t, secs, sid, project, agent, run, cat, detail):
    for a, b in ct.hour_split(t, t + secs):
        db["segments"].append((a, b, b - a, sid, project, agent, ct.CAT_LABEL[cat], detail, run))
    return t + secs


def respond(t, sid, project, agent, run, model, ctx, tools, wait, gen):
    """One API response. The prompt is read from the cache unless the cache has expired, in which case it is written again."""
    new = rnd.randint(500, 9000)
    one_hour = rnd.random() < 0.25
    gap = t - last_response.get(run, t)
    warm = run in last_response and gap < (3600 if one_hour else 300)
    u = {"input_tokens": rnd.randint(1, 12), "cache_read_input_tokens": ctx if warm else 0,
         "cache_creation_input_tokens": new if warm else ctx + new, "output_tokens": rnd.randint(150, 3200)}
    u["cache_creation"] = {"ephemeral_1h_input_tokens": u["cache_creation_input_tokens"] if one_hour else 0}
    u["output_tokens_details"] = {"thinking_tokens": int(u["output_tokens"] * rnd.uniform(0.1, 0.5))}
    last_response[run] = t
    c = ct.price(model, u)
    effort = rnd.choices(["medium", "high", "xhigh"], [6, 3, 1])[0]
    db["responses"].append((t, sid, project, agent, model, ", ".join(tools), u["input_tokens"], u["output_tokens"], u["cache_read_input_tokens"],
                            u["cache_creation_input_tokens"], u["output_tokens_details"]["thinking_tokens"], sum(c), *c, run, effort, wait, gen, None))
    for name in tools or ["Reply with no tool call"]:
        w = 1.0 / max(len(tools), 1)
        db["response_tools"].append((t, sid, project, agent, model, name, w, sum(c) * w))
    return ctx + new + u["output_tokens"]


def work(t, sid, project, agent, run, model, turns, ctx):
    """A run of model output followed by a tool call, repeated."""
    for _ in range(turns):
        wait, think = rnd.uniform(0.6, 3), rnd.uniform(1, 14)
        t = seg(t, wait, sid, project, agent, run, "model", "Waiting for the model to start")
        t = seg(t, think, sid, project, agent, run, "model", "Thinking")
        name, _, (lo, hi) = rnd.choices(TOOLS, [w for _, w, _ in TOOLS])[0]
        compose = rnd.uniform(2, 20) if name in ct.CODE_TOOLS else rnd.uniform(0.5, 3)
        t = seg(t, compose, sid, project, agent, run, *(("code", "Generating edits") if name in ct.CODE_TOOLS else ("model", "Composing tool calls")))
        ctx = respond(t, sid, project, agent, run, model, ctx, [name], wait, think + compose)
        d = rnd.uniform(lo, hi) * (rnd.choice([1, 1, 1, 6]) if name == "Bash" else 1)
        failed = rnd.random() < (0.06 if name == "Bash" else 0.01)
        db["tool_calls"].append((t, sid, project, agent, name, d, rnd.choice(INPUTS[name]), int(rnd.random() < 0.03), run, int(failed)))
        t = seg(t, d, sid, project, agent, run, *ct.tool_cat(name))
        if rnd.random() < 0.002:
            db["events"].append((t, sid, project, agent, run, "API error", rnd.choice(["rate_limit", "server_error"]), None, None))
        if rnd.random() < 0.004:
            db["events"].append((t, sid, project, agent, run, "Permission denied", rnd.choice(["permission-rule", "automode-blocked"]), None, None))
        if ctx > 450000:                                    # the conversation is summarised when it gets too long
            took = rnd.uniform(20, 70)
            db["events"].append((t, sid, project, agent, run, "Compaction", "", took, ctx))
            t = seg(t, took, sid, project, agent, run, "model", "Compacting context")
            ctx = rnd.randint(40000, 80000)
            last_response.pop(run, None)
    wait, write = rnd.uniform(0.6, 3), rnd.uniform(3, 12)
    t = seg(t + wait, write, sid, project, agent, run, "model", "Writing responses")
    return t, respond(t, sid, project, agent, run, model, ctx, [], None, write)


for n in range(400):
    project = rnd.choices(list(PROJECTS), [WEIGHT[p] for p in PROJECTS])[0]
    sid = f"demo-{n:04d}"
    day = rnd.choices(range(14), [14 - d * 0.5 for d in range(14)])[0]
    start = t = NOW - day * 86400 - rnd.uniform(0.5, 9) * 3600
    model = rnd.choices(["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"], [5, 4, 1])[0]
    ctx, subs = rnd.randint(60000, 180000), 0
    for _ in range(rnd.randint(2, 9)):                      # each of your messages starts a turn
        t, ctx = work(t, sid, project, "Main session", sid, model, rnd.randint(5, 30), ctx)
        if rnd.random() < 0.6:                              # hand part of the job to subagents and wait for them
            t0, longest = t, 0
            for _ in range(rnd.randint(3, 9)):
                subs += 1
                kind = rnd.choices(["Subagent: general-purpose", "Subagent: Explore", "Subagent: worker"], [6, 2, 2])[0]
                run = f"{sid}-agent-{subs:02d}"
                db["runs"][run] = rnd.choice(TASKS)
                end, _ = work(t0 + rnd.uniform(1, 5), sid, project, kind, run, model if kind != "Subagent: Explore" else "claude-haiku-5-5",
                              rnd.randint(25, 110), rnd.randint(30000, 90000))
                longest = max(longest, end - t0)
            t = seg(t0, longest, sid, project, "Main session", sid, "agents", "Idle while subagents were running")
            t, ctx = work(t, sid, project, "Main session", sid, model, rnd.randint(1, 5), ctx)
        if t > NOW - 120:
            break
        t = seg(t, min(rnd.choice([20, 45, 90, 240, 600, 1800]) * rnd.uniform(0.5, 1.5), NOW - 60 - t), sid, project,
                "Main session", sid, "user", "Idle until your next message")
    sessions.append({"id": sid, "client": ct.CLAUDE, "project": project, "title": rnd.choice(PROJECTS[project]), "start": start, "end": t,
                     "humans": rnd.randint(2, 9), "subagents": subs})

ct.DB = sys.argv[1] if len(sys.argv) > 1 else "llm_monitoring_demo.db"
ct.write_db(db, sessions)
print(f"{ct.DB}: {len(sessions)} sessions, {len(db['responses'])} responses, ${sum(r[11] for r in db['responses']):,.0f} at list prices")
