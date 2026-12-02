#!/usr/bin/env python3
"""claude-time: where the time goes in Claude Code sessions.

Reads the transcripts Claude Code already writes under ~/.claude/projects,
classifies every second of each session into a category, and writes a local
dashboard. Stdlib only. Nothing is estimated: every number comes from recorded
timestamps, and time that cannot be attributed is reported as such.
"""
import argparse, bisect, datetime as dt, glob, hashlib, json, os, re, sqlite3, subprocess, sys, time, webbrowser
from collections import defaultdict

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
CACHE = os.path.join(HOME, ".claude", "cache", "claude-time")
OUT = os.path.join(HOME, ".claude", "time-dashboard")
DB = os.path.join(CACHE, "claude_time.db")
HERE = os.path.dirname(os.path.realpath(__file__))
CACHE_VERSION = 6

# Top-level categories, in display order.
CATS = ["model", "code", "cmd", "tools", "agents", "user", "off"]
CAT_LABEL = {
    "model": "Model generating",
    "code": "Writing code",
    "cmd": "Running commands",
    "tools": "Reading and other tools",
    "agents": "Waiting on subagents and background work",
    "user": "Waiting for you",
    "off": "Mac asleep or unattributed",
}
CODE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
CMD_TOOLS = {"Bash", "BashOutput"}
AGENT_TOOLS = {"Agent", "Task", "Workflow", "TaskOutput", "SendMessage"}
USER_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
READ_TOOLS = {"Read", "Grep", "Glob", "LS", "ToolSearch", "NotebookRead"}


# USD per million tokens at Anthropic API list prices: (input, output, cache read).
# Source: https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-02.
# Cache writes are 1.25x input for the 5-minute cache and 2x for the 1-hour cache.
# Longest prefix wins, so dated ids such as claude-sonnet-4-5-20250929 match their family.
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20), "claude-mythos-5-2": (8, 40, 0.20),
    "claude-fable-5-1": (10, 50, 0.25), "claude-mythos-5-1": (10, 50, 0.25),
    "claude-fable-5": (10, 50, 1.0), "claude-mythos-5": (10, 50, 1.0),
    "claude-opus-5-5": (4, 20, 0.20), "claude-opus-5": (5, 25, 0.50),
    "claude-opus-4-8": (5, 25, 0.50), "claude-opus-4-7": (5, 25, 0.50),
    "claude-opus-4-6": (5, 25, 0.50), "claude-opus-4-5": (5, 25, 0.50),
    "claude-opus-4-1": (15, 75, 1.50), "claude-opus-4": (15, 75, 1.50),
    "claude-sonnet-5-5": (2, 10, 0.10), "claude-sonnet-5": (2, 10, 0.20),
    "claude-sonnet-4-6": (3, 15, 0.30), "claude-sonnet-4-5": (3, 15, 0.30), "claude-sonnet-4": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1, 5, 0.10),
}
HAIKU_55_LONG = (0.50, 2.50, 0.05)          # Claude Haiku 5.5 when the prompt is over 100,000 tokens
FAST = {"claude-fable-5-2": (16, 80), "claude-mythos-5-2": (16, 80), "claude-opus-5-5": (8, 40), "claude-opus-5": (10, 50)}
WEB_SEARCH = 10 / 1000                       # USD per web search request


def price(model, u):
    """List-price cost in USD of one API response's usage block, as components
    [uncached input, 5-minute cache writes, 1-hour cache writes, cache reads, visible output, thinking output,
    web searches], or None for a model with no known price."""
    key = max((k for k in PRICES if model.startswith(k)), key=len, default=None)
    if key is None:
        return None
    pin, pout, pread = PRICES[key]
    inp = u.get("input_tokens") or 0
    out = u.get("output_tokens") or 0
    cread = u.get("cache_read_input_tokens") or 0
    cwrite = u.get("cache_creation_input_tokens") or 0
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5m = cwrite - w1h                       # a write with no recorded duration is priced as 5-minute
    if key == "claude-haiku-5-5" and inp + cread + cwrite > 100_000:
        pin, pout, pread = HAIKU_55_LONG
    if u.get("speed") == "fast" and key in FAST:
        ratio = pread / pin                  # cache multipliers apply on top of fast-mode prices
        pin, pout = FAST[key]
        pread = pin * ratio
    think = min((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0, out)
    geo = 1.1 if u.get("inference_geo") == "us" else 1.0
    comps = [inp * pin, w5m * pin * 1.25, w1h * pin * 2, cread * pread, (out - think) * pout, think * pout]
    comps = [c * geo / 1e6 for c in comps]
    comps.append(((u.get("server_tool_use") or {}).get("web_search_requests") or 0) * WEB_SEARCH)
    return comps


def tool_cat(name):
    """(category, detail) for time spent while a tool call is executing."""
    if name in CODE_TOOLS:
        return "code", "Applying edits"
    if name in CMD_TOOLS:
        return "cmd", "Shell commands"
    if name in AGENT_TOOLS:
        return "agents", "Blocked on a subagent call"
    if name in ("Yield", "Monitor"):
        return "agents", "Yielding until background work reports"
    if name in USER_TOOLS:
        return "user", "Answering a question or plan"
    if name in READ_TOOLS:
        return "tools", "Reading and searching files"
    if name.startswith("Web"):
        return "tools", "Web"
    if name.startswith("mcp__"):
        return "tools", "MCP tools"
    return "tools", "Other tools"


def ts(s):
    # "2026-11-30T06:52:00.100Z" -> epoch seconds
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def activity(tool):
    """Label for what an API response did, used to attribute its cost."""
    return tool


def summarize_input(name, inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "file_path", "description", "pattern", "url", "query", "skill", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            return " ".join(v.split())[:160]
    return ""


# ---------------------------------------------------------------- parsing

def parse_file(path):
    """Reduce one transcript to a compact event list.

    Events (lists, to keep the cache small):
      ["A", t, msg_id, block, tool_name, tool_id, dur_ms, summary, api_error]
      ["U", t, kind, [tool_use_ids], prompted]   kind: result|human|task|peer|meta
      ["C", t, dur_ms]                           compaction finished
      ["K", t, model, in, out, cache_read, cache_write, thinking, cost_components, [tools called]]
                                                 usage, once per API response
    """
    ev, meta = [], {"cwd": None, "title": None, "humans": 0}
    usage, acts = {}, defaultdict(list)
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            if not ('"type":"assistant"' in line or '"type":"user"' in line or '"compactMetadata"' in line):
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            typ = d.get("type")
            t = ts(d.get("timestamp") or "")
            if t is None:
                continue
            if meta["cwd"] is None and d.get("cwd"):
                meta["cwd"] = d["cwd"]
            if typ == "assistant":
                m = d.get("message") or {}
                mid = m.get("id") or d.get("uuid")
                err = bool(d.get("isApiErrorMessage"))
                u = m.get("usage")
                if isinstance(u, dict) and not err:
                    usage[mid] = [t, m.get("model") or "", u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                                  u.get("cache_read_input_tokens") or 0, u.get("cache_creation_input_tokens") or 0,
                                  (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0,
                                  price(m.get("model") or "", u)]
                content = m.get("content")
                if not isinstance(content, list):
                    content = [{"type": "text"}]
                for b in content:
                    bt = b.get("type")
                    if bt == "tool_use":
                        if (b.get("name") or "?") not in acts[mid]:
                            acts[mid].append(b.get("name") or "?")
                        ev.append(["A", t, mid, "tool", b.get("name") or "?", b.get("id"),
                                   d.get("toolInputStreamMs"), summarize_input(b.get("name"), b.get("input")), err])
                    elif bt in ("thinking", "redacted_thinking"):
                        ev.append(["A", t, mid, "think", None, None, d.get("thinkingDurationMs"), "", err])
                    else:
                        ev.append(["A", t, mid, "text", None, None, None, "", err])
            elif typ == "user":
                m = d.get("message") or {}
                content = m.get("content")
                ids, text = [], ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    for b in content:
                        if b.get("type") == "tool_result":
                            ids.append(b.get("tool_use_id"))
                        elif b.get("type") == "text" and not text:
                            text = b.get("text") or ""
                origin = d.get("origin")
                okind = origin.get("kind") if isinstance(origin, dict) else None
                if ids:
                    kind = "result"
                elif okind == "human":
                    kind = "human"
                elif okind == "task-notification" or text.lstrip().startswith("<task-notification"):
                    kind = "task"
                elif okind == "peer":
                    kind = "peer"
                elif okind or d.get("isMeta") or d.get("isCompactSummary") or text.lstrip().startswith(
                        ("<command-", "<local-command", "<system-reminder", "Caveat:", "[Request interrupted")):
                    kind = "meta"
                else:
                    kind = "human"  # older transcripts carry no origin field
                if kind == "human":
                    meta["humans"] += 1
                    if not meta["title"] and text.strip():
                        meta["title"] = " ".join(text.split())[:100]
                pd = d.get("permissionDecision")
                prompted = isinstance(pd, dict) and str(pd.get("source", "")).startswith("user")
                ev.append(["U", t, kind, ids, prompted])
            elif typ == "system" and isinstance(d.get("compactMetadata"), dict):
                ev.append(["C", t, d["compactMetadata"].get("durationMs")])
    for mid, u in usage.items():
        ev.append(["K"] + u + [acts.get(mid, [])])
    ev.sort(key=lambda e: e[1])
    return {"events": ev, "meta": meta}


def load(path):
    st = os.stat(path)
    key = hashlib.sha1(path.encode()).hexdigest()
    cp = os.path.join(CACHE, key + ".json")
    try:
        with open(cp) as fh:
            c = json.load(fh)
        if c["v"] == CACHE_VERSION and c["size"] == st.st_size and c["mtime"] == st.st_mtime:
            return c["data"], True
    except Exception:
        pass
    data = parse_file(path)
    with open(cp, "w") as fh:
        json.dump({"v": CACHE_VERSION, "size": st.st_size, "mtime": st.st_mtime, "data": data}, fh)
    return data, False


# ---------------------------------------------------------------- sleep log

def sleep_intervals():
    """Mac sleep intervals from `pmset -g log`, merged with those seen on earlier runs
    (the system log only keeps a few days). Returns (sorted [[start, end]], recorded_since)."""
    cp = os.path.join(CACHE, "sleep.json")
    try:
        known = json.load(open(cp))
    except Exception:
        known = {"intervals": [], "since": None}
    try:
        out = subprocess.run(["pmset", "-g", "log"], capture_output=True, text=True, timeout=60).stdout
    except Exception:
        out = ""
    rx = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}) (Sleep|Wake|DarkWake)\s*\t")
    cur, new, first = None, [], None
    for line in out.splitlines():
        m = rx.match(line)
        if not m:
            continue
        t = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S %z").timestamp()
        first = first or t
        if m.group(2) == "Sleep":
            cur = cur or t
        elif cur is not None:
            new.append([cur, t])
            cur = None
    iv = sorted(known["intervals"] + new)
    merged = []
    for a, b in iv:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    since = min(x for x in (known.get("since"), first) if x) if (known.get("since") or first) else None
    json.dump({"intervals": merged, "since": since}, open(cp, "w"))
    return merged, since


def subtract(a, b, ivs, starts):
    """Split [a, b) into (awake pieces, covered pieces) against sorted intervals."""
    out_free, out_cov = [], []
    i = max(bisect.bisect_right(starts, a) - 1, 0)
    cur = a
    while i < len(ivs) and ivs[i][0] < b:
        s, e = ivs[i]
        if e > cur:
            if s > cur:
                out_free.append((cur, min(s, b)))
            out_cov.append((max(s, cur), min(e, b)))
            cur = max(cur, min(e, b))
        i += 1
    if cur < b:
        out_free.append((cur, b))
    return out_free, out_cov


# ---------------------------------------------------------------- classification

def classify(events, sub_spans=None):
    """Turn an event list into segments [(t0, t1, cat, detail)] that partition the
    track's time, plus the list of completed tool calls."""
    segs, calls = [], []
    pending = {}          # tool_id -> (name, start, summary)
    idle = False          # turn finished, nothing running
    prev = None
    evs = [e for e in events if e[0] != "K"]
    n = len(evs)

    def next_wake(i):
        # what ends the idle period starting before evs[i]?
        for j in range(i, n):
            e = evs[j]
            if e[0] == "A":
                return None
            if e[0] == "U" and e[2] in ("human", "task", "peer"):
                return e[2]
        return None

    for i, e in enumerate(evs):
        t = e[1]
        if prev is not None and t > prev[1]:
            a, b = prev[1], t
            gap = b - a
            if e[0] == "C":
                segs.append((a, b, "model", "Compacting context"))
            elif pending:
                cats = defaultdict(float)
                for name, _, _ in pending.values():
                    cats[tool_cat(name)] += 1
                tot = sum(cats.values())
                # concurrent calls of different kinds share the wall-clock time equally
                cur = a
                for (c, dtl), w in cats.items():
                    nxt = cur + gap * w / tot
                    segs.append((cur, nxt, c, dtl))
                    cur = nxt
            elif e[0] == "A" and not idle:
                if e[8]:
                    segs.append((a, b, "model", "API errors and retries"))
                else:
                    blk = e[3]
                    if blk == "think":
                        cat, dtl = "model", "Thinking"
                    elif blk == "tool":
                        cat, dtl = ("code", "Generating edits") if e[4] in CODE_TOOLS else ("model", "Composing tool calls")
                    else:
                        cat, dtl = "model", "Writing responses"
                    dur = (e[6] or 0) / 1000.0
                    new_msg = not (prev[0] == "A" and prev[2] == e[2])
                    if new_msg and dur and gap > dur:
                        segs.append((a, b - dur, "model", "Waiting for the model to start"))
                        segs.append((b - dur, b, cat, dtl))
                    else:
                        segs.append((a, b, cat, dtl))
            elif idle or e[0] == "U":
                # nothing is running and the model has not been handed anything new
                wake = next_wake(i)
                if wake == "human":
                    cat, dtl = "user", "Idle until your next message"
                elif wake in ("task", "peer"):
                    cat, dtl = "agents", "Idle until background work reported"
                else:
                    cat, dtl = "off", "Unattributed"
                if cat == "user" and sub_spans:
                    free, cov = subtract(a, b, sub_spans, [s[0] for s in sub_spans])
                    for x, y in free:
                        segs.append((x, y, cat, dtl))
                    for x, y in cov:
                        segs.append((x, y, "agents", "Idle while subagents were running"))
                else:
                    segs.append((a, b, cat, dtl))
            else:
                segs.append((a, b, "off", "Unattributed"))
        # apply event
        if e[0] == "A":
            if prev is None or not (prev[0] == "A" and prev[2] == e[2]):
                pending.clear()  # a new model message means earlier calls are no longer running
            idle = False
            if e[3] == "tool" and e[5]:
                pending[e[5]] = (e[4], t, e[7])
        elif e[0] == "U":
            if e[2] == "result":
                for tid in e[3]:
                    p = pending.pop(tid, None)
                    if p:
                        calls.append((p[1], t - p[1], p[0], p[2], bool(e[4])))
            elif e[2] == "human":
                pending.clear()
            if e[2] != "meta":
                idle = False  # a result or an incoming message hands control back to the model
        if e[0] == "A" and not pending:
            idle = True   # provisional: stays true only if a non-result user row comes next
        elif e[0] == "A":
            idle = False
        prev = e
    segs.sort()
    return segs, calls


def project_name(cwd):
    """Short project label for a session's working directory. Sessions started inside a Claude scratchpad
    or a system temp directory are grouped, so throwaway directories do not each become a project."""
    m = re.match(r"/private/tmp/claude-\d+/-Users-[^-/]+-([^/]+)/", cwd)
    if m:
        return "scratchpad of " + m.group(1)
    if cwd.startswith(("/private/var/folders/", "/var/folders/", "/tmp/", "/private/tmp/")):
        return "temp directories"
    return cwd.replace(HOME, "~", 1)


def day_split(a, b):
    """Yield (day, seconds) pieces of [a, b) cut at local midnights."""
    while a < b:
        d = dt.datetime.fromtimestamp(a)
        nxt = (d.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)).timestamp()
        if nxt <= a:
            nxt = a + 86400
        e = min(b, nxt)
        yield d.strftime("%Y-%m-%d"), a, e
        a = e


# ---------------------------------------------------------------- build

def build(verbose=True):
    os.makedirs(CACHE, exist_ok=True)
    sleeps, sleep_since = sleep_intervals()
    sleep_starts = [s[0] for s in sleeps]
    mains = sorted(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")))
    sessions, rows, toolrows, tokrows, slow = [], [], [], [], []
    seg_out = {}
    db = {"segments": [], "responses": [], "response_tools": [], "tool_calls": []}
    parsed = 0
    t_start = time.time()
    for n, mp in enumerate(mains):
        sid = os.path.basename(mp)[:-6]
        main, hit = load(mp)
        parsed += not hit
        subs = []
        for sp in sorted(glob.glob(os.path.join(os.path.dirname(mp), sid, "**", "*.jsonl"), recursive=True)):
            sd, hit = load(sp)
            parsed += not hit
            if sd["events"]:
                try:
                    sd["agent"] = "Subagent: " + (json.load(open(sp[:-6] + ".meta.json")).get("agentType") or "unknown")
                except Exception:
                    sd["agent"] = "Subagent: unknown"
                subs.append(sd)
        if verbose and not hit and n % 20 == 0:
            print(f"\r  reading transcripts {n + 1}/{len(mains)}", end="", file=sys.stderr)
        if not main["events"]:
            continue
        spans = sorted([s["events"][0][1], s["events"][-1][1]] for s in subs)
        merged = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        cwd = main["meta"]["cwd"] or os.path.basename(os.path.dirname(mp))
        project = project_name(cwd)
        si = len(sessions)
        acc = defaultdict(float)       # (day, track, cat, detail) -> seconds
        tacc = defaultdict(lambda: [0, 0.0, 0.0, 0])  # (day, track, tool) -> [calls, secs, max, prompted]
        # (day, track, model, agent, activity) -> [responses, in, out, cread, cwrite, thinking, usd, unpriced, 7 cost components]
        kacc = defaultdict(lambda: [0.0] * 15)
        timeline = []
        for track, data, sp in [(0, main, merged)] + [(1, s, None) for s in subs]:
            segs, calls = classify(data["events"], sp)
            agent = data.get("agent", "Main session")
            for a, b, cat, dtl in segs:
                if track == 1 and cat == "user" and dtl.startswith("Idle"):
                    cat, dtl = "agents", "Idle until the lead's next message"
                free, cov = subtract(a, b, sleeps, sleep_starts)
                for pieces, c2, d2 in ((free, cat, dtl), (cov, "off", "Mac asleep")):
                    for x, y in pieces:
                        for p, q in hour_split(x, y):
                            db["segments"].append((p, q, q - p, sid, project, agent, CAT_LABEL[c2], d2))
                        for day, p, q in day_split(x, y):
                            acc[(day, track, c2, d2)] += q - p
                        if track == 0:
                            ci = CATS.index(c2)
                            if timeline and timeline[-1][2] == ci and timeline[-1][3] == d2 and abs(timeline[-1][1] - x) < 1e-6:
                                timeline[-1][1] = y
                            else:
                                timeline.append([x, y, ci, d2])
            for st, dur, name, summ, prompted in calls:
                db["tool_calls"].append((st, sid, project, agent, name, dur, summ, int(prompted)))
                day = dt.datetime.fromtimestamp(st).strftime("%Y-%m-%d")
                r = tacc[(day, track, name)]
                r[0] += 1; r[1] += dur; r[2] = max(r[2], dur); r[3] += prompted
                if dur >= 20:
                    slow.append([round(dur, 1), int(st), si, track, name, summ, int(prompted)])
            for e in data["events"]:
                if e[0] != "K":
                    continue
                c = e[8] or [None] * 7
                db["responses"].append((e[1], sid, project, agent, e[2], ", ".join(e[9]), e[3], e[4], e[5], e[6], e[7],
                                        sum(e[8]) if e[8] else None, *c))
                day = dt.datetime.fromtimestamp(e[1]).strftime("%Y-%m-%d")
                # a response that called several tools is shared equally between them
                names = [activity(n) for n in e[9]] or ["Reply with no tool call"]
                w = 1.0 / len(names)
                for name in names:
                    db["response_tools"].append((e[1], sid, project, agent, e[2], name, w, sum(e[8]) * w if e[8] else None))
                    r = kacc[(day, track, e[2], agent, name)]
                    r[0] += w
                    for i in range(5):
                        r[1 + i] += e[3 + i] * w
                    if e[8] is None:
                        r[7] += w
                    else:
                        r[6] += sum(e[8]) * w
                        for i in range(7):
                            r[8 + i] += e[8][i] * w
        timeline.sort()
        ev = main["events"]
        sessions.append({"id": sid, "project": project, "title": main["meta"]["title"] or "(no prompt text)",
                         "start": int(ev[0][1]), "end": int(ev[-1][1]), "humans": main["meta"]["humans"],
                         "subagents": len(subs)})
        for (day, track, cat, dtl), s in acc.items():
            if s >= 0.05:
                rows.append([day, si, track, CATS.index(cat), dtl, round(s, 1)])
        for (day, track, name), r in tacc.items():
            toolrows.append([day, si, track, name, r[0], round(r[1], 1), round(r[2], 1), r[3]])
        for (day, track, model, agent, act), r in kacc.items():
            tokrows.append([day, si, track, model, agent, act] + [round(v, 2) for v in r[:6]] + [round(v, 5) for v in r[6:]])
        seg_out[sid] = [[round(a, 1), round(b, 1), c, d] for a, b, c, d in timeline if b - a >= 0.05]
    if verbose:
        print(f"\r  {len(mains)} sessions, {parsed} transcript files re-read, {time.time() - t_start:.1f}s" + " " * 20, file=sys.stderr)
    slow.sort(reverse=True)
    data = {"generated": int(time.time()), "cats": CATS, "catLabels": CAT_LABEL, "sessions": sessions,
            "rows": rows, "tools": toolrows, "tokens": tokrows, "slow": slow[:3000],
            "sleepSince": int(sleep_since) if sleep_since else None}
    write_db(db, sessions)
    return data, seg_out


def hour_split(a, b):
    """Yield pieces of [a, b) cut at hour boundaries, so any time bucket of an hour or more sums exactly."""
    while a < b:
        e = min(b, (int(a) // 3600 + 1) * 3600)
        yield a, e
        a = e


SCHEMA = """
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, project TEXT, title TEXT, started REAL, ended REAL,
    your_messages INTEGER, subagents INTEGER);
-- Every second of every session, as classified intervals cut at hour boundaries.
CREATE TABLE segments (ts REAL, ts_end REAL, secs REAL, session_id TEXT, project TEXT, agent TEXT, category TEXT, detail TEXT);
-- One row per API response. usd is the cost at Anthropic API list prices; the usd_* columns are its parts.
CREATE TABLE responses (ts REAL, session_id TEXT, project TEXT, agent TEXT, model TEXT, tools TEXT,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, thinking_tokens INTEGER,
    usd REAL, usd_input REAL, usd_cache_write_5m REAL, usd_cache_write_1h REAL, usd_cache_read REAL,
    usd_output_visible REAL, usd_output_thinking REAL, usd_web_search REAL);
-- One row per (response, tool it called). A response that called several tools is shared equally between them.
CREATE TABLE response_tools (ts REAL, session_id TEXT, project TEXT, agent TEXT, model TEXT, tool TEXT, responses REAL, usd REAL);
-- One row per completed tool call.
CREATE TABLE tool_calls (ts REAL, session_id TEXT, project TEXT, agent TEXT, tool TEXT, secs REAL, input TEXT, asked_user INTEGER);
CREATE INDEX segments_ts ON segments (ts);
CREATE INDEX segments_session ON segments (session_id, ts);
CREATE INDEX responses_ts ON responses (ts);
CREATE INDEX response_tools_ts ON response_tools (ts);
CREATE INDEX tool_calls_ts ON tool_calls (ts);
"""


def write_db(db, sessions):
    """Write everything to a fresh SQLite file and swap it in, so readers never see a half-written database."""
    tmp = DB + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                    [(s["id"], s["project"], s["title"], s["start"], s["end"], s["humans"], s["subagents"]) for s in sessions])
    for table, rows in db.items():
        if rows:
            con.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    con.commit()
    con.close()
    os.replace(tmp, DB)


def write_dashboard(data, seg_out):
    os.makedirs(os.path.join(OUT, "sessions"), exist_ok=True)
    with open(os.path.join(OUT, "data.js"), "w") as fh:
        fh.write("window.CT_DATA=" + json.dumps(data, separators=(",", ":")) + ";")
    for sid, segs in seg_out.items():
        p = os.path.join(OUT, "sessions", sid + ".js")
        body = "window.CT_SESSION&&window.CT_SESSION(" + json.dumps(sid) + "," + json.dumps(segs, separators=(",", ":")) + ");"
        try:
            if open(p).read() == body:
                continue
        except Exception:
            pass
        with open(p, "w") as fh:
            fh.write(body)
    with open(os.path.join(HERE, "dashboard.html")) as src, open(os.path.join(OUT, "index.html"), "w") as dst:
        dst.write(src.read())
    return os.path.join(OUT, "index.html")


def serve(port):
    """Serve the dashboard on 127.0.0.1 and keep it fresh. The page is served at once from the last
    build. If that build is over a minute old, a rebuild starts in the background (2 to 8 s) and the
    page swaps the new data in when /stamp shows it has finished. A rebuild every 10 minutes keeps the
    SQLite database fresh for Grafana and keeps saving the Mac's sleep log, which macOS only retains
    for about a week."""
    import functools, http.server, threading
    lock, last, stamp = threading.Lock(), [0.0], [0]

    def rebuild(max_age):
        with lock:
            if time.time() - last[0] < max_age:
                return
            try:
                data, segs = build(verbose=False)
                write_dashboard(data, segs)
                last[0] = time.time()
                stamp[0] = data["generated"]
            except Exception as e:  # keep serving the previous build
                print(f"rebuild failed: {e!r}", file=sys.stderr, flush=True)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/stamp":
                body = str(stamp[0]).encode()   # equals CT_DATA.generated of the build now on disk
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path in ("/", "/index.html"):
                threading.Thread(target=rebuild, args=(60,), daemon=True).start()
            super().do_GET()

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, *a):
            pass

    def periodic():
        # Grafana reads the database directly and cannot ask for a rebuild, so keep it at most 10 minutes old.
        # A rebuild is about 10 s of CPU, so this costs under 2% of one core.
        while True:
            time.sleep(600)
            rebuild(540)

    rebuild(0)
    threading.Thread(target=periodic, daemon=True).start()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Handler, directory=OUT))
    print(f"claude-time serving http://127.0.0.1:{port}", file=sys.stderr, flush=True)
    srv.serve_forever()


def watch(interval=600):
    """Rebuild the database on a timer, with no web server. Grafana reads the database directly and cannot
    ask for a rebuild, so this keeps it at most 10 minutes old. A rebuild is about 10 s of CPU, which is
    under 2% of one core. Each rebuild also saves the Mac's sleep log, which macOS keeps for about a week."""
    print(f"claude-time rebuilding every {interval} s", file=sys.stderr, flush=True)
    while True:
        try:
            build(verbose=False)
        except Exception as e:  # keep the previous database and try again next time
            print(f"rebuild failed: {e!r}", file=sys.stderr, flush=True)
        time.sleep(interval)


def fmt(s):
    if s >= 3600:
        return f"{s / 3600:.1f}h"
    if s >= 60:
        return f"{s / 60:.0f}m"
    return f"{s:.0f}s"


def text_report(data, days, project):
    cutoff = (dt.date.today() - dt.timedelta(days=days - 1)).isoformat() if days else ""
    keep = lambda day, si: day >= cutoff and (not project or project in data["sessions"][si]["project"])
    cat, det = defaultdict(float), defaultdict(float)
    for day, si, track, ci, dtl, s in data["rows"]:
        if keep(day, si):
            cat[(track, ci)] += s
            det[(track, ci, dtl)] += s
    scope = f"last {days} days" if days else "all time"
    print(f"Claude Code time, {scope}" + (f", projects matching '{project}'" if project else ""))
    for track, name in ((0, "Main sessions"), (1, "Subagents (summed agent time)")):
        tot = sum(v for (t, _), v in cat.items() if t == track)
        if not tot:
            continue
        print(f"\n{name}: {fmt(tot)}")
        for ci, c in enumerate(data["cats"]):
            v = cat.get((track, ci), 0)
            if not v:
                continue
            print(f"  {data['catLabels'][c]:<44}{fmt(v):>7} {100 * v / tot:5.1f}%")
            for (t, c2, dtl), s in sorted(det.items(), key=lambda kv: -kv[1]):
                if t == track and c2 == ci and s >= 1:
                    print(f"      {dtl:<40}{fmt(s):>7}")
    tools = defaultdict(lambda: [0, 0.0, 0.0])
    for day, si, track, name, n, s, mx, _ in data["tools"]:
        if keep(day, si):
            r = tools[name]; r[0] += n; r[1] += s; r[2] = max(r[2], mx)
    print("\nTools by total time (calls, total, longest)")
    for name, r in sorted(tools.items(), key=lambda kv: -kv[1][1])[:12]:
        print(f"  {name:<40}{r[0]:>6} {fmt(r[1]):>7} {fmt(r[2]):>7}")
    tok = defaultdict(lambda: [0, 0, 0, 0, 0, 0, 0.0, 0])
    for day, si, track, model, _agent, _act, *r in data["tokens"]:
        if keep(day, si):
            for i, v in enumerate(r[:8]):
                tok[model][i] += v
    print("\nTokens by model (API responses, uncached input, cache writes, cache reads, output, of which thinking, "
          "cost at API list prices)")
    for model, r in sorted(tok.items(), key=lambda kv: -kv[1][6]):
        cost = f"${r[6]:>10,.2f}" + (f" ({r[7]:.0f} responses unpriced)" if r[7] else "")
        print(f"  {model or '(unknown)':<28}{r[0]:>7.0f} {r[1]:>12,.0f} {r[4]:>13,.0f} {r[3]:>15,.0f} {r[2]:>12,.0f} {r[5]:>12,.0f} {cost}")
    print(f"  {'Total':<28}{'':>7} {'':>12} {'':>13} {'':>15} {'':>12} {'':>12} ${sum(r[6] for r in tok.values()):>10,.2f}")
    print("\nSlowest calls")
    shown = 0
    for dur, st, si, track, name, summ, prompted in data["slow"]:
        if keep(dt.datetime.fromtimestamp(st).strftime("%Y-%m-%d"), si):
            print(f"  {fmt(dur):>6}  {dt.datetime.fromtimestamp(st):%m-%d %H:%M}  {name}: {summ[:90]}")
            shown += 1
            if shown == 10:
                break
    if data["sleepSince"]:
        print(f"\nMac sleep is recorded from {dt.datetime.fromtimestamp(data['sleepSince']):%Y-%m-%d}; "
              "before that, sleep cannot be separated from the category it fell in.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--text", action="store_true", help="print a summary to the terminal instead of opening the dashboard")
    ap.add_argument("--days", type=int, default=7, help="window for --text (0 = all time, default 7)")
    ap.add_argument("--project", default="", help="substring filter on project path for --text")
    ap.add_argument("--no-open", action="store_true", help="write the dashboard without opening it")
    ap.add_argument("--serve", action="store_true", help="run as a local web server that rebuilds on page load")
    ap.add_argument("--port", type=int, default=8378, help="port for --serve (default 8378)")
    ap.add_argument("--watch", action="store_true", help="rebuild the database every 10 minutes, with no web server (for Grafana)")
    a = ap.parse_args()
    if a.watch:
        watch()
        return
    if a.serve:
        serve(a.port)
        return
    data, seg_out = build()
    if a.text:
        text_report(data, a.days, a.project)
        return
    path = write_dashboard(data, seg_out)
    print(path)
    if not a.no_open:
        webbrowser.open("file://" + path)


if __name__ == "__main__":
    main()
