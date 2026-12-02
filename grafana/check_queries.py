#!/usr/bin/env python3
"""Run every panel query of every generated dashboard through Grafana and report failures or empty results."""
import glob, json, os, sqlite3, sys, time, urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
URL = "http://127.0.0.1:8379/api/ds/query"
con = sqlite3.connect(os.path.expanduser("~/.cache/llm-monitoring/llm_monitoring.db"))
projects = ",".join("'" + p.replace("'", "''") + "'" for (p,) in con.execute("SELECT DISTINCT project FROM sessions"))
session = con.execute("SELECT session_id FROM responses GROUP BY 1 ORDER BY sum(usd) DESC LIMIT 1").fetchone()[0]
cats = "'Model generating','Writing code','Running commands','Reading and other tools','Waiting on subagents and background work'"
now = int(time.time() * 1000)
sub = {"$__from": str(now - 7 * 86400000), "$__to": str(now), "${project:sqlstring}": projects, "${agents}": "%",
       "${category:sqlstring}": cats, "${session}": session}
bad = 0
for path in sorted(glob.glob(os.path.join(HERE, "dashboards", "*.json"))):
    d = json.load(open(path))
    for p in d["panels"]:
        if p["type"] == "row":
            continue
        t = dict(p["targets"][0])
        for k, v in sub.items():
            t["queryText"] = t["queryText"].replace(k, v)
        t["rawQueryText"] = t["queryText"]
        body = json.dumps({"queries": [t], "from": sub["$__from"], "to": sub["$__to"]}).encode()
        req = urllib.request.Request(URL, body, {"Content-Type": "application/json"})
        try:
            res = json.load(urllib.request.urlopen(req))["results"]["A"]
        except urllib.error.HTTPError as e:
            res = json.load(e)["results"]["A"]
        frames = res.get("frames", [])
        rows = sum(len(f["data"]["values"][0]) if f["data"]["values"] else 0 for f in frames)
        status = "ERROR " + res["error"][:200] if res.get("error") else ("EMPTY" if not rows else "ok")
        bad += status != "ok"
        if status != "ok" or "-v" in sys.argv:
            first = frames[0] if frames else None
            fields = [(f["name"], f["type"], f.get("labels")) for f in first["schema"]["fields"]] if first else None
            print(f"{d['title']:<9} {p['type']:<14} {p['title'][:34]:<34} {status}  frames={len(frames)} rows={rows} {fields if '-v' in sys.argv else ''}")
print("panels with problems:", bad)
