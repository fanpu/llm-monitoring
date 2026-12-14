#!/usr/bin/env python3
"""Check generated dashboard queries against Grafana or directly against SQLite."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8379/api/ds/query"
CATEGORIES = ("Model generating", "Writing code", "Running commands", "Reading and other tools",
              "Waiting on subagents and background work")


def sql_list(values):
    return ",".join("'" + v.replace("'", "''") + "'" for v in values) or "NULL"


def fill(sql, values):
    return re.sub(r"\$__from|\$__to|\$\{[^}]+\}", lambda match: values[match[0]], sql)


def grafana_rows(target, sql, values):
    target = {**target, "queryText": sql, "rawQueryText": sql}
    body = json.dumps({"queries": [target], "from": values["$__from"], "to": values["$__to"]}).encode()
    req = urllib.request.Request(URL, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as fh:
            result = json.load(fh)["results"][target["refId"]]
    except urllib.error.HTTPError as exc:
        with exc:
            result = json.load(exc)["results"][target["refId"]]
    if result.get("error"):
        raise ValueError(result["error"])
    return sum(len(f["data"]["values"][0]) for f in result.get("frames", []) if f["data"]["values"])


def check(con, dashboards, direct, verbose):
    clients = [client for (client,) in con.execute("SELECT DISTINCT client FROM sessions ORDER BY 1")]
    now = int(time.time() * 1000)
    errors = empty = checked = 0
    for client in [None, *clients]:
        selected = [client] if client else clients
        client_sql = sql_list(selected)
        projects = [p for (p,) in con.execute(f"SELECT DISTINCT project FROM sessions WHERE client IN ({client_sql})")]
        session = con.execute(f"""SELECT session_id FROM sessions JOIN responses USING (session_id)
                                WHERE client IN ({client_sql}) GROUP BY 1 ORDER BY count(*) DESC LIMIT 1""").fetchone()
        values = {"$__from": str(now - 7 * 86400000), "$__to": str(now), "${client:sqlstring}": client_sql,
                  "${machine:sqlstring}": sql_list([m for (m,) in con.execute("SELECT DISTINCT machine FROM sessions")]),
                  "${project:sqlstring}": sql_list(projects), "${agents}": "%",
                  "${category:sqlstring}": sql_list(CATEGORIES), "${session}": session[0].replace("'", "''") if session else ""}
        for dashboard in dashboards:
            queries = [(v["name"], None, v["query"]) for v in dashboard["templating"]["list"] if v["type"] == "query"]
            queries.extend((p["title"], t, t["queryText"]) for p in dashboard["panels"] for t in p.get("targets", []))
            for name, target, sql in queries:
                where = f"{client or 'All'} / {dashboard['title']} / {name}"
                checked += 1
                try:
                    sql = fill(sql, values)
                    rows = (len(con.execute(sql).fetchall()) if direct or target is None else grafana_rows(target, sql, values))
                except (sqlite3.Error, ValueError, KeyError) as exc:
                    errors += 1
                    print(f"ERROR {where} — {exc}")
                else:
                    empty += rows == 0
                    if verbose:
                        print(f"{where} — {rows} rows")
    print(f"{checked} queries checked, {errors} errors, {empty} empty results")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path.home() / ".cache/llm-monitoring/llm_monitoring.db")
    parser.add_argument("--sqlite", action="store_true", help="execute panel queries directly in SQLite")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    dashboards = [json.loads(path.read_text()) for path in sorted((HERE / "dashboards").glob("*.json"))]
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        return bool(check(con, dashboards, args.sqlite, args.verbose))


if __name__ == "__main__":
    raise SystemExit(main())
