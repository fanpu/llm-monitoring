#!/usr/bin/env python3
"""Generate the Grafana dashboards for llm-monitoring as JSON files in grafana/dashboards.

Edit this file and re-run it to change the dashboards. Grafana reloads the JSON within 30 seconds.
All panels query the SQLite database that llm_monitoring.py writes (see SCHEMA there).
"""
import json, os

HERE = os.path.dirname(os.path.realpath(__file__))
DS = {"type": "frser-sqlite-datasource", "uid": "llm-monitoring"}
# Fixed colours for the time categories, chosen for Grafana's dark theme.
CATS = [("Model generating", "#338ced"), ("Writing code", "#e76624"), ("Running commands", "#00a888"),
        ("Reading and other tools", "#d28e05"), ("Waiting on subagents and background work", "#e24d8b"),
        ("Waiting for you", "#0aac23"), ("Mac asleep or unattributed", "#6b7078")]
WORK = "('Model generating','Writing code','Running commands','Reading and other tools')"

# Filters shared by every query. $__from and $__to are the dashboard time range in milliseconds.
T = "ts >= $__from / 1000 AND ts < $__to / 1000"
F = T + " AND project IN (${project:sqlstring}) AND agent LIKE '${agents}'"
DAY = "CAST(strftime('%s', date(ts, 'unixepoch', 'localtime'), 'utc') AS INTEGER)"   # local midnight, epoch seconds

_id = [0]


def q(sql, series=False):
    sql = " ".join(sql.split())
    return {"datasource": DS, "refId": "A", "queryText": sql, "rawQueryText": sql,
            "queryType": "time series" if series else "table", "timeColumns": ["time", "started", "ended"]}


def panel(kind, title, sql, x, y, w, h, series=False, unit=None, desc=None, **options):
    _id[0] += 1
    p = {"id": _id[0], "type": kind, "title": title, "datasource": DS, "targets": [q(sql, series)],
         "gridPos": {"x": x, "y": y, "w": w, "h": h},
         "fieldConfig": {"defaults": {"custom": {}}, "overrides": []}, "options": options}
    if unit:
        p["fieldConfig"]["defaults"]["unit"] = unit
    if desc:
        p["description"] = desc
    return p


def stat(title, sql, x, y, unit=None, w=4, decimals=None, desc=None):
    # six stats are laid out three to a row (two rows), so their titles fit on a narrow or vertical screen
    if w == 4:
        x, y, w = (x // 4 % 3) * 8, y + (x // 4 // 3) * 3, 8
    if unit == "hours":
        sql, unit, decimals = sql.replace("SELECT sum(secs)", "SELECT sum(secs) / 3600.0", 1), "suffix: h", 1
    p = panel("stat", title, sql, x, y, w, 3, unit=unit, desc=desc, colorMode="none", graphMode="none",
              reduceOptions={"calcs": ["lastNotNull"], "fields": "", "values": False}, textMode="value")
    if decimals is not None:
        p["fieldConfig"]["defaults"]["decimals"] = decimals
    return p


def bars(title, sql, x, y, w=24, h=9, unit=None, colors=None, desc=None):
    """Stacked daily bars. The query returns (time, <label>, <value>) rows; one series per label."""
    p = panel("timeseries", title, sql, x, y, w, h, series=True, unit=unit, desc=desc,
              legend={"displayMode": "list", "placement": "bottom", "calcs": ["sum"]},
              tooltip={"mode": "multi", "sort": "desc"})
    p["fieldConfig"]["defaults"]["custom"] = {"drawStyle": "bars", "fillOpacity": 90, "lineWidth": 0, "barWidthFactor": 0.7,
                                              "stacking": {"mode": "normal", "group": "A"}, "showPoints": "never"}
    p["fieldConfig"]["defaults"]["min"] = 0
    # the SQLite plugin names a series "<value column> <label>"; show the label alone
    p["fieldConfig"]["defaults"]["displayName"] = "${__field.labels.k}"
    p["interval"] = "1d"
    for name, hexcolor in (colors or []):
        p["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": name},
                                              "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": hexcolor}}]})
    return p


def ranked(title, sql, x, y, w=12, h=9, unit=None, desc=None):
    """Horizontal ranked bars from a (k, v) query."""
    p = panel("barchart", title, sql, x, y, w, h, unit=unit, desc=desc, orientation="horizontal", xField="k", showValue="always",
              barWidth=0.72, groupWidth=0.9, legend={"showLegend": False}, tooltip={"mode": "single"}, xTickLabelMaxLength=34)
    p["fieldConfig"]["defaults"].update({"color": {"mode": "fixed", "fixedColor": "#338ced"}, "min": 0})
    p["fieldConfig"]["defaults"]["custom"] = {"fillOpacity": 90, "lineWidth": 0, "axisGridShow": False}
    p["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": "v"}, "properties": [{"id": "displayName", "value": title.split(" by ")[0]}]})
    return p


def pretty(col):
    return col if col in TECH else col.replace("_", " ").capitalize()


TECH = ("session_id", "from_ms", "to_ms")     # kept for links, hidden from view


def columns(sql):
    """Column names of a query, found by running it against the local database with the variables filled in."""
    import sqlite3
    for k, v in {"$__from": "0", "$__to": "0", "${project:sqlstring}": "''", "${agents}": "%", "${category:sqlstring}": "''", "${session}": ""}.items():
        sql = sql.replace(k, v)
    con = sqlite3.connect(os.path.expanduser("~/.cache/llm-monitoring/llm_monitoring.db"))
    return [d[0] for d in con.execute(f"SELECT * FROM ({sql}) LIMIT 0").description]


def table(title, sql, x, y, w=24, h=10, units=None, links=None, desc=None, widths=None):
    p = panel("table", title, sql, x, y, w, h, desc=desc, cellHeight="sm", footer={"show": False})
    cols = columns(sql)
    p["transformations"] = [{"id": "organize", "options": {"renameByName": {c: pretty(c) for c in cols}}}]
    ov = p["fieldConfig"]["overrides"]
    def prop(col, pid, value):
        ov.append({"matcher": {"id": "byName", "options": pretty(col)}, "properties": [{"id": pid, "value": value}]})
    for col, unit in (units or {}).items():
        if unit == "hours":
            prop(col, "unit", "suffix: h"); prop(col, "decimals", 1)
        else:
            prop(col, "unit", unit)
    for col, width in (widths or {}).items():
        prop(col, "custom.width", width)
    for col, (ltitle, url) in (links or {}).items():
        prop(col, "links", [{"title": ltitle, "url": url}])
    for col in cols:
        if col in TECH:
            prop(col, "custom.hideFrom.viz", True)
    return p


def hide(p, *cols):
    return p


def variables(category=False, session=False):
    v = [{"name": "project", "label": "Project", "type": "query", "datasource": DS, "multi": True, "includeAll": True,
          "query": "SELECT DISTINCT project FROM sessions ORDER BY 1", "refresh": 2, "current": {"text": "All", "value": "$__all"}},
         {"name": "agents", "label": "Agents", "type": "custom",
          "query": "All agents : %, Main sessions : Main session, Subagents : Subagent%",
          "current": {"text": "All agents", "value": "%"},
          "options": [{"text": "All agents", "value": "%", "selected": True}, {"text": "Main sessions", "value": "Main session"},
                      {"text": "Subagents", "value": "Subagent%"}]}]
    if category:
        names = [c for c, _ in CATS]
        on = names[:5]   # "Waiting for you" and "Mac asleep or unattributed" start switched off
        v.append({"name": "category", "label": "Count time in", "type": "custom", "multi": True, "includeAll": False,
                  "query": ", ".join(names), "current": {"text": on, "value": on},
                  "options": [{"text": n, "value": n, "selected": n in on} for n in names]})
    if session:
        v.append({"name": "session", "label": "Session", "type": "query", "datasource": DS, "refresh": 2,
                  "query": "SELECT substr(title, 1, 70) || '  (' || strftime('%m-%d %H:%M', started, 'unixepoch', 'localtime') || ')' AS __text, "
                           "session_id AS __value FROM sessions ORDER BY started DESC"})
    return v


NAV = {"type": "dashboards", "title": "llm-monitoring", "tags": ["llm-monitoring"], "asDropdown": False, "includeVars": True, "keepTime": True}


def dashboard(uid, title, panels, **var_flags):
    d = {"uid": uid, "title": title, "tags": ["llm-monitoring"], "timezone": "browser", "schemaVersion": 39, "editable": True,
         "time": {"from": "now-7d", "to": "now"}, "refresh": "5m", "links": [NAV],
         "templating": {"list": variables(**var_flags)}, "panels": panels}
    os.makedirs(os.path.join(HERE, "dashboards"), exist_ok=True)
    with open(os.path.join(HERE, "dashboards", uid + ".json"), "w") as fh:
        json.dump(d, fh, indent=1)


SPEND_DESC = ("Estimate: each API response's recorded token counts multiplied by Anthropic API list prices. "
              "On a subscription plan this is not what you were charged.")
SESSION_LINK = ("Open session", "/d/lm-session/session?var-session=${__data.fields.session_id}"
                                "&from=${__data.fields.from_ms}&to=${__data.fields.to_ms}")
SESSIONS_SQL = f"""
  WITH r AS (SELECT session_id, sum(usd) AS usd, sum(output_tokens) AS out, count(*) AS n FROM responses WHERE {F} GROUP BY 1),
       w AS (SELECT session_id, sum(secs) AS secs FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1)
  SELECT s.started, s.title AS session, s.project, r.usd AS spend, coalesce(w.secs, 0) / 3600.0 AS working_time, r.out AS output_tokens,
         r.n AS responses, s.subagents, s.session_id,
         CAST(s.started * 1000 AS INTEGER) AS from_ms, CAST(s.ended * 1000 + 60000 AS INTEGER) AS to_ms
  FROM r JOIN sessions s USING (session_id) LEFT JOIN w USING (session_id) ORDER BY r.usd DESC LIMIT %d"""


def sessions_table(title, y, limit, h=10):
    return hide(table(title, SESSIONS_SQL % limit, 0, y, h=h, units={"spend": "currencyUSD", "working_time": "hours", "output_tokens": "short"},
                      links={"session": SESSION_LINK}, widths={"started": 150, "project": 190, "spend": 80, "working_time": 110, "output_tokens": 110,
                                                               "responses": 90, "subagents": 90}),
                "session_id", "from_ms", "to_ms")


# ------------------------------------------------------------------ Overview
dashboard("lm-overview", "Overview", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {F}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Working time", f"SELECT sum(secs) FROM segments WHERE {F} AND category IN {WORK}", 4, 0, "hours",
         desc="Time the model was generating or a tool was running. Excludes waiting and sleep."),
    stat("Sessions", f"SELECT count(DISTINCT session_id) FROM responses WHERE {F}", 8, 0),
    stat("Output tokens", f"SELECT sum(output_tokens) FROM responses WHERE {F}", 12, 0, "short"),
    stat("Spend per session", f"SELECT sum(usd) / count(DISTINCT session_id) FROM responses WHERE {F}", 16, 0, "currencyUSD"),
    stat("Input read from cache", f"SELECT sum(cache_read_tokens) * 1.0 / sum(input_tokens + cache_read_tokens + cache_write_tokens) FROM responses WHERE {F}",
         20, 0, "percentunit", decimals=0),
    bars("Spend by day", f"SELECT {DAY} AS time, model AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 4, 12, unit="currencyUSD", desc=SPEND_DESC),
    bars("Working time by day", f"SELECT {DAY} AS time, category AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1, 2 ORDER BY 1",
         12, 4, 12, unit="suffix: h", colors=CATS),
    ranked("Spend by project", f"SELECT project AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 0, 13, 12, unit="currencyUSD"),
    ranked("Spend by agent", f"SELECT agent AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 12, 13, 12, unit="currencyUSD"),
    sessions_table("Most expensive sessions", 22, 15),
])

# ------------------------------------------------------------------ Spend
TYPES = [("Cache reads", "usd_cache_read"), ("Cache writes, 5 min", "usd_cache_write_5m"), ("Cache writes, 1 hour", "usd_cache_write_1h"),
         ("Output, visible", "usd_output_visible"), ("Output, thinking", "usd_output_thinking"), ("Uncached input", "usd_input"),
         ("Web searches", "usd_web_search")]
type_day = " UNION ALL ".join(f"SELECT {DAY} AS time, '{n}' AS k, sum({c}) AS v FROM responses WHERE {F} GROUP BY 1" for n, c in TYPES)
type_tot = " UNION ALL ".join(f"SELECT '{n}' AS k, sum({c}) AS v FROM responses WHERE {F}" for n, c in TYPES)
dashboard("lm-spend", "Spend", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {F}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Per API response", f"SELECT sum(usd) / count(*) FROM responses WHERE {F}", 4, 0, "currencyUSD", decimals=3),
    stat("API responses", f"SELECT count(*) FROM responses WHERE {F}", 8, 0, "short"),
    stat("Prompt cache share of spend", f"SELECT sum(usd_cache_read + usd_cache_write_5m + usd_cache_write_1h) / sum(usd) FROM responses WHERE {F}", 12, 0, "percentunit", decimals=0),
    stat("Output share of spend", f"SELECT sum(usd_output_visible + usd_output_thinking) / sum(usd) FROM responses WHERE {F}", 16, 0, "percentunit", decimals=0),
    stat("Prompt size per response", f"SELECT sum(input_tokens + cache_read_tokens + cache_write_tokens) * 1.0 / count(*) FROM responses WHERE {F}", 20, 0, "short",
         desc="Average input tokens per API response, cached or not. Larger prompts cost more on every turn."),
    bars("Spend by day, by model", f"SELECT {DAY} AS time, model AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 4, 12, unit="currencyUSD"),
    bars("Spend by day, by token type", f"SELECT time, k, v FROM ({type_day}) WHERE v > 0 ORDER BY 1", 12, 4, 12, unit="currencyUSD"),
    bars("Spend by day, by agent", f"SELECT {DAY} AS time, agent AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 13, 12, unit="currencyUSD"),
    bars("Spend by day, by project", f"SELECT {DAY} AS time, project AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 12, 13, 12, unit="currencyUSD"),
    ranked("Spend by token type", f"SELECT k, v FROM ({type_tot}) WHERE v > 0 ORDER BY 2 DESC", 0, 22, 8, unit="currencyUSD"),
    ranked("Spend by model", f"SELECT model AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC", 8, 22, 8, unit="currencyUSD"),
    ranked("Spend by activity", f"SELECT tool AS k, sum(usd) AS v FROM response_tools WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 16, 22, 8, unit="currencyUSD",
           desc="Spend of the API responses that called each tool. A response that called several tools is shared equally between them. "
                "Most of a response's cost is re-reading the conversation so far."),
    table("By model", f"""SELECT model, count(*) AS responses, sum(input_tokens + cache_read_tokens + cache_write_tokens) * 1.0 / count(*) AS prompt_per_response,
            sum(input_tokens) AS uncached_input, sum(cache_write_tokens) AS cache_writes, sum(cache_read_tokens) AS cache_reads,
            sum(output_tokens) AS output, sum(thinking_tokens) AS thinking, sum(usd) AS spend, sum(usd) / count(*) AS spend_per_response
            FROM responses WHERE {F} GROUP BY 1 ORDER BY spend DESC""", 0, 31, h=7,
          units={"responses": "short", "prompt_per_response": "short", "uncached_input": "short", "cache_writes": "short", "cache_reads": "short",
                 "output": "short", "thinking": "short", "spend": "currencyUSD", "spend_per_response": "currencyUSD"}),
])

# ------------------------------------------------------------------ Time
FC = F + " AND category IN (${category:sqlstring})"
dashboard("lm-time", "Time", [
    stat("Counted time", f"SELECT sum(secs) FROM segments WHERE {FC}", 0, 0, "hours", desc="Time in the categories selected above."),
    stat("Working time", f"SELECT sum(secs) FROM segments WHERE {F} AND category IN {WORK}", 4, 0, "hours"),
    stat("Model generating", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Model generating'", 8, 0, "hours"),
    stat("Running commands", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Running commands'", 12, 0, "hours"),
    stat("Waiting for you", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Waiting for you'", 16, 0, "hours"),
    stat("Spend per working hour", f"SELECT (SELECT sum(usd) FROM responses WHERE {F}) / (SELECT sum(secs) / 3600.0 FROM segments WHERE {F} AND category IN {WORK})",
         20, 0, "currencyUSD"),
    bars("Time by day", f"SELECT {DAY} AS time, category AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {FC} GROUP BY 1, 2 ORDER BY 1", 0, 4, unit="suffix: h", colors=CATS),
    table("Where the time went", f"""SELECT category, detail, sum(secs) / 3600.0 AS duration, sum(secs) / (SELECT sum(secs) FROM segments WHERE {FC}) AS share
            FROM segments WHERE {FC} GROUP BY 1, 2 ORDER BY 3 DESC""", 0, 13, 24, 12, units={"duration": "hours", "share": "percentunit"}),
    hide(table("Slowest tool calls", f"""SELECT t.ts AS time, t.secs AS duration, t.tool, t.input, t.project, t.agent,
            CASE t.asked_user WHEN 1 THEN 'yes' ELSE '' END AS asked_you, t.session_id,
            CAST(s.started * 1000 AS INTEGER) AS from_ms, CAST(s.ended * 1000 + 60000 AS INTEGER) AS to_ms
            FROM tool_calls t JOIN sessions s USING (session_id) WHERE {F.replace('ts >=', 't.ts >=').replace('ts <', 't.ts <').replace('project IN', 't.project IN')}
            ORDER BY t.secs DESC LIMIT 50""", 0, 25, 24, 12, units={"duration": "s"}, links={"tool": SESSION_LINK},
               widths={"time": 150, "duration": 100, "tool": 130, "asked_you": 90},
               desc="A call's duration includes any time it waited for your approval."), "session_id", "from_ms", "to_ms"),
], category=True)

# ------------------------------------------------------------------ Tools
dashboard("lm-tools", "Tools", [
    stat("Tool calls", f"SELECT count(*) FROM tool_calls WHERE {F}", 0, 0, "short", w=6),
    stat("Time in tool calls", f"SELECT sum(secs) FROM tool_calls WHERE {F}", 6, 0, "hours", w=6),
    stat("Spend on tool-calling responses", f"SELECT sum(usd) FROM response_tools WHERE {F} AND tool != 'Reply with no tool call'", 12, 0, "currencyUSD", w=6),
    stat("Spend on replies with no tool call", f"SELECT sum(usd) FROM response_tools WHERE {F} AND tool = 'Reply with no tool call'", 18, 0, "currencyUSD", w=6),
    table("Tools", f"""
        WITH c AS (SELECT tool, count(*) AS calls, sum(secs) AS secs, max(secs) AS longest FROM tool_calls WHERE {F} GROUP BY 1),
             r AS (SELECT tool, sum(usd) AS usd, sum(responses) AS responses FROM response_tools WHERE {F} GROUP BY 1)
        SELECT r.tool, coalesce(c.calls, 0) AS calls, coalesce(c.secs, 0) / 3600.0 AS time_running, c.secs / c.calls AS mean, c.longest,
               r.usd AS spend_of_responses_that_called_it, r.usd / (SELECT sum(usd) FROM responses WHERE {F}) AS share_of_spend
        FROM r LEFT JOIN c USING (tool) ORDER BY r.usd DESC""", 0, 4, h=18,
          units={"calls": "short", "time_running": "hours", "mean": "s", "longest": "s",
                 "spend_of_responses_that_called_it": "currencyUSD", "share_of_spend": "percentunit"}),
    bars("Tool calls by day", f"SELECT {DAY} AS time, tool AS k, count(*) AS v FROM tool_calls WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 22, unit="short"),
])

# ------------------------------------------------------------------ Sessions
dashboard("lm-sessions", "Sessions", [sessions_table("Sessions in this time range, by spend", 0, 500, h=26)])

# ------------------------------------------------------------------ One session
S = "session_id = '${session}'"
timeline = panel("state-timeline", "Timeline", f"SELECT ts AS time, category AS main FROM segments WHERE {S} AND agent = 'Main session' ORDER BY ts",
                 0, 4, 24, 6, mergeValues=True, showValue="never", rowHeight=0.8, legend={"displayMode": "list", "placement": "bottom"},
                 tooltip={"mode": "single"})
timeline["fieldConfig"]["defaults"]["custom"] = {"fillOpacity": 90, "lineWidth": 0}
timeline["fieldConfig"]["defaults"]["displayName"] = "Main"
timeline["fieldConfig"]["defaults"]["mappings"] = [{"type": "value", "options": {n: {"color": c, "index": i} for i, (n, c) in enumerate(CATS)}}]
dashboard("lm-session", "Session", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {S}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Working time, all agents", f"SELECT sum(secs) FROM segments WHERE {S} AND category IN {WORK}", 4, 0, "hours"),
    stat("Waiting for you", f"SELECT sum(secs) FROM segments WHERE {S} AND category = 'Waiting for you'", 8, 0, "hours"),
    stat("Output tokens", f"SELECT sum(output_tokens) FROM responses WHERE {S}", 12, 0, "short"),
    stat("API responses", f"SELECT count(*) FROM responses WHERE {S}", 16, 0, "short"),
    stat("Subagents", f"SELECT subagents FROM sessions WHERE {S}", 20, 0),
    timeline,
    table("Time by category", f"SELECT agent, category, detail, sum(secs) / 3600.0 AS duration FROM segments WHERE {S} GROUP BY 1, 2, 3 ORDER BY 4 DESC", 0, 20, 24, 10,
          units={"duration": "hours"}),
    ranked("Spend by agent", f"SELECT agent AS k, sum(usd) AS v FROM responses WHERE {S} GROUP BY 1 ORDER BY 2 DESC", 0, 10, 12, 10, unit="currencyUSD"),
    ranked("Spend by activity", f"SELECT tool AS k, sum(usd) AS v FROM response_tools WHERE {S} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 12, 10, 12, 10, unit="currencyUSD"),
    table("Slowest tool calls", f"SELECT ts AS time, secs AS duration, agent, tool, input FROM tool_calls WHERE {S} ORDER BY secs DESC LIMIT 40", 0, 30, h=10,
          units={"duration": "s"}, widths={"time": 150, "duration": 100, "agent": 190, "tool": 130}),
], session=True)
print("wrote", len(os.listdir(os.path.join(HERE, "dashboards"))), "dashboards")
