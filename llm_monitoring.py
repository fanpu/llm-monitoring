#!/usr/bin/env python3
"""llm-monitoring: where the time, tokens and money go in local coding sessions.

Reads local Claude Code, Codex and Antigravity CLI transcripts, estimates API costs, prints a summary,
and writes a SQLite database for Grafana. Stdlib only.
"""
import argparse, bisect, datetime as dt, glob, hashlib, json, os, re, shlex, socket, sqlite3, subprocess, sys, tempfile, time
from collections import defaultdict

HOME = os.path.expanduser("~")
# Claude Code keeps its files in ~/.claude unless CLAUDE_CONFIG_DIR points elsewhere.
PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude"), "projects")
CODEX_HOME = os.path.expanduser(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"))
ANTIGRAVITY_HOME = os.path.expanduser(os.environ.get("ANTIGRAVITY_DIR") or os.path.join(HOME, ".gemini", "antigravity-cli"))
CLAUDE, CODEX, ANTIGRAVITY = "Claude Code", "Codex", "Antigravity CLI"
CACHE = os.path.join(HOME, ".cache", "llm-monitoring")
DB = os.path.join(CACHE, "llm_monitoring.db")
MACHINE = os.environ.get("LLM_MONITORING_MACHINE") or socket.gethostname().split(".")[0]
# Optional JSON list of transcripts copied from other machines, each
# {"machine", "home", "claude_projects", "codex_home", "antigravity_dir"}; "home" is that machine's home directory.
REMOTES = os.environ.get("LLM_MONITORING_REMOTES")   # default: remotes.json in CACHE
CACHE_VERSION = 11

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

# Standard API rates per million text tokens: (uncached input, output, cache read).
# Sources: https://developers.openai.com/api/docs/pricing and https://ai.google.dev/gemini-api/docs/pricing (2026-12-12).
OPENAI_PRICES = {"gpt-6.3-astra": (8, 40, 0.40), "gpt-6.2-astra": (8, 40, 0.40), "gpt-6.2-sol": (2, 10, 0.10),
                 "gpt-6.1-sol": (2, 10, 0.10), "gpt-6-luna": (0.10, 0.50, 0.01)}
GEMINI_PRICES = {"gemini-4-carbon": (4, 20, 0.20), "gemini-4-neon": (3, 15, 0.15), "gemini-4-hydrogen": (1.50, 7.50, 0.075)}


def list_price(client, model, inp, out, read, write, thinking):
    if client == CODEX:
        model = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
        rates = OPENAI_PRICES.get(model)
        # The rollout records a write count but has no cache retention period to price it with.
        if rates is None or write:
            return None
        pin, pout, pread = rates
        if inp + read > 272_000:
            pin, pout, pread = 2 * pin, 1.5 * pout, 2 * pread
    else:
        model = re.sub(r"-(minimal|low|medium|high|xhigh)$", "", model)
        rates = GEMINI_PRICES.get(model)
        if rates is None:
            return None
        pin, pout, pread = rates
    # When the log gives only total output, retain its spend separately from the visible/thinking split.
    visible = out - thinking if thinking is not None else None
    return [inp * pin / 1e6, 0.0, 0.0, read * pread / 1e6,
            visible * pout / 1e6 if visible is not None else None,
            thinking * pout / 1e6 if thinking is not None else None, 0.0,
            out * pout / 1e6 if thinking is None else None]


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
      ["U", t, kind, [tool_use_ids], prompted, [ids of failed calls]]   kind: result|human|task|peer|meta
      ["C", t, dur_ms, tokens_before]                  compaction finished
      ["X", t, kind, detail]                           API error, interruption or permission denial
      ["K", t, model, in, out, cache_read, cache_write, thinking, cost_components, [tools called], msg_id, effort]
                                                       usage, once per API response
    """
    ev, meta = [], {"cwd": None, "title": None, "humans": 0}
    usage, acts, effort = {}, defaultdict(list), {}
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
                if err:
                    ev.append(["X", t, "API error", str(d.get("error") or "unknown")[:60]])
                if d.get("effort") or d.get("perTurnEffort"):
                    effort[mid] = d.get("effort") or d.get("perTurnEffort")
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
                ids, failed, text = [], [], ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    for b in content:
                        if b.get("type") == "tool_result":
                            ids.append(b.get("tool_use_id"))
                            if b.get("is_error"):
                                failed.append(b.get("tool_use_id"))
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
                ev.append(["U", t, kind, ids, prompted, failed])
                if d.get("toolDenialKind"):
                    ev.append(["X", t, "Permission denied", str(d["toolDenialKind"])[:60]])
                if text.lstrip().startswith("[Request interrupted"):
                    ev.append(["X", t, "Interrupted by you", ""])
            elif typ == "system" and isinstance(d.get("compactMetadata"), dict):
                ev.append(["C", t, d["compactMetadata"].get("durationMs"), d["compactMetadata"].get("preTokens")])
    for mid, u in usage.items():
        ev.append(["K"] + u + [acts.get(mid, []), mid, effort.get(mid)])
    ev.sort(key=lambda e: e[1])
    return {"events": ev, "meta": meta}


def json_lines(path):
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


CODEX_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens",
                      "reasoning_output_tokens", "total_tokens")


def token_tuple(usage, fields):
    if not isinstance(usage, dict):
        return None
    values = tuple(usage.get(field, 0) for field in fields)
    return values if all(type(value) is int and value >= 0 for value in values) else None


def prompt_title(text):
    return " ".join(text.split())[:100] if isinstance(text, str) else ""


def codex_command(item, ended):
    duration = item.get("duration")
    argv = item.get("command")
    if not isinstance(duration, dict) or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return None
    seconds = token_tuple(duration, ("secs", "nanos"))
    if seconds is None:
        return None
    dur = seconds[0] + seconds[1] / 1e9
    if len(argv) == 3 and os.path.basename(argv[0]) in ("bash", "sh", "zsh", "fish") and argv[1] in ("-c", "-lc"):
        summary = argv[2]
    else:
        summary = shlex.join(argv)
    failed = item.get("status") == "failed" or bool(item.get("exit_code"))
    return ["L", ended, dur, "Shell command", " ".join(summary.split())[:160], failed]


def parse_codex(path):
    meta = {"cwd": None, "title": None, "humans": 0}
    events, records, legacy = [], {}, []
    recorded_totals, legacy_totals, turns = set(), set(), {}
    commands, user_items = {}, {}
    pending_usage = None
    model, effort, message_count, first_prompt = "", None, 0, ""
    for row in json_lines(path):
        t = ts(row.get("timestamp"))
        payload = row.get("payload")
        if t is None or not isinstance(payload, dict):
            continue
        kind = row.get("type")
        event = payload.get("type")
        # A spawned thread can contain a second session_meta record from its parent.
        if kind == "session_meta" and not meta.get("id"):
            meta["id"] = payload.get("id") or payload.get("session_id")
            meta["cwd"] = payload.get("cwd")
            source = payload.get("source")
            if isinstance(source, dict) and "subagent" in source:
                meta["agent"] = "Subagent: Codex"
        elif kind == "turn_context":
            meta["cwd"] = meta["cwd"] or payload.get("cwd")
            model, effort = payload.get("model") or "", payload.get("effort")
            if payload.get("turn_id"):
                turns[payload["turn_id"]] = (model, effort)
        elif kind == "token_usage_record" and payload.get("response_id"):
            response = payload["response_id"]
            usage = token_tuple(payload.get("usage"), CODEX_TOKEN_FIELDS)
            total = token_tuple(payload.get("thread_token_usage"), CODEX_TOKEN_FIELDS)
            if usage and (usage[0] or usage[1]):
                pending_usage = usage
                turn_model, turn_effort = turns.get(payload.get("turn_id"), (model, effort))
                records[response] = (t, payload.get("model") or turn_model, turn_effort, usage, "cached_input_tokens" in payload["usage"])
                if total is not None:
                    recorded_totals.add(total)
        elif kind == "event_msg" and event == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                usage = token_tuple(info.get("last_token_usage"), CODEX_TOKEN_FIELDS)
                total = token_tuple(info.get("total_token_usage"), CODEX_TOKEN_FIELDS)
                # After compaction the legacy running total can diverge from the thread
                # total. Pair a mirrored notification only with the preceding record.
                if usage and (usage[0] or usage[1]) and total:
                    if usage != pending_usage and total not in legacy_totals:
                        legacy.append((total, t, model, effort, usage, "cached_input_tokens" in info["last_token_usage"]))
                    legacy_totals.add(total)
                    pending_usage = None
        elif kind == "event_msg" and event == "user_message":
            meta["humans"] += 1
            meta["title"] = meta["title"] or prompt_title(payload.get("message"))
            events.append(["P", t])
        elif kind == "event_msg" and event == "item_completed":
            item = payload.get("item") or {}
            if item.get("type") == "UserMessage":
                title = next((part["text"] for part in (item.get("content") or [])
                              if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip()), "")
                user_items[item.get("id") or t] = (t, prompt_title(title))
            elif item.get("type") == "CommandExecution":
                call = codex_command(item, t)
                if call is not None:
                    commands[item.get("id") or t] = call
        elif kind == "response_item" and event == "message" and payload.get("role") == "user":
            for part in payload.get("content") or []:
                if not isinstance(part, dict) or part.get("type") != "input_text":
                    continue
                title = prompt_title(part.get("text"))
                if title and not title.startswith(("<", "# AGENTS.md")):
                    first_prompt = first_prompt or title
                    message_count += 1
                    events.append(["P", t])
                    break
        elif kind == "event_msg" and event in ("error", "turn_aborted"):
            name = "API error" if event == "error" else "Interrupted"
            events.append(["X", t, name, ""])
        elif kind == "compacted":
            # A fork can start with an inherited usage snapshot, without a new response.
            snapshot = payload.get("latest_token_usage_record")
            if isinstance(snapshot, dict):
                pending_usage = token_tuple(snapshot.get("usage"), CODEX_TOKEN_FIELDS)
            events.append(["C", t, None, None])

    recorded_title = next((title for _, title in user_items.values() if title), "") or meta["title"]
    meta["title"] = recorded_title or ("Codex subagent" if meta.get("agent") else first_prompt)
    meta["humans"] = len(user_items) or meta["humans"] or (0 if meta.get("agent") else message_count)
    events.extend(["P", t] for t, _ in user_items.values())
    events.extend(commands.values())
    # Older rollouts only have token_count. In mixed logs a matching cumulative snapshot
    # represents the same work as a structured usage record, including repeated notifications.
    legacy_records = [(f"legacy-{n}", (t, model, effort, usage, has_read))
                      for n, (total, t, model, effort, usage, has_read) in enumerate(legacy) if total not in recorded_totals]
    for key, (t, model, effort, usage, has_read) in list(records.items()) + legacy_records:
        inp, out, read, write, thinking, _ = usage
        if inp < read + write or out < thinking:
            continue
        uncached = inp - read - write
        events.append(["K", t, model, uncached, out, read if has_read else None, write, thinking,
                       list_price(CODEX, model, uncached, out, read, write, thinking), None, key, effort])
    events.sort(key=lambda e: e[1])
    return {"events": events, "meta": meta}


def parse_antigravity(path):
    meta = {"cwd": None, "title": None, "humans": 0}
    events, responses = [], {}
    for row in json_lines(path):
        t = ts(row.get("created_at"))
        if t is None:
            continue
        kind = row.get("type")
        if kind == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
            meta["humans"] += 1
            meta["title"] = meta["title"] or prompt_title(row.get("content"))
            events.append(["P", t])
        if kind == "CHECKPOINT" and row.get("status") == "DONE":
            events.append(["C", t, None, None])
        if kind != "PLANNER_RESPONSE" or row.get("status") != "DONE":
            continue
        # Antigravity reports new input and cache reads as separate counters.
        fields = ("input_tokens", "output_tokens", "cache_read_tokens")
        usage = token_tuple(row, fields)
        if not all(field in row for field in fields) or usage is None:
            continue
        inp, out, read = usage
        model = row.get("model") or ""
        tools = list(dict.fromkeys(call["name"] for call in (row.get("tool_calls") or [])
                                   if isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"]))
        key = row.get("step_index", t)
        responses[key] = ["K", t, model, inp, out, read, 0, None,
                          list_price(ANTIGRAVITY, model, inp, out, read, 0, None), tools, key, None]
    events.extend(responses.values())
    events.sort(key=lambda e: e[1])
    return {"events": events, "meta": meta}


def load(path, parser=parse_file):
    st = os.stat(path)
    cache_key = path if parser is parse_file else f"{parser.__name__}:{path}"
    key = hashlib.sha1(cache_key.encode()).hexdigest()
    cp = os.path.join(CACHE, key + ".json")
    try:
        with open(cp) as fh:
            c = json.load(fh)
        if c["v"] == CACHE_VERSION and c["size"] == st.st_size and c["mtime"] == st.st_mtime:
            return c["data"], True
    except Exception:
        pass
    data = parser(path)
    # A refresh and a terminal summary may parse the same file at the same time.
    fd, tmp = tempfile.mkstemp(prefix="parse-", dir=CACHE)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"v": CACHE_VERSION, "size": st.st_size, "mtime": st.st_mtime, "data": data}, fh)
        os.replace(tmp, cp)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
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
    """Turn an event list into segments [(t0, t1, cat, detail)] that partition the track's time, the list of
    completed tool calls, and per API response {msg_id: [seconds before output started, seconds generating]}."""
    segs, calls, timing = [], [], {}
    pending = {}          # tool_id -> (name, start, summary)
    idle = False          # turn finished, nothing running
    prev = None
    evs = [e for e in events if e[0] in ("A", "U", "C")]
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
                    tm = timing.setdefault(e[2], [0.0, 0.0])
                    if new_msg and dur and gap > dur:
                        segs.append((a, b - dur, "model", "Waiting for the model to start"))
                        segs.append((b - dur, b, cat, dtl))
                        tm[0] += gap - dur
                        tm[1] += dur
                    else:
                        segs.append((a, b, cat, dtl))
                        tm[1] += gap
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
                        calls.append((p[1], t - p[1], p[0], p[2], bool(e[4]), tid in e[5]))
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
    return segs, calls, timing


def project_name(cwd, home=HOME):
    """Short project label for a session's working directory. Sessions started inside a Claude scratchpad
    or a system temp directory are grouped, so throwaway directories do not each become a project."""
    m = re.match(r"(?:/private)?/tmp/claude-\d+/-(?:Users|home)-[^-/]+-([^/]+)/", cwd)
    if m:
        return "scratchpad of " + m.group(1)
    if cwd.startswith(("/private/var/folders/", "/var/folders/", "/tmp/", "/private/tmp/")):
        return "temp directories"
    return cwd.replace(home, "~", 1)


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

def roots():
    """(machine, home, Claude projects, Codex home, Antigravity dir) for this machine and any configured remotes."""
    out = [(MACHINE, HOME, PROJECTS, CODEX_HOME, ANTIGRAVITY_HOME)]
    try:
        with open(REMOTES or os.path.join(CACHE, "remotes.json")) as fh:
            remotes = json.load(fh)
    except FileNotFoundError:
        remotes = []
    for r in remotes:
        out.append((r["machine"], r["home"], *(os.path.expanduser(r.get(k) or os.devnull)
                                                for k in ("claude_projects", "codex_home", "antigravity_dir"))))
    return out


def transcript_paths(projects, codex_home, antigravity_home):
    for path in sorted(glob.glob(os.path.join(projects, "*", "*.jsonl"))):
        yield CLAUDE, path, parse_file
    for folder in ("sessions", "archived_sessions"):
        for path in sorted(glob.glob(os.path.join(codex_home, folder, "**", "rollout-*.jsonl"), recursive=True)):
            yield CODEX, path, parse_codex
    for path in sorted(glob.glob(os.path.join(antigravity_home, "brain", "*", ".system_generated", "logs", "transcript_full.jsonl"))):
        yield ANTIGRAVITY, path, parse_antigravity


def antigravity_projects(antigravity_home):
    # The client records its most recently used conversation per workspace.
    try:
        with open(os.path.join(antigravity_home, "cache", "last_conversations.json")) as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {sid: cwd for cwd, sid in entries.items() if isinstance(sid, str)} if isinstance(entries, dict) else {}


def build(verbose=True):
    os.makedirs(CACHE, exist_ok=True)
    sleeps, sleep_since = sleep_intervals()
    sleep_starts = [s[0] for s in sleeps]
    mains = []
    for machine, home, projects, codex_home, antigravity_home in roots():
        ag_projects = antigravity_projects(antigravity_home)
        mains += [(machine, home, ag_projects, *t) for t in transcript_paths(projects, codex_home, antigravity_home)]
    seen_sessions = set()
    sessions, rows, toolrows, tokrows, slow = [], [], [], [], []
    db = {"segments": [], "responses": [], "response_tools": [], "tool_calls": [], "events": [], "runs": {}}
    parsed = 0
    t_start = time.time()
    for n, (machine, home, ag_projects, client, mp, parser) in enumerate(mains):
        try:
            main, hit = load(mp, parser)
        except FileNotFoundError:
            continue  # A client can archive or remove a transcript during discovery.
        parsed += not hit
        meta = main["meta"]
        if client == CLAUDE:
            sid = os.path.basename(mp)[:-6]
        elif client == CODEX:
            sid = "codex-" + (meta.get("id") or os.path.basename(mp)[:-6])
        else:
            ag_id = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(mp))))
            sid = "antigravity-" + ag_id
        # Ids from other machines get a prefix, so a copied or reused id cannot merge two sessions.
        prefix = "" if machine == MACHINE else machine + ":"
        sid = prefix + sid
        # This Mac's sleep log says nothing about another machine.
        m_sleeps, m_starts = (sleeps, sleep_starts) if machine == MACHINE else ([], [])
        if not main["events"] or sid in seen_sessions:
            continue
        seen_sessions.add(sid)

        subs = []
        if client == CLAUDE:
            for sp in sorted(glob.glob(os.path.join(os.path.dirname(mp), sid[len(prefix):], "**", "*.jsonl"), recursive=True)):
                try:
                    sd, hit = load(sp)
                except FileNotFoundError:
                    continue
                parsed += not hit
                if sd["events"]:
                    try:
                        with open(sp[:-6] + ".meta.json") as fh:
                            sub_meta = json.load(fh)
                    except (OSError, ValueError):
                        sub_meta = {}
                    sd["agent"] = "Subagent: " + (sub_meta.get("agentType") or "unknown")
                    sd["run"] = prefix + os.path.basename(sp)[:-6]
                    db["runs"][sd["run"]] = " ".join(str(sub_meta.get("description") or "").split())[:200]
                    subs.append(sd)
        if verbose and not hit and n % 20 == 0:
            print(f"\r  reading transcripts {n + 1}/{len(mains)}", end="", file=sys.stderr)
        spans = sorted([s["events"][0][1], s["events"][-1][1]] for s in subs)
        merged = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        cwd = meta["cwd"]
        if client == CLAUDE:
            cwd = cwd or os.path.basename(os.path.dirname(mp))
        elif client == ANTIGRAVITY:
            cwd = ag_projects.get(ag_id)
        project = project_name(cwd, home) if cwd else "(unknown project)"
        si = len(sessions)
        acc = defaultdict(float)       # (day, track, cat, detail) -> seconds
        tacc = defaultdict(lambda: [0, 0.0, 0.0, 0])  # (day, track, tool) -> [calls, secs, max, prompted]
        # (day, track, model, agent, activity) -> [responses, in, out, cread, cwrite, thinking, usd, unpriced]
        kacc = defaultdict(lambda: [0.0] * 8)
        for track, data, sp in [(0, main, merged)] + [(1, s, None) for s in subs]:
            if client == CLAUDE:
                segs, calls, timing = classify(data["events"], sp)
            else:
                segs, timing = [], {}
                calls = [(e[1] - e[2], e[2], e[3], e[4], None, e[5]) for e in data["events"] if e[0] == "L"]
            agent = data.get("agent") or data["meta"].get("agent") or "Main session"
            run = data.get("run", sid)
            for a, b, cat, dtl in segs:
                if track == 1 and cat == "user" and dtl.startswith("Idle"):
                    cat, dtl = "agents", "Idle until the lead's next message"
                free, cov = subtract(a, b, m_sleeps, m_starts)
                for pieces, c2, d2 in ((free, cat, dtl), (cov, "off", "Mac asleep")):
                    for x, y in pieces:
                        for p, q in hour_split(x, y):
                            db["segments"].append((p, q, q - p, sid, project, agent, CAT_LABEL[c2], d2, run))
                        for day, p, q in day_split(x, y):
                            acc[(day, track, c2, d2)] += q - p
            for e in data["events"]:
                if e[0] == "X":
                    db["events"].append((e[1], sid, project, agent, run, e[2], e[3], None, None))
                elif e[0] == "C":
                    secs = (e[2] or 0) / 1000.0 if client == CLAUDE else None
                    db["events"].append((e[1], sid, project, agent, run, "Compaction", "", secs, e[3]))
            for st, dur, name, summ, prompted, failed in calls:
                db["tool_calls"].append((st, sid, project, agent, name, dur, summ, None if prompted is None else int(prompted), run, int(failed)))
                day = dt.datetime.fromtimestamp(st).strftime("%Y-%m-%d")
                r = tacc[(day, track, name)]
                r[0] += 1; r[1] += dur; r[2] = max(r[2], dur); r[3] += bool(prompted)
                if dur >= 20:
                    slow.append([round(dur, 1), int(st), si, track, name, summ, int(bool(prompted))])
            for e in data["events"]:
                if e[0] != "K":
                    continue
                c = e[8] or [None] * 7
                usd = sum(v for v in c if v is not None) if e[8] is not None else None
                output_unsplit = c[7] if len(c) > 7 else None
                tools = ", ".join(e[9]) if e[9] is not None else None
                db["responses"].append((e[1], sid, project, agent, e[2], tools, e[3], e[4], e[5], e[6], e[7],
                                        usd, *c[:7], run, e[11], *timing.get(e[10], (None, None)), output_unsplit))
                day = dt.datetime.fromtimestamp(e[1]).strftime("%Y-%m-%d")
                # a response that called several tools is shared equally between them
                names = e[9] or ["Tool attribution unavailable" if e[9] is None else "Reply with no tool call"]
                w = 1.0 / len(names)
                for name in names:
                    db["response_tools"].append((e[1], sid, project, agent, e[2], name, w, usd * w if usd is not None else None))
                    r = kacc[(day, track, e[2], agent, name)]
                    r[0] += w
                    for i in range(5):
                        r[1 + i] += (e[3 + i] or 0) * w
                    if usd is None:
                        r[7] += w
                    else:
                        r[6] += usd * w
        ev = main["events"]
        started, ended = ev[0][1], ev[-1][1]
        if client == CLAUDE:
            started, ended = int(started), int(ended)
        sessions.append({"id": sid, "client": client, "machine": machine, "project": project, "title": meta["title"] or "(no prompt text)",
                         "start": started, "end": ended, "humans": meta["humans"],
                         "subagents": len(subs) if client == CLAUDE else None})
        for (day, track, cat, dtl), s in acc.items():
            if s >= 0.05:
                rows.append([day, si, track, CATS.index(cat), dtl, round(s, 1)])
        for (day, track, name), r in tacc.items():
            toolrows.append([day, si, track, name, r[0], round(r[1], 1), round(r[2], 1), r[3]])
        for (day, track, model, agent, act), r in kacc.items():
            tokrows.append([day, si, track, model, agent, act] + [round(v, 2) for v in r[:6]] + [round(v, 5) for v in r[6:]])
    if verbose:
        print(f"\r  {len(mains)} sessions, {parsed} transcript files re-read, {time.time() - t_start:.1f}s" + " " * 20, file=sys.stderr)
    slow.sort(reverse=True)
    data = {"generated": int(time.time()), "cats": CATS, "catLabels": CAT_LABEL, "sessions": sessions,
            "rows": rows, "tools": toolrows, "tokens": tokrows, "slow": slow[:3000],
            "sleepSince": int(sleep_since) if sleep_since else None}
    write_db(db, sessions)
    return data


def hour_split(a, b):
    """Yield pieces of [a, b) cut at hour boundaries, so any time bucket of an hour or more sums exactly."""
    while a < b:
        e = min(b, (int(a) // 3600 + 1) * 3600)
        yield a, e
        a = e


SCHEMA = """
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, project TEXT, title TEXT, started REAL, ended REAL,
    your_messages INTEGER, subagents INTEGER, client TEXT NOT NULL, machine TEXT NOT NULL);
-- Every second of every session, as classified intervals cut at hour boundaries.
-- run_id is the session id for the main session and the subagent's own id for a subagent.
CREATE TABLE segments (ts REAL, ts_end REAL, secs REAL, session_id TEXT, project TEXT, agent TEXT, category TEXT, detail TEXT, run_id TEXT);
-- One row per API response. usd is the estimated cost at standard API list prices.
-- Separate output costs are null when the transcript reports only total output tokens.
-- effort is the effort level the response ran at. start_wait_secs is the time from sending the request to the
-- first output, where the transcript lets it be measured, and generating_secs is the time producing output.
-- gap_secs is time since the previous response in this run. cache_event distinguishes start, compaction,
-- model_change, miss and hit. NULL means insufficient evidence. rewritten_tokens estimates lost reuse.
-- usd_cache_miss is the estimated premium already included in usd, NULL for an unpriced miss.
CREATE TABLE responses (ts REAL, session_id TEXT, project TEXT, agent TEXT, model TEXT, tools TEXT,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, thinking_tokens INTEGER,
    usd REAL, usd_input REAL, usd_cache_write_5m REAL, usd_cache_write_1h REAL, usd_cache_read REAL,
    usd_output_visible REAL, usd_output_thinking REAL, usd_web_search REAL, run_id TEXT,
    effort TEXT, start_wait_secs REAL, generating_secs REAL,
    usd_output_unsplit REAL, gap_secs REAL, cache_event TEXT, rewritten_tokens INTEGER, usd_cache_miss REAL);
-- One row per (response, tool it called). A response that called several tools is shared equally between them.
CREATE TABLE response_tools (ts REAL, session_id TEXT, project TEXT, agent TEXT, model TEXT, tool TEXT, responses REAL, usd REAL);
-- One row per completed tool call. error is 1 when the call returned an error.
-- program is the command a Bash call ran, such as "git commit" or "pytest".
CREATE TABLE tool_calls (ts REAL, session_id TEXT, project TEXT, agent TEXT, tool TEXT, secs REAL, input TEXT, asked_user INTEGER,
    run_id TEXT, error INTEGER, program TEXT);
-- Things that interrupt the work: kind is 'API error', 'Permission denied', 'Interrupted by you' or 'Compaction'.
-- For a compaction, secs is how long it took and tokens is the context size before it.
CREATE TABLE events (ts REAL, session_id TEXT, project TEXT, agent TEXT, run_id TEXT, kind TEXT, detail TEXT, secs REAL, tokens INTEGER);
-- One row per subagent run.
CREATE TABLE subagent_runs (run_id TEXT PRIMARY KEY, session_id TEXT, project TEXT, agent TEXT, description TEXT, ts REAL, ts_end REAL,
    working_secs REAL, responses INTEGER, tool_calls INTEGER, output_tokens INTEGER, usd REAL);
-- One row per turn of a main session: the stretch it ran on its own after one of your messages (secs, not counting
-- time the Mac was asleep), the working time inside it, and how long it then waited for your next message (response_secs, NULL if you never replied).
CREATE TABLE turns (ts REAL, session_id TEXT, project TEXT, secs REAL, working_secs REAL, response_secs REAL);
CREATE INDEX segments_ts ON segments (ts);
CREATE INDEX sessions_client ON sessions (client);
CREATE INDEX segments_session ON segments (session_id, ts);
CREATE INDEX responses_ts ON responses (ts);
CREATE INDEX responses_session ON responses (session_id, ts);
CREATE INDEX response_tools_ts ON response_tools (ts);
CREATE INDEX tool_calls_ts ON tool_calls (ts);
CREATE INDEX subagent_runs_ts ON subagent_runs (ts);
CREATE INDEX turns_ts ON turns (ts);
CREATE INDEX events_ts ON events (ts);
"""
WORK_LABELS = {CAT_LABEL[c] for c in ("model", "code", "cmd", "tools")}
WRAPPERS = {"sudo", "time", "nohup", "env", "exec", "command", "timeout", "caffeinate", "xargs"}
SUBCOMMANDS = {"git", "npm", "pnpm", "yarn", "npx", "uv", "pip", "pip3", "cargo", "docker", "kubectl", "gh", "brew", "go", "make",
               "conda", "poetry", "tailscale", "launchctl", "systemctl", "modal", "aws", "gcloud", "bun", "deno"}


def bash_program(cmd):
    """Short name for what a shell command runs: "pytest", "git commit", "python train.py", "python -m pytest".
    Looks at the first real command, skipping `cd dir`, variable assignments, `set`, `source` and wrappers such as sudo."""
    for part in re.split(r"\s*(?:&&|\|\||;|\n)\s*", cmd):
        words = part.split()
        while words and (words[0] in WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
            if "$(" in words[0] and ")" not in words[0]:     # VAR=$(cmd with spaces): the assignment is the whole part
                words = []
                break
            words = words[1:]
        if not words or words[0] in ("cd", "set", "source", ".", "export", "true", "do", "done", "then", "fi", "(", "{"):
            continue
        prog = os.path.basename(words[0].strip("(){}'\"")) or "(other)"
        rest = words[1:4]
        if prog in ("for", "while", "until", "if"):
            return "(shell loop)" if prog != "if" else "(shell if)"
        if re.fullmatch(r"python[0-9.]*", prog):
            if rest[:1] == ["-m"] and len(rest) > 1:
                return "python -m " + rest[1].split(".")[0]
            if rest[:1] in (["-c"], ["-"]):
                return "python (inline)"
            script = next((w for w in rest if not w.startswith("-")), None)
            return "python " + os.path.basename(script.strip("'\"")) if script else "python"
        if prog in SUBCOMMANDS:
            if rest[:1] in (["-C"], ["-c"], ["--context"], ["-n"]):     # an option that takes a value, before the subcommand
                rest = words[3:6]
            sub = next((w for w in rest if re.fullmatch(r"[a-z][a-z0-9:_-]*", w)), None)
            return f"{prog} {sub}" if sub else prog
        return prog[:40]
    return "(other)"


def cache_event(client, prev, row, compacted):
    """Return event, estimated repeated tokens and their premium over cached reads."""
    if prev is None:
        return "start", 0, 0.0
    if compacted:
        return "compaction", 0, 0.0
    model, inp, read, write = row[4], row[6], row[8], row[9]
    if not model or not prev[4] or read is None or prev[8] is None:
        return None, None, None
    if model != prev[4]:
        return "model_change", 0, 0.0

    previous = prev[6] + prev[8] + prev[9]
    current = inp + read + write
    # A short prompt or a large context reset is not evidence of a failed lookup.
    minimum = {CODEX: 1024, ANTIGRAVITY: 4096}.get(client, 1)
    if min(previous, current) < minimum or current * 2 < previous:
        return None, None, None

    # Count only the part of the old prompt that was not read. New input beyond
    # the old prompt never contributes to the estimate, even on a complete miss.
    fresh = write if client == CLAUDE else inp + write
    lost = min(fresh, previous - read)
    if read * 2 >= previous or lost * 2 < previous:
        return "hit", 0, 0.0
    premium = None
    if row[11] is not None:
        if client == CLAUDE:
            cached = price(model, {"cache_read_input_tokens": previous})
            if cached:
                premium = lost * ((row[13] + row[14]) / write - cached[3] / previous)
        else:
            # Reprice the same prompt length so long-context rates stay fixed.
            cached = list_price(client, model, inp - lost, 0, read + lost, write, 0)
            if cached:
                premium = row[12] + row[15] - cached[0] - cached[3]
    return "miss", lost, max(0.0, premium) if premium is not None else None


def derive(db, clients):
    """Fill in the columns and tables that are computed from the raw rows: cache events on responses,
    the program of each Bash call, one row per subagent run, and one row per turn of a main session."""
    by_run, compactions = defaultdict(list), defaultdict(list)
    for r in db["responses"]:
        by_run[r[1], r[19]].append(r)
    for t, sid, _, _, run, kind, *_ in db["events"]:
        if kind == "Compaction":
            compactions[sid, run].append(t)
    responses = []
    for key, rows in by_run.items():
        boundaries = iter(sorted(compactions.get(key, ())))
        boundary = next(boundaries, None)
        prev = None
        for r in sorted(rows, key=lambda r: r[0]):
            compacted = False
            while boundary is not None and boundary <= r[0]:
                compacted = True
                boundary = next(boundaries, None)
            gap = r[0] - prev[0] if prev is not None else None
            responses.append(r + (gap,) + cache_event(clients[r[1]], prev, r, compacted))
            prev = r
    tool_calls = [t + (bash_program(t[6]) if t[4] in ("Bash", "Shell command") else None,) for t in db["tool_calls"]]

    # subagent runs
    runs = {}
    for g in db["segments"]:
        if g[5] == "Main session":
            continue
        x = runs.setdefault(g[8], {"sid": g[3], "project": g[4], "agent": g[5], "ts": g[0], "end": g[1], "work": 0.0, "n": 0, "calls": 0, "out": 0, "usd": 0.0})
        x["ts"], x["end"] = min(x["ts"], g[0]), max(x["end"], g[1])
        if g[6] in WORK_LABELS:
            x["work"] += g[2]
    for r in responses:
        if r[19] in runs:
            x = runs[r[19]]
            x["n"] += 1; x["out"] += r[7]; x["usd"] += r[11] or 0.0
    for t in tool_calls:
        if t[8] in runs:
            runs[t[8]]["calls"] += 1
    subagent_runs = [(k, x["sid"], x["project"], x["agent"], db["runs"].get(k, ""), x["ts"], x["end"], x["work"], x["n"], x["calls"], x["out"], x["usd"])
                     for k, x in runs.items()]

    # turns of each main session
    idle = (CAT_LABEL["user"], "Idle until your next message")
    asleep = (CAT_LABEL["off"], "Mac asleep")
    by_sess = defaultdict(list)
    for g in db["segments"]:
        if g[5] == "Main session":
            by_sess[g[3]].append(g)
    turns = []
    for sid, segs in by_sess.items():
        segs.sort(key=lambda g: g[0])
        start = wait_at = None
        work = wait = span = 0.0
        for g in segs:
            key = (g[6], g[7])
            if key == idle:
                if start is not None and wait_at is None:
                    wait_at = g[0]
                wait += g[2] if start is not None else 0.0
            elif key == asleep:
                continue
            else:
                if wait_at is not None:           # your message arrived: close the turn that was waiting
                    turns.append((start, sid, g[4], span, work, wait))
                    start = wait_at = None
                    work = wait = span = 0.0
                if start is None:
                    start = g[0]
                span += g[2]
                if g[6] in WORK_LABELS:
                    work += g[2]
        if start is not None:
            turns.append((start, sid, segs[-1][4], span, work, wait if wait_at is not None and wait > 0 else None))
    return {"segments": db["segments"], "responses": responses, "response_tools": db["response_tools"], "tool_calls": tool_calls,
            "subagent_runs": subagent_runs, "turns": turns, "events": db["events"]}


def write_db(db, sessions):
    """Write everything to a fresh SQLite file and swap it in, so readers never see a half-written database."""
    fd, tmp = tempfile.mkstemp(prefix="llm-monitoring-", suffix=".db", dir=os.path.dirname(os.path.abspath(DB)))
    os.close(fd)
    try:
        con = sqlite3.connect(tmp)
        try:
            con.executescript(SCHEMA)
            con.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                            [(s["id"], s["project"], s["title"], s["start"], s["end"], s["humans"], s["subagents"], s["client"],
                              s.get("machine", MACHINE))
                             for s in sessions])
            for table, rows in derive(db, {s["id"]: s["client"] for s in sessions}).items():
                if rows:
                    con.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
            con.commit()
        finally:
            con.close()
        os.replace(tmp, DB)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def watch(interval=600):
    """Rebuild the database on a timer, with no web server. Grafana reads the database directly and cannot
    ask for a rebuild, so this keeps it at most 10 minutes old. A rebuild is about 10 s of CPU, which is
    under 2% of one core. Each rebuild also saves the Mac's sleep log, which macOS keeps for about a week."""
    print(f"llm-monitoring rebuilding every {interval} s", file=sys.stderr, flush=True)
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
    print(f"Recorded working time, {scope}" + (f", projects matching '{project}'" if project else ""))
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
                tok[(data["sessions"][si]["client"], model)][i] += v
    print("\nTokens by client and model (API responses, uncached input, cache writes, cache reads, output, recorded thinking, "
          "cost at API list prices)")
    for (client, model), r in sorted(tok.items(), key=lambda kv: -kv[1][6]):
        cost = f"${r[6]:>10,.2f}" if r[0] > r[7] else f"{'unavailable':>11}"
        cost += f" ({r[7]:.0f} responses unpriced)" if r[7] else ""
        name = f"{client} / {model or '(unknown)'}"
        thinking = f"{r[5]:,.0f}" if client != ANTIGRAVITY else "—"
        print(f"  {name:<45}{r[0]:>7.0f} {r[1]:>12,.0f} {r[4]:>13,.0f} {r[3]:>15,.0f} {r[2]:>12,.0f} {thinking:>12} {cost}")
    if any(r[0] > r[7] for r in tok.values()):
        print(f"  {'Total estimated':<45}{'':>7} {'':>12} {'':>13} {'':>15} {'':>12} {'':>12} ${sum(r[6] for r in tok.values()):>10,.2f}")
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
    ap.add_argument("--days", type=int, default=7, help="window for the summary (0 = all time, default 7)")
    ap.add_argument("--project", default="", help="only projects whose path contains this text")
    ap.add_argument("--watch", action="store_true", help="rebuild the database every 10 minutes and print nothing (for Grafana)")
    a = ap.parse_args()
    if a.watch:
        watch()
        return
    text_report(build(), a.days, a.project)


if __name__ == "__main__":
    main()
