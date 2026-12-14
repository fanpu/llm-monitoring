import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import llm_monitoring as lm


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(map(json.dumps, rows)) + "\n")


def rollout(kind, payload, second):
    return {"timestamp": f"2026-12-04T00:00:{second:02}Z", "type": kind, "payload": payload}


def legacy(last, total, second):
    return rollout("event_msg", {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": total}}, second)


class UsageSourcesTest(unittest.TestCase):
    def test_backfill_reuses_parse_cache_and_keeps_response_counts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            codex = root / "codex"
            agy = root / "agy"
            usage = {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 70,
                     "reasoning_output_tokens": 10, "total_tokens": 120}
            total = {name: value * 2 for name, value in usage.items()}
            model = "gpt-6.2-sol"
            rows = [
                rollout("session_meta", {"id": "example", "cwd": "/tmp/fixture"}, 0),
                rollout("session_meta", {"id": "parent", "cwd": "/tmp/parent"}, 0),
                rollout("turn_context", {"model": model}, 1),
                legacy(usage, usage, 2),
                rollout("token_usage_record", {"response_id": "resp_2", "model": model,
                                              "usage": usage, "thread_token_usage": total}, 3),
                legacy(usage, total, 4),
                legacy(usage, total, 5),
                rollout("event_msg", {"type": "item_completed", "item": {
                    "type": "CommandExecution", "id": "exec_1", "command": ["/bin/zsh", "-lc", "git status"],
                    "duration": {"secs": 1, "nanos": 500_000_000}, "exit_code": 1, "status": "failed"}}, 6),
            ]
            write_rows(codex / "sessions/2026/12/04/rollout-example.jsonl", rows)
            write_rows(codex / "archived_sessions/rollout-example.jsonl", rows)
            transcript = agy / "brain/example/.system_generated/logs/transcript_full.jsonl"
            step = {"created_at": "2026-12-04T00:00:10Z", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "step_index": 2, "model": "gemini-4-neon-high", "input_tokens": 30,
                    "cache_read_tokens": 70, "output_tokens": 20, "tool_calls": [{"name": "read_file"}]}
            write_rows(transcript, [step, step, dict(step, step_index=3, model="unknown")])
            index = agy / "cache/last_conversations.json"
            index.parent.mkdir()
            index.write_text(json.dumps({"/tmp/fixture": "example"}))
            db = root / "cache/llm_monitoring.db"
            with patch.multiple(lm, PROJECTS=str(root / "claude"), CODEX_HOME=str(codex), ANTIGRAVITY_HOME=str(agy),
                                CACHE=str(db.parent), DB=str(db)), patch.object(lm, "sleep_intervals", return_value=([], None)):
                for _ in range(2):
                    lm.build(verbose=False)
                    with sqlite3.connect(db) as con:
                        self.assertEqual(con.execute("""SELECT client, count(DISTINCT session_id), count(*), count(usd),
                                                      sum(input_tokens), sum(cache_read_tokens), sum(output_tokens),
                                                      sum(thinking_tokens) FROM responses JOIN sessions USING (session_id)
                                                      GROUP BY client ORDER BY client""").fetchall(), [
                            (lm.ANTIGRAVITY, 1, 2, 1, 60, 140, 40, None),
                            (lm.CODEX, 1, 2, 2, 60, 140, 40, 20),
                        ])
                        self.assertEqual(con.execute("SELECT tool, secs, error, program FROM tool_calls").fetchall(),
                                         [("Shell command", 1.5, 1, "git status")])
                        usd, output, unsplit = con.execute("""SELECT usd, usd_output_visible, usd_output_unsplit
                                                               FROM responses WHERE model = 'gemini-4-neon-high'""").fetchone()
                        self.assertAlmostEqual(usd, (30 * 3 + 70 * 0.15 + 20 * 15) / 1e6)
                        self.assertIsNone(output)
                        self.assertAlmostEqual(unsplit, 20 * 15 / 1e6)

    def test_codex_pricing_uses_total_prompt_and_requires_cache_retention(self):
        cost = lm.list_price(lm.CODEX, "gpt-6.2-sol", 100_000, 10, 200_000, 0, 2)
        self.assertAlmostEqual(sum(v for v in cost if v is not None), (100_000 * 4 + 200_000 * 0.20 + 10 * 15) / 1e6)
        self.assertIsNone(lm.list_price(lm.CODEX, "gpt-6.2-sol", 100, 10, 20, 1, 2))


if __name__ == "__main__":
    unittest.main()
