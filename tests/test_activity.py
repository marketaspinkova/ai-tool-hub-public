"""The activity log helpers: readable times, conversation groups and row order."""
import unittest

from ai_tool_hub.activity import conversation_groups, display_time


class ActivityViewTest(unittest.TestCase):
    def test_interleaved_conversations(self):
        rows = [dict(id=i, conversation=c, account=a) for i, c, a in [
            ("4", "thread", "a"), ("3", "thread", "b"), ("2", None, "a"), ("1", "thread", "a")]]
        self.assertEqual([[r["id"] for r in g] for g in conversation_groups(rows)],
                         [["1", "4"], ["3"], ["2"]])

    def test_display_time_is_utc_without_fractions(self):
        self.assertEqual(display_time("2026-11-26T08:43:31.123456+01:00"), "2026-11-26 07:43:31")


if __name__ == "__main__":
    unittest.main()
