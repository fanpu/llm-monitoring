import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import llm_monitoring as lm


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n")


def claude_session(cwd):
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}
    return [
        {"type": "user", "timestamp": "2026-12-04T00:00:00Z", "cwd": cwd, "message": {"role": "user", "content": "hi"}},
        {"type": "assistant", "timestamp": "2026-12-04T00:00:05Z", "cwd": cwd,
         "message": {"id": "msg_1", "model": "claude-opus-4-5", "usage": usage, "content": [{"type": "text", "text": "ok"}]}},
    ]


class RemoteMachinesTest(unittest.TestCase):
    def test_same_ids_on_two_machines_stay_separate_and_local_totals_unchanged(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sid, run = "11111111-2222-3333-4444-555555555555", "agent-a1"
            # The same session and subagent ids on both machines, as happens when a transcript is copied.
            for base, cwd in ((root / "local/claude", "/Users/me/ml/proj"), (root / "spark/claude", "/home/me/ml/proj")):
                write_rows(base / "-x" / f"{sid}.jsonl", claude_session(cwd))
                write_rows(base / "-x" / sid / "subagents" / f"{run}.jsonl", claude_session(cwd))
            remotes = root / "remotes.json"
            remotes.write_text(json.dumps([{"machine": "spark", "home": "/home/me",
                                            "claude_projects": str(root / "spark/claude")}]))
            db = root / "cache/llm_monitoring.db"

            def totals(remotes_path):
                with patch.multiple(lm, PROJECTS=str(root / "local/claude"), CODEX_HOME=str(root / "none"),
                                    ANTIGRAVITY_HOME=str(root / "none"), CACHE=str(db.parent), DB=str(db),
                                    HOME="/Users/me", MACHINE="mac", REMOTES=str(remotes_path)), \
                        patch.object(lm, "sleep_intervals", return_value=([], None)):
                    lm.build(verbose=False)
                with sqlite3.connect(db) as con:
                    return (con.execute("SELECT session_id, machine, project FROM sessions ORDER BY machine").fetchall(),
                            con.execute("""SELECT s.machine, count(*), sum(r.output_tokens) FROM responses r
                                           JOIN sessions s USING (session_id) GROUP BY 1 ORDER BY 1""").fetchall(),
                            con.execute("SELECT count(DISTINCT run_id) FROM subagent_runs").fetchone()[0])

            local_only = totals(root / "missing.json")
            sessions, by_machine, runs = totals(remotes)
            self.assertEqual(sessions, [(sid, "mac", "~/ml/proj"), ("spark:" + sid, "spark", "~/ml/proj")])
            # Main session plus one subagent response per machine; the local row matches the local-only build.
            self.assertEqual(by_machine, [("mac", 2, 10), ("spark", 2, 10)])
            self.assertEqual(local_only[1], [("mac", 2, 10)])
            self.assertEqual(runs, 2)


if __name__ == "__main__":
    unittest.main()
