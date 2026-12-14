import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import llm_monitoring as lm


def response(ts, total, read, model="gpt-6.2-sol", client=lm.CODEX, write=0, run="a"):
    inp = total - read - write
    if client == lm.CLAUDE:
        costs = lm.price(model, dict(input_tokens=inp, cache_read_input_tokens=read,
                                     cache_creation_input_tokens=write))
    else:
        costs = lm.list_price(client, model, inp, 0, read, write, 0)
    usd = sum(x for x in costs if x is not None) if costs else None
    return (ts, "session", "project", "agent", model, None, inp, 0, read, write, 0, usd,
            *(costs or [None] * 7)[:7], run, None, None, None, None)


class CacheMissTest(unittest.TestCase):
    def test_boundaries_and_lost_reuse(self):
        rows = [response(0, 100000, 0), response(1, 102000, 100000), response(2, 120000, 5000),
                response(3, 100000, 0, run="b"), response(4, 128000, 0),
                response(5, 135000, 0, model="gpt-6.3-astra"), response(6, 13000, 0, model="gpt-6.3-astra")]
        db = dict(responses=rows[::-1], events=[(3, "session", "", "", "a", "Compaction", "", None, None)],
                  runs={}, tool_calls=[], segments=[], response_tools=[])
        result = sorted(lm.derive(db, {"session": lm.CODEX})["responses"])
        self.assertEqual([r[-3] for r in result], ["start", "hit", "miss", "start", "compaction", "model_change", None])
        self.assertEqual(result[2][-2], 97000)
        self.assertAlmostEqual(result[2][-1], 97000 * 1.9 / 1e6)
        self.assertEqual(result[4][-4], 2)

    def test_current_prompt_price_tier_and_unknown_price(self):
        for model, expected in [("gpt-6.3-astra", 15.2), ("gpt-6.2-sol", 3.8), ("unknown", None)]:
            prev = response(1, 260000, 250000, model)
            row = response(2, 280000, 0, model)
            event, tokens, usd = lm.cache_event(lm.CODEX, prev, row, False)
            self.assertEqual((event, tokens), ("miss", 260000))
            if expected is None:
                self.assertIsNone(usd)
            else:
                self.assertAlmostEqual(usd, 260000 * expected / 1e6)

    def test_eligibility_and_thresholds(self):
        for client, model, minimum in [(lm.CODEX, "gpt-6.2-sol", 1024),
                                       (lm.ANTIGRAVITY, "gemini-4-neon-xhigh", 4096)]:
            def check(size, read):
                return lm.cache_event(client, response(1, size, 0, model, client),
                                      response(2, 8000, read, model, client), False)[0]
            self.assertIsNone(check(minimum - 1, 0))
            self.assertEqual(check(minimum, 0), "miss")
            self.assertEqual(check(6000, 3000), "hit")
            self.assertEqual(check(6000, 2999), "miss")

    def test_gemini_separate_counters_checkpoint_and_pricing(self):
        def step(i, read, new):
            return dict(type="PLANNER_RESPONSE", status="DONE", model="gemini-4-neon-xhigh", step_index=i,
                        created_at=f"2026-12-04T00:00:0{i}Z", input_tokens=new, cache_read_tokens=read, output_tokens=1)
        with TemporaryDirectory() as root:
            path = Path(root) / "data"
            rows = [step(1, 9000, 1000), step(2, 2000, 11000),
                    dict(type="CHECKPOINT", status="DONE", created_at="2026-12-04T00:00:03Z"), step(4, 0, 9000)]
            path.write_text("\n".join(map(json.dumps, rows)))
            ev = lm.parse_antigravity(path)["events"]
        self.assertEqual([e[0] for e in ev], ["K", "K", "C", "K"])
        inputs = [response(i, e[3]+e[5], e[5], e[2], lm.ANTIGRAVITY) for i, e in enumerate(ev) if e[0] == "K"]
        event, lost, cost = lm.cache_event(lm.ANTIGRAVITY, *inputs[:2], False)
        self.assertEqual((event, lost), ("miss", 8000))
        self.assertAlmostEqual(cost, 8000 * 2.85 / 1e6)
        self.assertEqual(lm.cache_event(lm.ANTIGRAVITY, *inputs[1:], True)[0], "compaction")
        self.assertEqual(lm.list_price(lm.ANTIGRAVITY, "gemini-4-carbon-high", 1000000, 0, 0, 0, None)[0], 4)

    def test_claude_explicit_writes_and_compaction(self):
        def row(ts, read, write):
            return response(ts, 12000, read, "claude-opus-4-8", lm.CLAUDE, write)
        prev = row(1, 10000, 2000)
        self.assertEqual(lm.cache_event(lm.CLAUDE, prev, row(2, 0, 0), False)[0], "hit")
        event, lost, cost = lm.cache_event(lm.CLAUDE, prev, row(2, 0, 12000), False)
        self.assertEqual((event, lost), ("miss", 12000))
        self.assertAlmostEqual(cost, 12000 * (6.25 - .5) / 1e6)
        self.assertEqual(lm.cache_event(lm.CLAUDE, prev, row(2, 0, 12000), True)[0], "compaction")

    def test_codex_mirrored_legacy_totals_after_compaction(self):
        usage = dict(input_tokens=10000, cached_input_tokens=6000, output_tokens=10, total_tokens=10010)
        def event(kind, **payload):
            return dict(type=kind, timestamp="2026-12-04T00:00:00Z", payload=payload)
        def legacy(total):
            return event("event_msg", type="token_count", info=dict(last_token_usage=usage, total_token_usage=dict(total_tokens=total)))
        rows = [event("compacted", latest_token_usage_record=dict(usage=usage)), legacy(15000),
                event("token_usage_record", response_id="a", usage=usage, thread_token_usage=dict(total_tokens=40000)),
                legacy(25010), legacy(25010), legacy(35020),
                event("token_usage_record", response_id="b", usage=usage, thread_token_usage=dict(total_tokens=50010)),
                legacy(45030)]
        with TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text("\n".join(map(json.dumps, rows)))
            events = lm.parse_codex(path)["events"]
        self.assertEqual([e[0] for e in events], ["C", "K", "K", "K"])


if __name__ == "__main__":
    unittest.main()
