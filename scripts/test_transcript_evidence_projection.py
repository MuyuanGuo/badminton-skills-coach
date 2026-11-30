"""Regressions for timestamp-bound transcript evidence limits."""

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch


SKILL_SCRIPTS = Path(__file__).resolve().parents[1] / "skills/liuhui-badminton-coach/scripts"
VIDEO = "bilibili:BV1234567890"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SKILL_SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TranscriptEvidenceProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.search = load("transcript_test_search", "search_knowledge.py")
        cls.review = cls.search._transcript_review

    def setUp(self):
        self.segments = [
            {"start": 0, "end": 1, "timestamp": "00:00-00:01", "text": "跳杀先抬拍"},
            {"start": 1, "end": 2, "timestamp": "00:01-00:02", "text": "错误示范是先落地"},
            {"start": 2, "end": 3, "timestamp": "00:02-00:03", "text": "击球之后才落地"},
        ]
        self.note = {"evidence": [
            {"timestamp": "00:01-00:02", "roles": ["key_evidence"], "text": "错误摘要"},
            {"timestamp": "00:01-00:02", "roles": ["visual_review_evidence"], "text": "独立画面纪录"},
            {"timestamp": "00:02-00:03", "roles": ["action_cues"], "text": "清楚说明"},
        ]}
        self.policy = {VIDEO: {
            "evidence_sha256": self.review.evidence_fingerprint(self.segments, self.note),
            "hold_ranges_seconds": [[1, 2]],
            "cautions": [{"seconds": [1, 3], "kind": "sequence"}],
        }}

    def test_withheld_segment_cannot_join_neighboring_windows(self):
        with patch.object(self.review, "load_review_policy", return_value=self.policy):
            indexes, note, cautions = self.review.filter_evidence(VIDEO, self.segments, self.note)
        windows = self.search.rank_transcript_evidence(
            {"transcript_segments": self.segments}, "跳杀击球落地",
            {"term_weights": {"跳杀": 1, "落地": 1}}, withheld_indexes=indexes,
        )
        self.assertEqual({item["timestamp"] for item in windows}, {"00:00-00:01", "00:02-00:03"})
        self.assertTrue(all("错误" not in item["text"] for item in windows))
        self.assertEqual([item["text"] for item in note["evidence"]], ["独立画面纪录", "清楚说明"])
        after_hold = next(window for window in windows if window["timestamp"] == "00:02-00:03")
        self.assertTrue(self.review.window_cautions(after_hold, cautions))

    def test_changed_bound_text_keeps_only_independent_visual_note(self):
        updated = [{**self.segments[0], "text": "变更后的转写"}, *self.segments[1:]]
        with patch.object(self.review, "load_review_policy", return_value=self.policy):
            indexes, note, cautions = self.review.filter_evidence(VIDEO, updated, self.note)
        self.assertEqual(indexes, (0, 1, 2))
        self.assertEqual([item["text"] for item in note["evidence"]], ["独立画面纪录"])
        self.assertFalse(cautions)

    def test_verified_window_requires_exact_text_time_and_unbroken_clear_scope(self):
        expected = {"source_seconds": [2, 3], "timestamp": "00:02-00:03", "text": self.segments[2]["text"]}
        self.assertEqual(
            self.review.exact_reviewed_windows(self.segments, [expected], (1,)),
            [{"timestamp": expected["timestamp"], "text": expected["text"]}],
        )
        self.assertEqual(self.review.exact_reviewed_windows(self.segments, [expected], (2,)), [])
        self.assertEqual(
            self.review.exact_reviewed_windows(self.segments, [{**expected, "text": "改写不冒充原话"}], ()),
            [],
        )


if __name__ == "__main__":
    unittest.main()
