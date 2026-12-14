#!/usr/bin/env python3
"""Generate the Grafana dashboards for llm-monitoring as JSON files in grafana/dashboards.

Edit this file and re-run it to change the dashboards. Grafana reloads the JSON within 30 seconds.
All panels query the SQLite database that llm_monitoring.py writes (see SCHEMA there).
"""
import json, os, sqlite3, sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from llm_monitoring import SCHEMA, CLAUDE

schema_db = sqlite3.connect(":memory:")
schema_db.executescript(SCHEMA)

DS = {"type": "frser-sqlite-datasource", "uid": "llm-monitoring"}
# Fixed colours for the time categories, chosen for Grafana's dark theme.
CATS = [("Model generating", "#338ced"), ("Writing code", "#e76624"), ("Running commands", "#00a888"),
        ("Reading and other tools", "#d28e05"), ("Waiting on subagents and background work", "#e24d8b"),
        ("Waiting for you", "#0aac23"), ("Mac asleep or unattributed", "#6b7078")]
WORK = "('Model generating','Writing code','Running commands','Reading and other tools')"

# Filters shared by every query. $__from and $__to are the dashboard time range in milliseconds.
T = "ts >= $__from / 1000 AND ts < $__to / 1000"
CLIENT_VAR = "client IN (${client:sqlstring}) AND machine IN (${machine:sqlstring})"
CLIENT_FILTER = f"session_id IN (SELECT session_id FROM sessions WHERE {CLIENT_VAR})"
PROJECT_FILTER = "project IN (${project:sqlstring})"
FT = f"{T} AND {PROJECT_FILTER} AND {CLIENT_FILTER}"
F = FT + " AND agent LIKE '${agents}'"
DAY = "CAST(strftime('%s', date(ts, 'unixepoch', 'localtime'), 'utc') AS INTEGER)"   # local midnight, epoch seconds
PROMPT = "(input_tokens + cache_read_tokens + cache_write_tokens)"
TOKEN_TOTAL = f"({PROMPT} + output_tokens)"
PRICE_COVERAGE = "count(usd) * 1.0 / count(*)"
THINKING_SHARE = "sum(thinking_tokens) * 1.0 / sum(CASE WHEN thinking_tokens IS NOT NULL THEN output_tokens END)"
MODEL_SPEED = "sum(CASE WHEN generating_secs > 0 THEN output_tokens END) / sum(generating_secs)"
CLAUDE_FILTER = f"session_id IN (SELECT session_id FROM sessions WHERE client = '{CLAUDE}')"
WORK_RATE = (f"(SELECT sum(usd) FROM responses WHERE {F} AND {CLAUDE_FILTER}) / "
             f"(SELECT sum(secs) / 3600.0 FROM segments WHERE {F} AND category IN {WORK})")

_id = [0]


def q(sql, series=False):
    sql = " ".join(sql.split())
    return {"datasource": DS, "refId": "A", "queryText": sql, "rawQueryText": sql,
            "queryType": "time series" if series else "table", "timeColumns": ["time", "started", "ended"]}


def panel(kind, title, sql, x, y, w, h, series=False, unit=None, desc=None, panel_id=None, **options):
    # An explicit ID lets a new panel keep existing links stable across generated dashboards.
    if panel_id is None:
        _id[0] += 1
        panel_id = _id[0]
    p = {"id": panel_id, "type": kind, "title": title, "datasource": DS, "targets": [q(sql, series)],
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


def bars(title, sql, x, y, w=24, h=9, unit=None, colors=None, desc=None, panel_id=None):
    """Stacked daily bars. The query returns (time, <label>, <value>) rows; one series per label."""
    # The SQLite plugin cannot pivot an empty result. A null sample keeps missing coverage distinct from zero.
    sql = (f"WITH series AS ({sql}) SELECT time, k, v FROM series "
           "UNION ALL SELECT $__from / 1000, 'No recorded data', CAST(NULL AS REAL) "
           "WHERE NOT EXISTS (SELECT 1 FROM series) ORDER BY time")
    p = panel("timeseries", title, sql, x, y, w, h, series=True, unit=unit, desc=desc, panel_id=panel_id,
              legend={"displayMode": "list", "placement": "bottom", "calcs": ["sum"]},
              tooltip={"mode": "multi", "sort": "desc"})
    p["fieldConfig"]["defaults"]["custom"] = {"drawStyle": "bars", "fillOpacity": 90, "lineWidth": 0, "barWidthFactor": 0.7,
                                              "stacking": {"mode": "normal", "group": "A"}, "showPoints": "never"}
    p["fieldConfig"]["defaults"]["min"] = 0
    # the SQLite plugin names a series "<value column> <label>"; show the label alone
    p["fieldConfig"]["defaults"]["displayName"] = "${__field.labels.k}"
    if unit == "percentunit":
        p["fieldConfig"]["defaults"].update({"max": 1, "decimals": 2})
        p["options"]["legend"]["calcs"] = []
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
    """Column names of a query against the collector's schema."""
    for k, v in {"$__from": "0", "$__to": "0", "${client:sqlstring}": "''", "${machine:sqlstring}": "''", "${project:sqlstring}": "''",
                 "${agents}": "%", "${category:sqlstring}": "''", "${session}": ""}.items():
        sql = sql.replace(k, v)
    return [d[0] for d in schema_db.execute(f"SELECT * FROM ({sql}) LIMIT 0").description]


def lines(title, sql, x, y, w=24, h=9, unit=None, desc=None):
    """Line chart. The query returns (time, k, v) rows; one line per k."""
    p = bars(title, sql, x, y, w, h, unit=unit, desc=desc)
    p["fieldConfig"]["defaults"]["custom"] = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0, "showPoints": "auto", "spanNulls": True}
    p["options"]["legend"]["calcs"] = []
    return p


def columns_chart(title, sql, x, y, w=12, h=8, unit=None, desc=None):
    """Vertical bars from a (k, v) query, in the order the query returns them."""
    p = ranked(title, sql, x, y, w, h, unit=unit, desc=desc)
    p["options"].update({"orientation": "vertical", "showValue": "never", "xTickLabelSpacing": 50})
    p["fieldConfig"]["defaults"]["custom"]["axisGridShow"] = True
    return p


def buckets(expr, edges, unit):
    """SQL CASE that sorts `expr` into labelled ranges, numbered so that they sort in order."""
    parts, lo = [], None
    for i, e in enumerate(edges):
        label = f"under {e}{unit}" if lo is None else f"{lo} to {e}{unit}"
        parts.append(f"WHEN {expr} < {e} THEN '{i + 1}. {label}'")
        lo = e
    return "CASE " + " ".join(parts) + f" ELSE '{len(edges) + 1}. over {lo}{unit}' END"


def distribution(title, table_name, expr, edges, unit, where, x, y, w=12, h=8, desc=None):
    """How many rows fall in each range of `expr`."""
    b = buckets(expr, edges, unit)
    return columns_chart(title, f"SELECT substr({b}, 4) AS k, count(*) AS v FROM {table_name} WHERE {where} GROUP BY {b} ORDER BY {b}", x, y, w, h, unit="short", desc=desc)


DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def week_grid(title, table_name, value, x, y, unit, w=24, desc=None):
    """Hour of day by day of week, as a table with a bar in each cell."""
    local = "ts, 'unixepoch', 'localtime'"
    cols = ", ".join(f"sum(CASE WHEN strftime('%w', {local}) = '{(i + 1) % 7}' THEN {value} END) AS {d}" for i, d in enumerate(DAYS))
    p = table(title, f"SELECT strftime('%H:00', {local}) AS hour, {cols} FROM {table_name} WHERE {F} GROUP BY 1 ORDER BY 1", x, y, w, 20,
              units={d: unit for d in DAYS}, widths={"hour": 70}, desc=desc)
    p["fieldConfig"]["defaults"].update({"color": {"mode": "fixed", "fixedColor": "#338ced"}, "min": 0, "decimals": 1})
    p["fieldConfig"]["defaults"]["custom"] = {"cellOptions": {"type": "gauge", "mode": "basic", "valueDisplayMode": "text"}}
    p["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": "Hour"},
                                          "properties": [{"id": "custom.cellOptions", "value": {"type": "auto"}}]})
    return p


def table(title, sql, x, y, w=24, h=10, units=None, links=None, desc=None, widths=None, panel_id=None):
    p = panel("table", title, sql, x, y, w, h, desc=desc, panel_id=panel_id, cellHeight="sm", footer={"show": False})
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


def variables(category=False, session=False):
    v = [{"name": "client", "label": "Client", "type": "query", "datasource": DS, "multi": True, "includeAll": True,
          "query": "SELECT DISTINCT client FROM sessions ORDER BY 1", "refresh": 1, "current": {"text": "All", "value": "$__all"}},
         {"name": "machine", "label": "Machine", "type": "query", "datasource": DS, "multi": True, "includeAll": True,
          "query": "SELECT DISTINCT machine FROM sessions ORDER BY 1", "refresh": 1, "current": {"text": "All", "value": "$__all"}},
         {"name": "project", "label": "Project", "type": "query", "datasource": DS, "multi": True, "includeAll": True,
          "query": f"SELECT DISTINCT project FROM sessions WHERE {CLIENT_VAR} ORDER BY 1",
          "refresh": 2, "current": {"text": "All", "value": "$__all"}},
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
                  "query": "SELECT client || ' / ' || substr(title, 1, 60) || '  (' || "
                           "strftime('%m-%d %H:%M', started, 'unixepoch', 'localtime') || ')' AS __text, "
                           f"session_id AS __value FROM sessions WHERE {CLIENT_VAR} ORDER BY started DESC"})
    return v


NAV = {"type": "dashboards", "title": "Dashboards", "tags": ["llm-monitoring"], "asDropdown": True, "includeVars": True, "keepTime": True}


def dashboard(uid, title, panels, **var_flags):
    d = {"uid": uid, "title": title, "tags": ["llm-monitoring"], "timezone": "browser", "schemaVersion": 39, "editable": True,
         "time": {"from": "now-7d", "to": "now"}, "refresh": "5m", "links": [NAV],
         "templating": {"list": variables(**var_flags)}, "panels": panels}
    os.makedirs(os.path.join(HERE, "dashboards"), exist_ok=True)
    with open(os.path.join(HERE, "dashboards", uid + ".json"), "w") as fh:
        json.dump(d, fh, indent=1)


SPEND_DESC = ("Estimated spend at standard API list prices. Responses with no estimate still count in sessions and token totals. "
              "Subscription charges are separate.")
COVERAGE_DESC = "Share of recorded responses with an API list-price estimate."
WORK_RATE_DESC = "Spend per hour for Claude Code, which records the timestamps used to calculate working time."
SESSION_LINK = ("Open session", "/d/lm-session/session?var-session=${__data.fields.session_id}"
                                "&from=${__data.fields.from_ms}&to=${__data.fields.to_ms}")
SESSIONS_SQL = f"""
  WITH r AS (SELECT session_id, sum(usd) AS usd, sum({TOKEN_TOTAL}) AS tokens, count(*) AS n, {PRICE_COVERAGE} AS price_coverage
             FROM responses WHERE {F} GROUP BY 1),
       w AS (SELECT session_id, sum(secs) AS secs FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1)
  SELECT s.started, s.title AS session, s.client, s.project, r.usd AS spend, r.price_coverage,
         w.secs / 3600.0 AS working_time, r.tokens, coalesce(r.n, 0) AS responses, s.subagents, s.session_id,
         CAST(s.started * 1000 AS INTEGER) AS from_ms, CAST(s.ended * 1000 + 60000 AS INTEGER) AS to_ms
  FROM sessions s LEFT JOIN r USING (session_id) LEFT JOIN w USING (session_id)
  WHERE s.started < $__to / 1000 AND s.ended >= $__from / 1000 AND {CLIENT_VAR} AND {PROJECT_FILTER}
    AND ('${{agents}}' IN ('%', 'Main session') OR r.session_id IS NOT NULL)
  ORDER BY r.usd DESC, s.started DESC"""


def sessions_table(title, y, limit, h=10):
    return table(title, f"{SESSIONS_SQL} LIMIT {limit}", 0, y, h=h,
                 units={"spend": "currencyUSD", "price_coverage": "percentunit", "working_time": "hours", "tokens": "short"},
                 links={"session": SESSION_LINK}, widths={"started": 150, "client": 135, "project": 160, "spend": 80,
                                                          "price_coverage": 110, "working_time": 110, "tokens": 100})


MISS_DESC = ("A likely miss reads less than half the previous prompt and processes at least half again as "
             "cache writes (Claude Code) or fresh input (Codex and Gemini via Antigravity). First requests, model "
             "changes and requests after compaction are excluded. Extra cost estimates the difference from cached "
             "reads for priced misses only. It is already included in spend. The logs cannot establish the cause.")
# Show zero for no misses, but leave cost unknown if all misses lack a price.
MISS_COST = ("CASE WHEN sum(cache_event = 'miss') = 0 THEN 0.0 "
             "ELSE sum(CASE WHEN cache_event = 'miss' THEN usd_cache_miss END) END")


def cache_summary(y, panel_id):
    return table("Cache reuse and estimated misses by client", f"""
        SELECT client, sum(cache_read_tokens) * 1.0 / sum({PROMPT}) AS cached_input,
               sum(cache_event = 'miss') AS misses,
               count(CASE WHEN cache_event = 'miss' THEN usd_cache_miss END) AS priced_misses,
               {MISS_COST} AS extra_cost, ({MISS_COST}) / sum(usd) AS share_of_spend,
               sum(CASE WHEN cache_event = 'compaction' THEN cache_read_tokens END) * 1.0 /
                   sum(CASE WHEN cache_event = 'compaction' THEN {PROMPT} END) AS cached_after_compaction
        FROM (SELECT * FROM responses WHERE {F}) JOIN sessions USING (session_id)
        GROUP BY client ORDER BY extra_cost DESC""", 0, y, h=5, panel_id=panel_id,
        units={"cached_input": "percentunit", "extra_cost": "currencyUSD", "share_of_spend": "percentunit",
               "cached_after_compaction": "percentunit"},
        widths={"client": 162, "misses": 90, "cached_after_compaction": 205},
        desc=MISS_DESC + " Share of spend uses each client's own priced spend. Cached after compaction measures "
             "the share of input read from cache on the first response after each recorded compaction.")


# ------------------------------------------------------------------ Spend
TYPES = [("Cache reads", "usd_cache_read"), ("Cache writes, 5 min", "usd_cache_write_5m"), ("Cache writes, 1 hour", "usd_cache_write_1h"),
         ("Output, visible", "usd_output_visible"), ("Output, thinking", "usd_output_thinking"), ("Output, no breakdown", "usd_output_unsplit"),
         ("Uncached input", "usd_input"),
         ("Web searches", "usd_web_search")]
# Sum all categories in one pass. Keep the first partial day inside Grafana's visible range.
type_sums = ", ".join(f"sum({c}) AS {c}" for _, c in TYPES)
type_day = (f"WITH daily AS (SELECT max({DAY}, $__from / 1000) AS time, {type_sums} FROM responses WHERE {F} GROUP BY 1) "
            + " UNION ALL ".join(f"SELECT time, '{n}' AS k, {c} AS v FROM daily" for n, c in TYPES))
type_tot = " UNION ALL ".join(f"SELECT '{n}' AS k, sum({c}) AS v FROM responses WHERE {F}" for n, c in TYPES)
dashboard("lm-spend", "Spend", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {F}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Per priced response", f"SELECT avg(usd) FROM responses WHERE {F}", 4, 0, "currencyUSD", decimals=3),
    stat("API responses", f"SELECT count(*) FROM responses WHERE {F}", 8, 0, "short"),
    stat("Prompt cache share of spend", f"SELECT sum(usd_cache_read + usd_cache_write_5m + usd_cache_write_1h) / sum(usd) FROM responses WHERE {F}", 12, 0, "percentunit", decimals=0),
    stat("Output share of spend", f"SELECT sum(coalesce(usd_output_visible, 0) + coalesce(usd_output_thinking, 0) + coalesce(usd_output_unsplit, 0)) / sum(usd) FROM responses WHERE {F}", 16, 0, "percentunit", decimals=0),
    stat("Price coverage", f"SELECT {PRICE_COVERAGE} FROM responses WHERE {F}", 20, 0, "percentunit", decimals=0, desc=COVERAGE_DESC),
    bars("Spend by day, by model", f"SELECT {DAY} AS time, model AS k, sum(usd) AS v FROM responses WHERE {F} AND usd IS NOT NULL GROUP BY 1, 2 ORDER BY 1", 0, 6, 12, unit="currencyUSD"),
    bars("Spend by day, by token type", f"SELECT time, k, v FROM ({type_day}) WHERE v > 0 ORDER BY 1", 12, 6, 12, unit="currencyUSD"),
    bars("Spend by day, by agent", f"SELECT {DAY} AS time, agent AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 15, 12, unit="currencyUSD"),
    bars("Spend by day, by project", f"SELECT {DAY} AS time, project AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 12, 15, 12, unit="currencyUSD"),
    ranked("Spend by token type", f"SELECT k, v FROM ({type_tot}) WHERE v > 0 ORDER BY 2 DESC", 0, 24, 8, unit="currencyUSD"),
    bars("Daily spend share by token type",
         f"SELECT time, k, 1.0 * v / sum(v) OVER (PARTITION BY time) AS v FROM ({type_day}) WHERE v > 0 ORDER BY time",
         8, 24, 16, unit="percentunit", panel_id=15,
         desc="Each bar divides one day’s filtered spend by token type. Days with no spend are blank."),
    cache_summary(33, panel_id=16),
    ranked("Spend by model", f"SELECT model AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC", 0, 38, 12, unit="currencyUSD"),
    ranked("Spend by activity", f"SELECT tool AS k, sum(usd) AS v FROM response_tools WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 12, 38, 12, unit="currencyUSD",
           desc="Spend of the API responses that called each tool. A response that called several tools is shared equally between them. "
                "Most of a response's cost is re-reading the conversation so far."),
    table("By model", f"""SELECT model, count(*) AS responses, sum(input_tokens + cache_read_tokens + cache_write_tokens) * 1.0 / count(*) AS prompt_per_response,
            sum(input_tokens) AS uncached_input, sum(cache_write_tokens) AS cache_writes, sum(cache_read_tokens) AS cache_reads,
            sum(output_tokens) AS output, sum(thinking_tokens) AS thinking, sum(usd) AS spend, {PRICE_COVERAGE} AS price_coverage,
            avg(usd) AS spend_per_priced_response
            FROM responses WHERE {F} GROUP BY 1 ORDER BY spend DESC""", 0, 47, h=7,
          units={"responses": "short", "prompt_per_response": "short", "uncached_input": "short", "cache_writes": "short", "cache_reads": "short",
                 "output": "short", "thinking": "short", "spend": "currencyUSD", "price_coverage": "percentunit",
                 "spend_per_priced_response": "currencyUSD"}),
])

# ------------------------------------------------------------------ Time
FC = F + " AND category IN (${category:sqlstring})"
dashboard("lm-time", "Time", [
    stat("Counted time", f"SELECT sum(secs) FROM segments WHERE {FC}", 0, 0, "hours", desc="Time in the categories selected above."),
    stat("Working time", f"SELECT sum(secs) FROM segments WHERE {F} AND category IN {WORK}", 4, 0, "hours"),
    stat("Model generating", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Model generating'", 8, 0, "hours"),
    stat("Running commands", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Running commands'", 12, 0, "hours"),
    stat("Waiting for you", f"SELECT sum(secs) FROM segments WHERE {F} AND category = 'Waiting for you'", 16, 0, "hours"),
    stat("Spend per working hour", f"SELECT {WORK_RATE}", 20, 0, "currencyUSD", desc=WORK_RATE_DESC),
    bars("Time by day", f"SELECT {DAY} AS time, category AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {FC} GROUP BY 1, 2 ORDER BY 1", 0, 4, unit="suffix: h", colors=CATS),
    table("Where the time went", f"""SELECT category, detail, sum(secs) / 3600.0 AS duration, sum(secs) / (SELECT sum(secs) FROM segments WHERE {FC}) AS share
            FROM segments WHERE {FC} GROUP BY 1, 2 ORDER BY 3 DESC""", 0, 13, 24, 12, units={"duration": "hours", "share": "percentunit"}),
    table("Slowest tool calls", f"""SELECT t.ts AS time, t.secs AS duration, t.tool, t.input, t.project, t.agent,
            CASE t.asked_user WHEN 1 THEN 'yes' ELSE '' END AS asked_you, t.session_id,
            CAST(s.started * 1000 AS INTEGER) AS from_ms, CAST(s.ended * 1000 + 60000 AS INTEGER) AS to_ms
            FROM tool_calls t JOIN sessions s USING (session_id) WHERE {F.replace('ts >=', 't.ts >=').replace('ts <', 't.ts <').replace('project IN', 't.project IN')}
            ORDER BY t.secs DESC LIMIT 50""", 0, 25, 24, 12, units={"duration": "s"}, links={"tool": SESSION_LINK},
               widths={"time": 150, "duration": 100, "tool": 130, "asked_you": 90},
               desc="A call's duration includes any time it waited for your approval."),
], category=True)

# ------------------------------------------------------------------ Tools
dashboard("lm-tools", "Tools", [
    stat("Tool calls", f"SELECT count(*) FROM tool_calls WHERE {F}", 0, 0, "short", w=6),
    stat("Time in tool calls", f"SELECT sum(secs) FROM tool_calls WHERE {F}", 6, 0, "hours", w=6),
    stat("Spend on tool-calling responses", f"SELECT sum(usd) FROM response_tools WHERE {F} AND tool NOT IN ('Reply with no tool call', 'Tool attribution unavailable')", 12, 0, "currencyUSD", w=6),
    stat("Spend on replies with no tool call", f"SELECT sum(usd) FROM response_tools WHERE {F} AND tool = 'Reply with no tool call'", 18, 0, "currencyUSD", w=6),
    table("Tools", f"""
        WITH c AS (SELECT tool, count(*) AS calls, sum(secs) AS secs, max(secs) AS longest FROM tool_calls WHERE {F} GROUP BY 1),
             r AS (SELECT tool, sum(usd) AS usd FROM response_tools WHERE {F} GROUP BY 1),
             names AS (SELECT tool FROM c UNION SELECT tool FROM r)
        SELECT names.tool, c.calls, c.secs / 3600.0 AS time_running, c.secs / c.calls AS mean, c.longest,
               r.usd AS spend_of_responses_that_called_it, r.usd / (SELECT sum(usd) FROM responses WHERE {F}) AS share_of_spend
        FROM names LEFT JOIN r USING (tool) LEFT JOIN c USING (tool) ORDER BY r.usd DESC, c.calls DESC""", 0, 4, h=18,
          units={"calls": "short", "time_running": "hours", "mean": "s", "longest": "s",
                 "spend_of_responses_that_called_it": "currencyUSD", "share_of_spend": "percentunit"}),
    bars("Tool calls by day", f"SELECT {DAY} AS time, tool AS k, count(*) AS v FROM tool_calls WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 22, unit="short"),
])

# ------------------------------------------------------------------ Sessions
dashboard("lm-sessions", "Sessions", [sessions_table("Sessions in this time range, by spend", 0, 500, h=26)])

# ------------------------------------------------------------------ One session
S = "session_id = '${session}'"
timeline = panel("state-timeline", "Timeline", f"SELECT ts AS time, category AS main FROM segments WHERE {S} AND agent = 'Main session' ORDER BY ts",
                 0, 6, 24, 4, mergeValues=True, showValue="never", rowHeight=0.8, legend={"displayMode": "list", "placement": "bottom"},
                 tooltip={"mode": "single"})
timeline["fieldConfig"]["defaults"]["custom"] = {"fillOpacity": 90, "lineWidth": 0}
timeline["fieldConfig"]["defaults"]["displayName"] = "Main"
timeline["fieldConfig"]["defaults"]["mappings"] = [{"type": "value", "options": {n: {"color": c, "index": i} for i, (n, c) in enumerate(CATS)}}]
dashboard("lm-session", "Session", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {S}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Working time, all agents", f"SELECT sum(secs) FROM segments WHERE {S} AND category IN {WORK}", 4, 0, "hours"),
    stat("Waiting for you", f"SELECT sum(secs) FROM segments WHERE {S} AND category = 'Waiting for you'", 8, 0, "hours"),
    stat("Total tokens", f"SELECT sum({TOKEN_TOTAL}) FROM responses WHERE {S}", 12, 0, "short"),
    stat("API responses", f"SELECT count(*) FROM responses WHERE {S}", 16, 0, "short"),
    stat("Subagents", f"SELECT subagents FROM sessions WHERE {S}", 20, 0),
    timeline,
    table("Models in this session", f"SELECT model, count(*) AS responses, sum({TOKEN_TOTAL}) AS tokens, sum(usd) AS spend, "
          f"{PRICE_COVERAGE} AS price_coverage FROM responses WHERE {S} GROUP BY model ORDER BY tokens DESC", 0, 20, h=6,
          units={"responses": "short", "tokens": "short", "spend": "currencyUSD", "price_coverage": "percentunit"}),
    lines("Prompt size per response, main session", f"SELECT ts AS time, 'Prompt tokens' AS k, input_tokens + cache_read_tokens + cache_write_tokens AS v "
          f"FROM responses WHERE {S} AND agent = 'Main session' ORDER BY ts", 0, 26, h=7, unit="short",
          desc="All input tokens sent with each response, including cached input."),
    table("Time by category", f"SELECT agent, category, detail, sum(secs) / 3600.0 AS duration FROM segments WHERE {S} GROUP BY 1, 2, 3 ORDER BY 4 DESC", 0, 33, 24, 10,
          units={"duration": "hours"}),
    ranked("Spend by agent", f"SELECT agent AS k, sum(usd) AS v FROM responses WHERE {S} GROUP BY 1 ORDER BY 2 DESC", 0, 10, 12, 10, unit="currencyUSD"),
    ranked("Spend by activity", f"SELECT tool AS k, sum(usd) AS v FROM response_tools WHERE {S} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 12, 10, 12, 10, unit="currencyUSD"),
    table("Slowest tool calls", f"SELECT ts AS time, secs AS duration, agent, tool, input FROM tool_calls WHERE {S} ORDER BY secs DESC LIMIT 40", 0, 43, h=10,
          units={"duration": "s"}, widths={"time": 150, "duration": 100, "agent": 190, "tool": 130}),
], session=True)

# Joins a row that has session_id to its session, to build the "Open session" link.
SLINK = "CAST(s.started * 1000 AS INTEGER) AS from_ms, CAST(s.ended * 1000 + 60000 AS INTEGER) AS to_ms"
def qual(alias, cond=None):
    """The shared filter with its column names qualified, for queries that join two tables."""
    c = cond or F
    return c.replace("ts >=", f"{alias}.ts >=").replace("ts <", f"{alias}.ts <").replace("project IN", f"{alias}.project IN").replace("agent LIKE", f"{alias}.agent LIKE")


# ------------------------------------------------------------------ Subagents
dashboard("lm-subagents", "Subagents", [
    stat("Subagent runs", f"SELECT count(*) FROM subagent_runs WHERE {F}", 0, 0, "short"),
    stat("Spend on subagents", f"SELECT sum(usd) FROM subagent_runs WHERE {F}", 4, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Share of all spend", f"SELECT (SELECT sum(usd) FROM subagent_runs WHERE {F}) / (SELECT sum(usd) FROM responses WHERE {FT})", 8, 0, "percentunit", decimals=0),
    stat("Spend per run", f"SELECT sum(usd) / count(*) FROM subagent_runs WHERE {F}", 12, 0, "currencyUSD"),
    stat("Working time per run", f"SELECT sum(working_secs) / count(*) FROM subagent_runs WHERE {F}", 16, 0, "s", decimals=0),
    stat("Runs per session that used them", f"SELECT count(*) * 1.0 / count(DISTINCT session_id) FROM subagent_runs WHERE {F}", 20, 0, decimals=1),
    bars("Subagent spend by day", f"SELECT {DAY} AS time, agent AS k, sum(usd) AS v FROM subagent_runs WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 6, 12, unit="currencyUSD"),
    bars("Subagent runs by day", f"SELECT {DAY} AS time, agent AS k, count(*) AS v FROM subagent_runs WHERE {F} GROUP BY 1, 2 ORDER BY 1", 12, 6, 12, unit="short"),
    distribution("Runs by spend", "subagent_runs", "usd", [0.5, 2, 5, 20, 50], " USD", F, 0, 15),
    distribution("Runs by working time", "subagent_runs", "working_secs / 60.0", [1, 5, 15, 60, 240], " min", F, 12, 15),
    table("Most expensive runs", f"""SELECT r.ts AS started, r.description AS task, r.agent, r.project, r.usd AS spend, r.working_secs AS working,
            r.responses, r.tool_calls, r.session_id, {SLINK}
            FROM subagent_runs r JOIN sessions s USING (session_id) WHERE {qual('r')} ORDER BY r.usd DESC LIMIT 50""", 0, 23, h=12,
          units={"spend": "currencyUSD", "working": "s"}, links={"task": SESSION_LINK},
          widths={"started": 150, "agent": 190, "project": 180, "spend": 80, "working": 100, "responses": 90, "tool_calls": 90}),
    table("Sessions by subagent spend", f"""
        WITH r AS (SELECT session_id, count(*) AS runs, sum(usd) AS usd FROM subagent_runs WHERE {F} GROUP BY 1),
             a AS (SELECT session_id, sum(usd) AS usd FROM responses WHERE {FT} GROUP BY 1)
        SELECT s.started, s.title AS session, s.project, r.runs AS subagent_runs, r.usd AS subagent_spend, a.usd AS session_spend,
               r.usd / a.usd AS subagent_share, s.session_id, {SLINK}
        FROM r JOIN sessions s USING (session_id) JOIN a USING (session_id) ORDER BY r.usd DESC LIMIT 50""", 0, 35, h=12,
          units={"subagent_spend": "currencyUSD", "session_spend": "currencyUSD", "subagent_share": "percentunit"}, links={"session": SESSION_LINK},
          widths={"started": 150, "project": 180}),
])

# ------------------------------------------------------------------ Cache
GAP3 = "CASE WHEN gap_secs < 300 THEN 'Under 5 min' WHEN gap_secs < 3600 THEN '5 to 60 min' ELSE 'Over 1 hour' END"
GAP6 = ("CASE WHEN gap_secs < 60 THEN '1. under 1 min' WHEN gap_secs < 300 THEN '2. 1 to 5 min' WHEN gap_secs < 900 THEN '3. 5 to 15 min' "
        "WHEN gap_secs < 3600 THEN '4. 15 to 60 min' WHEN gap_secs < 21600 THEN '5. 1 to 6 hours' ELSE '6. over 6 hours' END")
dashboard("lm-cache", "Cache", [
    stat("Cache writes (Claude Code)", f"SELECT sum(usd_cache_write_5m + usd_cache_write_1h) FROM responses WHERE {F} AND {CLAUDE_FILTER}", 0, 0, "currencyUSD", desc="Only Claude Code logs priced writes separately. Codex and Gemini misses can appear in uncached input."),
    stat("Estimated cache miss cost", f"SELECT {MISS_COST} FROM responses WHERE {F}", 4, 0, "currencyUSD", desc=MISS_DESC),
    stat("Estimated cache misses", f"SELECT sum(cache_event = 'miss') FROM responses WHERE {F}", 8, 0, "short", desc=MISS_DESC),
    stat("Spend on cache reads", f"SELECT sum(usd_cache_read) FROM responses WHERE {F}", 12, 0, "currencyUSD"),
    stat("First writes (Claude Code)", f"SELECT sum(usd_cache_write_5m + usd_cache_write_1h) FROM responses WHERE {F} AND cache_event = 'start' AND {CLAUDE_FILTER}", 16, 0, "currencyUSD",
         desc="Cache writes on the first response of each Claude Code session and subagent run."),
    stat("Input read from cache", f"SELECT sum(cache_read_tokens) * 1.0 / sum(input_tokens + cache_read_tokens + cache_write_tokens) FROM responses WHERE {F}", 20, 0, "percentunit", decimals=0),
    cache_summary(6, panel_id=67),
    bars("Estimated miss cost by time since the previous response", f"SELECT max({DAY}, $__from / 1000) AS time, {GAP3} AS k, sum(usd_cache_miss) AS v FROM responses WHERE {F} AND cache_event = 'miss' GROUP BY 1, 2 ORDER BY 1",
         0, 11, unit="currencyUSD", desc=MISS_DESC),
    ranked("Miss cost by time since the previous response", f"SELECT substr({GAP6}, 4) AS k, sum(usd_cache_miss) AS v FROM responses WHERE {F} AND cache_event = 'miss' GROUP BY {GAP6} ORDER BY {GAP6}",
           0, 20, unit="currencyUSD", desc=MISS_DESC),
    ranked("Miss cost by agent", f"SELECT agent AS k, sum(usd_cache_miss) AS v FROM responses WHERE {F} AND cache_event = 'miss' GROUP BY 1 ORDER BY 2 DESC", 12, 20, unit="currencyUSD"),
    table("Sessions with the highest estimated miss cost", f"""
        SELECT s.started, s.title AS session, s.client, s.project, count(*) AS misses, sum(r.usd_cache_miss) AS extra_cost, sum(r.rewritten_tokens) AS missed_tokens,
               s.session_id, {SLINK}
        FROM responses r JOIN sessions s USING (session_id) WHERE {qual('r')} AND r.cache_event = 'miss' GROUP BY s.session_id ORDER BY extra_cost DESC LIMIT 50""", 0, 29, h=11,
          units={"extra_cost": "currencyUSD", "missed_tokens": "short"}, links={"session": SESSION_LINK}, widths={"started": 150, "project": 180}),
    table("Largest estimated cache misses", f"""
        SELECT r.ts AS time, s.title AS session, s.client, r.agent, r.gap_secs AS since_previous_response, r.rewritten_tokens AS missed_tokens, r.usd_cache_miss AS extra_cost,
               s.session_id, {SLINK}
        FROM responses r JOIN sessions s USING (session_id) WHERE {qual('r')} AND r.cache_event = 'miss' ORDER BY r.usd_cache_miss DESC LIMIT 50""", 0, 40, h=11,
          units={"since_previous_response": "s", "missed_tokens": "short", "extra_cost": "currencyUSD"}, links={"session": SESSION_LINK},
          widths={"time": 150, "agent": 190}),
])

# ------------------------------------------------------------------ Activity
HOUR = "CAST(ts / 3600 AS INTEGER) * 3600"
STATE = "CASE g.category " + " ".join(f"WHEN '{n}' THEN {i}" for i, (n, _) in enumerate(CATS)) + " END"
timeline_all = panel("state-timeline", "Busiest sessions", f"""
    WITH top AS (SELECT session_id FROM segments WHERE {FT} AND agent = 'Main session' AND category NOT IN ('Waiting for you', 'Mac asleep or unattributed')
                 GROUP BY 1 ORDER BY sum(secs) DESC LIMIT 12)
    SELECT time, k, v FROM (
      SELECT g.ts AS time, strftime('%m-%d %H:%M ', s.started, 'unixepoch', 'localtime') || substr(s.title, 1, 30) AS k, {STATE} AS v
      FROM segments g JOIN top USING (session_id) JOIN sessions s USING (session_id) WHERE g.agent = 'Main session' AND {qual('g', T)}
      UNION ALL
      SELECT max(g.ts_end), strftime('%m-%d %H:%M ', s.started, 'unixepoch', 'localtime') || substr(s.title, 1, 30), 7
      FROM segments g JOIN top USING (session_id) JOIN sessions s USING (session_id) WHERE g.agent = 'Main session' GROUP BY s.session_id)
    ORDER BY time""", 0, 15, 24, 12, series=True, mergeValues=True, showValue="never", rowHeight=0.8,
                     legend={"displayMode": "list", "placement": "bottom"}, tooltip={"mode": "single"},
                     desc="What each main session was doing over time, for the 12 sessions with the most active time in the range.")
timeline_all["fieldConfig"]["defaults"]["custom"] = {"fillOpacity": 90, "lineWidth": 0, "spanNulls": True}
timeline_all["fieldConfig"]["defaults"]["displayName"] = "${__field.labels.k}"
timeline_all["fieldConfig"]["defaults"]["mappings"] = [{"type": "value", "options": {
    **{str(i): {"text": n, "color": c, "index": i} for i, (n, c) in enumerate(CATS)}, "7": {"text": "Ended", "color": "transparent", "index": 7}}}]
dashboard("lm-activity", "Activity", [
    stat("Most agents working in one hour", f"SELECT max(v) FROM (SELECT sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY {HOUR})", 0, 0, decimals=1,
         desc="Agent-hours of working time in the busiest hour. 3.0 means three agents working for the whole hour, or six for half of it."),
    stat("Agents working, average over active hours", f"SELECT avg(v) FROM (SELECT sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY {HOUR})", 4, 0, decimals=1),
    stat("Turns", f"SELECT count(*) FROM turns WHERE {FT}", 8, 0, "short", desc="A turn is the stretch a main session runs on its own after one of your messages."),
    stat("Average turn length", f"SELECT avg(secs) FROM turns WHERE {FT}", 12, 0, "s", decimals=0),
    stat("Longest turn", f"SELECT max(secs) FROM turns WHERE {FT}", 16, 0, "s", decimals=0),
    stat("Average wait for your reply", f"SELECT avg(response_secs) FROM turns WHERE {FT}", 20, 0, "s", decimals=0,
         desc="Time a finished turn sat waiting for your next message, not counting time the Mac was asleep."),
    bars("Agents working at once, by hour", f"SELECT {HOUR} AS time, CASE WHEN agent = 'Main session' THEN 'Main sessions' ELSE 'Subagents' END AS k, sum(secs) / 3600.0 AS v "
         f"FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1, 2 ORDER BY 1", 0, 6, unit="short",
         desc="Agent-hours of working time in each hour, which is the average number of agents working during it."),
    timeline_all,
    distribution("Turns by length", "turns", "secs / 60.0", [1, 5, 15, 60, 240], " min", FT, 0, 27,
                 desc="How long main sessions ran on their own after each of your messages, not counting time the Mac was asleep."),
    distribution("Turns by how long they waited for your reply", "turns", "response_secs / 60.0", [1, 5, 15, 60, 240], " min", FT + " AND response_secs IS NOT NULL", 12, 27),
    columns_chart("Time agents spent waiting for you, by hour of day",
                  f"SELECT strftime('%H:00', ts, 'unixepoch', 'localtime') AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category = 'Waiting for you' GROUP BY 1 ORDER BY 1",
                  0, 35, unit="suffix: h"),
    columns_chart("Working time by hour of day",
                  f"SELECT strftime('%H:00', ts, 'unixepoch', 'localtime') AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1 ORDER BY 1",
                  12, 35, unit="suffix: h"),
    week_grid("Working hours by hour and weekday", "segments", f"CASE WHEN category IN {WORK} THEN secs / 3600.0 END", 0, 43, "suffix: h"),
    week_grid("Spend by hour and weekday", "responses", "usd", 0, 63, "currencyUSD"),
])

# ------------------------------------------------------------------ Commands
FB = F + " AND tool IN ('Bash', 'Shell command')"
TOP_PROG = f"(SELECT program FROM tool_calls WHERE {FB} GROUP BY 1 ORDER BY sum(secs) DESC LIMIT 8)"
dashboard("lm-commands", "Commands", [
    stat("Shell commands run", f"SELECT count(*) FROM tool_calls WHERE {FB}", 0, 0, "short"),
    stat("Time running them", f"SELECT sum(secs) FROM tool_calls WHERE {FB}", 4, 0, "hours"),
    stat("Seconds per command", f"SELECT sum(secs) / count(*) FROM tool_calls WHERE {FB}", 8, 0, "s", decimals=1),
    stat("Commands that failed", f"SELECT sum(error) FROM tool_calls WHERE {FB}", 12, 0, "short"),
    stat("Failure rate", f"SELECT sum(error) * 1.0 / count(*) FROM tool_calls WHERE {FB}", 16, 0, "percentunit", decimals=1),
    stat("Different programs", f"SELECT count(DISTINCT program) FROM tool_calls WHERE {FB}", 20, 0, "short"),
    ranked("Time by program", f"SELECT program AS k, sum(secs) / 3600.0 AS v FROM tool_calls WHERE {FB} GROUP BY 1 ORDER BY 2 DESC LIMIT 15", 0, 6, h=11, unit="suffix: h",
           desc="The program is the first real command in the line, after any cd, variable assignments and wrappers such as sudo."),
    ranked("Calls by program", f"SELECT program AS k, count(*) AS v FROM tool_calls WHERE {FB} GROUP BY 1 ORDER BY 2 DESC LIMIT 15", 12, 6, h=11, unit="short"),
    bars("Time by day, top programs", f"SELECT {DAY} AS time, program AS k, sum(secs) / 3600.0 AS v FROM tool_calls WHERE {FB} AND program IN {TOP_PROG} GROUP BY 1, 2 ORDER BY 1", 0, 17, unit="suffix: h"),
    table("Programs", f"""SELECT program, count(*) AS calls, sum(secs) / 3600.0 AS time_running, sum(secs) / count(*) AS mean, max(secs) AS longest,
            sum(error) AS failed, sum(error) * 1.0 / count(*) AS failure_rate, sum(asked_user) AS asked_you
            FROM tool_calls WHERE {FB} GROUP BY 1 ORDER BY 3 DESC""", 0, 26, h=16,
          units={"calls": "short", "time_running": "hours", "mean": "s", "longest": "s", "failure_rate": "percentunit"}),
])

# ------------------------------------------------------------------ Context
SIZE = (f"CASE WHEN {PROMPT} < 50000 THEN '1. under 50k' WHEN {PROMPT} < 100000 THEN '2. 50k to 100k' WHEN {PROMPT} < 200000 THEN '3. 100k to 200k' "
        f"WHEN {PROMPT} < 400000 THEN '4. 200k to 400k' ELSE '5. over 400k' END")
FE = F + " AND kind = 'Compaction'"
dashboard("lm-context", "Context", [
    stat("Prompt size per response", f"SELECT sum({PROMPT}) * 1.0 / count(*) FROM responses WHERE {F}", 0, 0, "short",
         desc="Input tokens sent with each API response, cached or not. The whole conversation so far is sent every time."),
    stat("Largest prompt", f"SELECT max({PROMPT}) FROM responses WHERE {F}", 4, 0, "short"),
    stat("Spend from prompts over 200k", f"SELECT sum(CASE WHEN {PROMPT} >= 200000 THEN usd END) / sum(usd) FROM responses WHERE {F}", 8, 0, "percentunit", decimals=0),
    stat("Spend per response over 200k", f"SELECT sum(usd) / count(*) FROM responses WHERE {F} AND {PROMPT} >= 200000", 12, 0, "currencyUSD", decimals=3),
    stat("Compactions", f"SELECT count(*) FROM events WHERE {FE}", 16, 0, "short"),
    stat("Time spent compacting", f"SELECT sum(secs) FROM events WHERE {FE}", 20, 0, "s", decimals=0),
    bars("Spend by day, by prompt size", f"SELECT {DAY} AS time, substr({SIZE}, 4) AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, {SIZE} ORDER BY 1", 0, 6, unit="currencyUSD"),
    table("By prompt size", f"""SELECT substr({SIZE}, 4) AS prompt_size, count(*) AS responses, sum(usd) AS spend, sum(usd) / count(*) AS spend_per_response,
            sum(usd) / (SELECT sum(usd) FROM responses WHERE {F}) AS share_of_spend, sum(usd_cache_read) / sum(usd) AS cache_read_share
            FROM responses WHERE {F} GROUP BY {SIZE} ORDER BY {SIZE}""", 0, 15, 12, 8,
          units={"responses": "short", "spend": "currencyUSD", "spend_per_response": "currencyUSD", "share_of_spend": "percentunit", "cache_read_share": "percentunit"}),
    lines("Prompt size per response, daily average", f"SELECT {DAY} AS time, CASE WHEN agent = 'Main session' THEN 'Main sessions' ELSE 'Subagents' END AS k, "
          f"sum({PROMPT}) * 1.0 / count(*) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 12, 15, 12, 8, unit="short"),
    table("Sessions by largest prompt", f"""
        WITH r AS (SELECT session_id, max({PROMPT}) AS peak, sum({PROMPT}) * 1.0 / count(*) AS mean, count(*) AS n, sum(usd) AS usd FROM responses WHERE {F} AND agent = 'Main session' GROUP BY 1),
             c AS (SELECT session_id, count(*) AS n FROM events WHERE {FE} GROUP BY 1)
        SELECT s.started, s.title AS session, s.project, r.peak AS largest_prompt, r.mean AS average_prompt, r.n AS responses, r.usd AS main_session_spend,
               coalesce(c.n, 0) AS compactions, s.session_id, {SLINK}
        FROM r JOIN sessions s USING (session_id) LEFT JOIN c USING (session_id) ORDER BY r.peak DESC LIMIT 50""", 0, 23, h=12,
          units={"largest_prompt": "short", "average_prompt": "short", "main_session_spend": "currencyUSD"}, links={"session": SESSION_LINK},
          widths={"started": 150, "project": 180}),
])

# ------------------------------------------------------------------ Models
FG = F + " AND generating_secs > 0"
SPEED_DESC = ("Output tokens divided by the time the model spent producing output, thinking included. "
              "The wait before output starts is only measurable when a response begins with thinking or a tool call.")
dashboard("lm-models", "Models", [
    stat("Output tokens per second", f"SELECT sum(output_tokens) / sum(generating_secs) FROM responses WHERE {FG}", 0, 0, decimals=0, desc=SPEED_DESC),
    stat("Wait before output starts", f"SELECT avg(start_wait_secs) FROM responses WHERE {FG}", 4, 0, "s", decimals=1, desc=SPEED_DESC),
    stat("Seconds generating per response", f"SELECT avg(generating_secs) FROM responses WHERE {FG}", 8, 0, "s", decimals=1),
    stat("Output tokens per response", f"SELECT sum(output_tokens) * 1.0 / count(*) FROM responses WHERE {F}", 12, 0, "short"),
    stat("Thinking share of output", f"SELECT {THINKING_SHARE} FROM responses WHERE {F}", 16, 0, "percentunit", decimals=0,
         desc="Uses responses whose logs include a thinking-token count."),
    stat("Responses", f"SELECT count(*) FROM responses WHERE {F}", 20, 0, "short"),
    lines("Output tokens per second, by model", f"SELECT {DAY} AS time, model AS k, sum(output_tokens) / sum(generating_secs) AS v FROM responses WHERE {FG} GROUP BY 1, 2 ORDER BY 1", 0, 6, 12, unit="short", desc=SPEED_DESC),
    lines("Wait before output starts, by model", f"SELECT {DAY} AS time, model AS k, avg(start_wait_secs) AS v FROM responses WHERE {FG} GROUP BY 1, 2 ORDER BY 1", 12, 6, 12, unit="s", desc=SPEED_DESC),
    columns_chart("Output tokens per second by hour of day", f"SELECT strftime('%H:00', ts, 'unixepoch', 'localtime') AS k, sum(output_tokens) / sum(generating_secs) AS v FROM responses WHERE {FG} GROUP BY 1 ORDER BY 1", 0, 15, unit="short"),
    columns_chart("Wait before output starts by hour of day", f"SELECT strftime('%H:00', ts, 'unixepoch', 'localtime') AS k, avg(start_wait_secs) AS v FROM responses WHERE {FG} GROUP BY 1 ORDER BY 1", 12, 15, unit="s"),
    table("By model and effort", f"""SELECT model, coalesce(effort, 'not recorded') AS effort, count(*) AS responses, sum(usd) AS spend,
            sum({TOKEN_TOTAL}) AS tokens, {MODEL_SPEED} AS tokens_per_second, avg(start_wait_secs) AS wait_before_output, avg(generating_secs) AS generating,
            sum(output_tokens) * 1.0 / count(*) AS output_per_response, {THINKING_SHARE} AS thinking_share,
            avg(usd) AS spend_per_priced_response
            FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY spend DESC""", 0, 23, h=9,
          units={"responses": "short", "tokens": "short", "spend": "currencyUSD", "tokens_per_second": "short", "wait_before_output": "s", "generating": "s",
                 "output_per_response": "short", "thinking_share": "percentunit", "spend_per_priced_response": "currencyUSD"}),
    bars("Spend by day, by effort level", f"SELECT {DAY} AS time, coalesce(effort, 'not recorded') AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1", 0, 32, 12, unit="currencyUSD"),
    bars("Thinking and visible output tokens by day", f"SELECT time, k, v FROM (SELECT {DAY} AS time, 'Thinking' AS k, sum(thinking_tokens) AS v FROM responses WHERE {F} GROUP BY 1 "
         f"UNION ALL SELECT {DAY}, 'Visible', sum(output_tokens - thinking_tokens) FROM responses WHERE {F} GROUP BY 1 "
         f"UNION ALL SELECT {DAY}, 'No breakdown', sum(output_tokens) FROM responses WHERE {F} AND thinking_tokens IS NULL GROUP BY 1) "
         "WHERE v IS NOT NULL ORDER BY 1", 12, 32, 12, unit="short"),
])

# ------------------------------------------------------------------ Errors
FX = F + " AND kind != 'Compaction'"
dashboard("lm-errors", "Errors", [
    stat("Tool calls that failed", f"SELECT sum(error) FROM tool_calls WHERE {F}", 0, 0, "short"),
    stat("Tool failure rate", f"SELECT sum(error) * 1.0 / count(*) FROM tool_calls WHERE {F}", 4, 0, "percentunit", decimals=1),
    stat("API errors", f"SELECT count(*) FROM events WHERE {F} AND kind = 'API error'", 8, 0, "short", desc="Requests the API rejected, including rate limits."),
    stat("Permission denials", f"SELECT count(*) FROM events WHERE {F} AND kind = 'Permission denied'", 12, 0, "short"),
    stat("Interrupted by you", f"SELECT count(*) FROM events WHERE {F} AND kind = 'Interrupted by you'", 16, 0, "short"),
    stat("Calls that asked you first", f"SELECT sum(asked_user) FROM tool_calls WHERE {F}", 20, 0, "short"),
    bars("Errors and interruptions by day", f"SELECT time, k, v FROM (SELECT {DAY} AS time, kind AS k, count(*) AS v FROM events WHERE {FX} GROUP BY 1, 2 "
         f"UNION ALL SELECT {DAY}, 'Tool call failed', sum(error) FROM tool_calls WHERE {F} GROUP BY 1) WHERE v > 0 ORDER BY 1", 0, 6, unit="short"),
    table("Failures by tool", f"""SELECT tool, count(*) AS calls, sum(error) AS failed, sum(error) * 1.0 / count(*) AS failure_rate
            FROM tool_calls WHERE {F} GROUP BY 1 HAVING sum(error) > 0 ORDER BY 3 DESC""", 0, 15, 12, 10, units={"calls": "short", "failure_rate": "percentunit"}),
    table("Shell failures by program", f"""SELECT program, count(*) AS calls, sum(error) AS failed, sum(error) * 1.0 / count(*) AS failure_rate
            FROM tool_calls WHERE {FB} GROUP BY 1 HAVING sum(error) > 0 ORDER BY 3 DESC LIMIT 40""", 12, 15, 12, 10, units={"calls": "short", "failure_rate": "percentunit"}),
    ranked("API errors by kind", f"SELECT detail AS k, count(*) AS v FROM events WHERE {F} AND kind = 'API error' GROUP BY 1 ORDER BY 2 DESC", 0, 25, h=6, unit="short"),
    ranked("Permission denials by reason", f"SELECT detail AS k, count(*) AS v FROM events WHERE {F} AND kind = 'Permission denied' GROUP BY 1 ORDER BY 2 DESC", 12, 25, h=6, unit="short"),
    table("Latest errors and interruptions", f"""SELECT e.ts AS time, e.kind, e.detail, e.agent, s.title AS session, e.project, s.session_id, {SLINK}
            FROM events e JOIN sessions s USING (session_id) WHERE {qual('e', FX)} ORDER BY e.ts DESC LIMIT 100""", 0, 31, h=12,
          links={"session": SESSION_LINK}, widths={"time": 150, "kind": 150, "detail": 160, "agent": 190}),
])

# ------------------------------------------------------------------ Budget
# These panels follow the calendar, not the dashboard's time range.
FP = f"{PROJECT_FILTER} AND {CLIENT_FILTER} AND agent LIKE '${{agents}}'"
M0 = "CAST(strftime('%s', 'now', 'localtime', 'start of month', 'utc') AS INTEGER)"                 # start of this month, local time
M1 = "CAST(strftime('%s', 'now', 'localtime', 'start of month', '+1 month', 'utc') AS INTEGER)"    # start of next month
ML = "CAST(strftime('%s', 'now', 'localtime', 'start of month', '-1 month', 'utc') AS INTEGER)"    # start of last month
NOW = "CAST(strftime('%s', 'now') AS INTEGER)"
PERIOD_SPEND = "CASE WHEN count(*) = 0 THEN 0 ELSE sum(usd) END"
MTD = f"(SELECT {PERIOD_SPEND} FROM responses WHERE ts >= {M0} AND {FP})"
WEEK = "CAST(strftime('%s', date(ts, 'unixepoch', 'localtime', 'weekday 0', '-6 days'), 'utc') AS INTEGER)"   # the Monday of the week
MONTH = "CAST(strftime('%s', date(ts, 'unixepoch', 'localtime', 'start of month'), 'utc') AS INTEGER)"


def pinned(p, span):
    """Show a fixed span ending now, whatever the dashboard's time range is."""
    p["timeFrom"] = span
    p["hideTimeOverride"] = True
    return p


dashboard("lm-budget", "Budget", [
    stat("This month so far", f"SELECT {MTD}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Per day this month", f"SELECT {MTD} / (({NOW} - {M0}) / 86400.0)", 4, 0, "currencyUSD"),
    stat("Month total at this daily rate", f"SELECT {MTD} / (({NOW} - {M0}) / 86400.0) * (({M1} - {M0}) / 86400.0)", 8, 0, "currencyUSD",
         desc="This month's spend per day so far, multiplied by the number of days in the month. Arithmetic, not a forecast."),
    stat("Last month", f"SELECT {PERIOD_SPEND} FROM responses WHERE ts >= {ML} AND ts < {M0} AND {FP}", 12, 0, "currencyUSD"),
    stat("Last 7 days", f"SELECT {PERIOD_SPEND} FROM responses WHERE ts >= {NOW} - 7 * 86400 AND {FP}", 16, 0, "currencyUSD"),
    stat("The 7 days before that", f"SELECT {PERIOD_SPEND} FROM responses WHERE ts >= {NOW} - 14 * 86400 AND ts < {NOW} - 7 * 86400 AND {FP}", 20, 0, "currencyUSD"),
    pinned(lines("Spend this month, running total", f"SELECT time, 'This month' AS k, sum(v) OVER (ORDER BY time) AS v FROM "
                 f"(SELECT {DAY} AS time, sum(usd) AS v FROM responses WHERE ts >= {M0} AND {FP} GROUP BY 1) ORDER BY 1", 0, 6, 12, unit="currencyUSD"), "32d"),
    pinned(bars("Spend by day this month", f"SELECT {DAY} AS time, model AS k, sum(usd) AS v FROM responses WHERE ts >= {M0} AND {FP} GROUP BY 1, 2 ORDER BY 1", 12, 6, 12, unit="currencyUSD"), "32d"),
    pinned(bars("Spend by week, last 12 weeks", f"SELECT {WEEK} AS time, model AS k, sum(usd) AS v FROM responses WHERE ts >= {NOW} - 84 * 86400 AND {FP} GROUP BY 1, 2 ORDER BY 1", 0, 15, 12, unit="currencyUSD"), "91d"),
    pinned(bars("Spend by month, by project", f"SELECT {MONTH} AS time, project AS k, sum(usd) AS v FROM responses WHERE ts >= {NOW} - 366 * 86400 AND {FP} GROUP BY 1, 2 ORDER BY 1", 12, 15, 12, unit="currencyUSD"), "370d"),
    table("By month", f"""SELECT strftime('%Y-%m', ts, 'unixepoch', 'localtime') AS month, sum(usd) AS spend, count(DISTINCT session_id) AS sessions,
            sum(usd) / count(DISTINCT session_id) AS spend_per_session, sum(output_tokens) AS output_tokens, {PRICE_COVERAGE} AS price_coverage,
            sum(CASE WHEN agent != 'Main session' THEN usd END) / sum(usd) AS subagent_share
            FROM responses WHERE {FP} GROUP BY 1 ORDER BY 1 DESC""", 0, 24, h=8,
          units={"spend": "currencyUSD", "spend_per_session": "currencyUSD", "output_tokens": "short",
                 "price_coverage": "percentunit", "subagent_share": "percentunit"}),
])
# ------------------------------------------------------------------ Overview
# The page to look at first: the main numbers and charts from every other dashboard, most important first.


def section(title, y):
    _id[0] += 1
    return {"id": _id[0], "type": "row", "title": title, "collapsed": False, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


dashboard("lm-overview", "Overview", [
    stat("Spend, API list price", f"SELECT sum(usd) FROM responses WHERE {F}", 0, 0, "currencyUSD", desc=SPEND_DESC),
    stat("Price coverage", f"SELECT {PRICE_COVERAGE} FROM responses WHERE {F}", 4, 0, "percentunit", decimals=0, desc=COVERAGE_DESC),
    stat("Total tokens", f"SELECT sum({TOKEN_TOTAL}) FROM responses WHERE {F}", 8, 0, "short"),
    stat("Working time", f"SELECT sum(secs) FROM segments WHERE {F} AND category IN {WORK}", 12, 0, "hours",
         desc="Time the model was generating or a tool was running. Excludes waiting and sleep."),
    stat("Agents working at once, average", f"SELECT avg(v) FROM (SELECT sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY {HOUR})",
         16, 0, decimals=1, desc="Agent-hours of working time per hour, averaged over the hours in which any agent worked."),
    stat("Sessions with usage", f"SELECT count(DISTINCT session_id) FROM responses WHERE {F}", 20, 0),
    stat("Estimated cache miss cost", f"SELECT {MISS_COST} FROM responses WHERE {F}", 24, 0, "currencyUSD", desc=MISS_DESC),
    stat("Average wait for your reply", f"SELECT avg(response_secs) FROM turns WHERE {FT}", 28, 0, "s", decimals=0,
         desc="Time a finished turn sat waiting for your next message, not counting time the Mac was asleep."),
    stat("Tool failure rate", f"SELECT sum(error) * 1.0 / count(*) FROM tool_calls WHERE {F}", 32, 0, "percentunit", decimals=1),

    section("Usage, spend and work by day", 9),
    bars("Spend by day, by model", f"SELECT {DAY} AS time, model AS k, sum(usd) AS v FROM responses WHERE {F} AND usd IS NOT NULL GROUP BY 1, 2 ORDER BY 1", 0, 10, 12, unit="currencyUSD", desc=SPEND_DESC),
    bars("Tokens by day, by model", f"SELECT {DAY} AS time, model AS k, sum({TOKEN_TOTAL}) AS v FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY 1",
         12, 10, 12, unit="short"),
    bars("Working time by day", f"SELECT {DAY} AS time, category AS k, sum(secs) / 3600.0 AS v FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1, 2 ORDER BY 1",
         0, 19, 12, h=8, unit="suffix: h", colors=CATS),
    bars("Agents working at once, by hour", f"SELECT {HOUR} AS time, CASE WHEN agent = 'Main session' THEN 'Main sessions' ELSE 'Subagents' END AS k, sum(secs) / 3600.0 AS v "
         f"FROM segments WHERE {F} AND category IN {WORK} GROUP BY 1, 2 ORDER BY 1", 12, 19, 12, h=8, unit="short",
         desc="Agent-hours of working time in each hour, which is the average number of agents working during it."),

    section("Where the spend goes", 27),
    ranked("Spend by project", f"SELECT project AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 0, 28, unit="currencyUSD"),
    ranked("Spend by agent", f"SELECT agent AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 12, 28, unit="currencyUSD"),
    ranked("Spend by activity", f"SELECT tool AS k, sum(usd) AS v FROM response_tools WHERE {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 12", 0, 37, unit="currencyUSD",
           desc="Spend of the API responses that called each tool. A response that called several tools is shared equally between them."),
    ranked("Spend by token type", f"SELECT k, v FROM ({type_tot}) WHERE v > 0 ORDER BY 2 DESC", 12, 37, unit="currencyUSD"),

    section("Sessions", 46),
    dict(timeline_all, gridPos={"x": 0, "y": 47, "w": 24, "h": 12}),
    sessions_table("Most expensive sessions", 59, 15),

    section("Waste and waiting", 69),
    ranked("Cache miss cost by time since the last response", f"SELECT substr({GAP6}, 4) AS k, sum(usd_cache_miss) AS v FROM responses "
           f"WHERE {F} AND cache_event = 'miss' GROUP BY {GAP6} ORDER BY {GAP6}", 0, 70, h=8, unit="currencyUSD", desc=MISS_DESC),
    distribution("Turns by how long they waited for your reply", "turns", "response_secs / 60.0", [1, 5, 15, 60, 240], " min", FT + " AND response_secs IS NOT NULL", 12, 70),
    bars("Spend by day, by prompt size", f"SELECT {DAY} AS time, substr({SIZE}, 4) AS k, sum(usd) AS v FROM responses WHERE {F} GROUP BY 1, {SIZE} ORDER BY 1",
         0, 78, 12, unit="currencyUSD", desc="Prompt size is the input tokens sent with a response, cached or not. Larger prompts cost more on every turn."),
    bars("Errors and interruptions by day", f"SELECT time, k, v FROM (SELECT {DAY} AS time, kind AS k, count(*) AS v FROM events WHERE {FX} GROUP BY 1, 2 "
         f"UNION ALL SELECT {DAY}, 'Tool call failed', sum(error) FROM tool_calls WHERE {F} GROUP BY 1) WHERE v > 0 ORDER BY 1", 12, 78, 12, unit="short"),

    section("Models", 87),
    table("By model and effort", f"""SELECT model, coalesce(effort, 'not recorded') AS effort, count(*) AS responses, sum(usd) AS spend,
            sum({TOKEN_TOTAL}) AS tokens, {MODEL_SPEED} AS tokens_per_second, avg(start_wait_secs) AS wait_before_output,
            {THINKING_SHARE} AS thinking_share, avg(usd) AS spend_per_priced_response
            FROM responses WHERE {F} GROUP BY 1, 2 ORDER BY spend DESC""", 0, 88, h=7,
          units={"responses": "short", "tokens": "short", "spend": "currencyUSD", "tokens_per_second": "short", "wait_before_output": "s",
                 "thinking_share": "percentunit", "spend_per_priced_response": "currencyUSD"}, desc=SPEED_DESC),
])
print("wrote", len(os.listdir(os.path.join(HERE, "dashboards"))), "dashboards")
