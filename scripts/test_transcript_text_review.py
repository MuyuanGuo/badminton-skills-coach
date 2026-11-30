"""Focused tests of transcript text coverage and proof boundaries."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from transcript_text_review import (
    build_inventory,
    digest,
    read_one,
    require_review_release,
    verify_review_manifest,
    write_new,
)

BILIBILI = "BV1234567890"
DOUYIN = "1234567890123456789"
QUERY = "什么时候调整握拍？"


class TranscriptTextReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.artifacts = self.root / "data/tmp/test-text-review"
        self.inventory = self.artifacts / "inventory.json"
        self.raw = self.root / f"data/transcripts/bilibili/{BILIBILI}.json"
        self.review = self.artifacts / "reviews/batch.jsonl"
        self.segments = [
            {"start": 0, "end": 1, "text": "击完一拍。"},
            {"start": 1, "end": 2, "text": "下一拍前调整握拍。"},
        ]
        self.put(
            self.root / "data/bilibili_classification_ledger.json",
            {
                "counts": {"required_transcription_policy": 1},
                "videos": [
                    {
                        "video_id": f"bilibili:{BILIBILI}",
                        "transcription_required": True,
                        "title": "换握拍",
                        "url": f"https://www.bilibili.com/video/{BILIBILI}",
                    }
                ],
            },
        )
        self.put(
            self.root / "data/douyin_classification_ledger.json",
            {
                "counts": {"保留：教学": 1},
                "videos": [
                    {
                        "video_id": DOUYIN,
                        "decision": "保留：教学",
                        "title": "动作示范",
                        "url": f"https://www.douyin.com/video/{DOUYIN}",
                    }
                ],
            },
        )
        self.put(
            self.root / "data/review/visual_review_annotations.json",
            {
                "items": [
                    {
                        "video_id": DOUYIN,
                        "review_status": "approved",
                        "review_notes": "已有画面记录。",
                    }
                ]
            },
        )
        self.put(self.raw, {"video_id": BILIBILI, "segments": self.segments})
        self.put(
            self.root / f"data/transcripts/douyin/{DOUYIN}.json",
            {"video_id": DOUYIN, "segments": []},
        )
        value, _ = build_inventory(self.root, None, None)
        write_new(self.root, self.inventory, value)

    def put(self, path: Path, value: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")

    def put_review(self, *, ranges=None, issues=None):
        self.put(
            self.review,
            {
                "video_id": BILIBILI,
                "platform": "bilibili",
                "transcript_sha256": digest(self.raw.read_bytes()),
                "reviewer": "reader",
                "summary": "两段先后说明击球后的握拍调整。",
                "read_ranges": [[1, 2]] if ranges is None else ranges,
                "expected_queries": [
                    {"query": QUERY, "expected_segment_ranges": [[2, 2]]}
                ],
                "issues": [] if issues is None else issues,
            },
        )

    def seal(self, name: str, snapshot: str | None = None) -> Path:
        value = json.loads(self.inventory.read_bytes())
        value["sealed_batches"] = {
            row.name: digest(row.read_bytes())
            for row in (self.artifacts / "reviews").glob("*.jsonl")
        }
        value["sealed_batches"].update(
            (f"retrieval/{row.name}", digest(row.read_bytes()))
            for row in (self.artifacts / "retrieval").glob("*.jsonl")
        )
        if snapshot:
            value["retrieval_snapshot_sha256"] = snapshot
        path = self.artifacts / name
        write_new(self.root, path, value)
        return path

    def put_observation(self, snapshot: str, *, ranked: bool):
        video = f"bilibili:{BILIBILI}"
        data = {
            "query": QUERY,
            "snapshot_sha256": snapshot,
            "candidate_video_ids": [video],
            "ranked_video_ids": [video] if ranked else [],
            "top_k": 1,
            "answer_context_video_ids": [video] if ranked else None,
            "cited_video_ids": [] if ranked else None,
        }
        receipt = self.artifacts / "results" / f"{snapshot}.json"
        self.put(receipt, data)
        self.put(
            self.artifacts / "retrieval" / f"{snapshot}.jsonl",
            {
                **data,
                "platform": "bilibili",
                "video_id": BILIBILI,
                "transcript_sha256": digest(self.raw.read_bytes()),
                "run_receipt": receipt.relative_to(self.root).as_posix(),
                "run_receipt_sha256": digest(receipt.read_bytes()),
            },
        )

    def test_exact_text_and_distinct_visual_coverage(self):
        source, segments = read_one(self.root, self.inventory, "bilibili", BILIBILI)
        self.assertEqual(source["segment_count"], 2)
        self.assertEqual(segments, self.segments)
        report = verify_review_manifest(self.root, self.inventory)
        self.assertEqual(report["missing_review_ids"], [f"bilibili:{BILIBILI}"])
        self.assertEqual(report["verified_visual_only_ids"], [f"douyin:{DOUYIN}"])
        self.assertEqual(report["unavailable_text_ids"], [])
        self.put_review(ranges=[[2, 2]])
        with self.assertRaisesRegex(ValueError, "complete, nonoverlapping read"):
            verify_review_manifest(self.root, self.inventory)
        self.put_review()
        sealed = self.seal("sealed.json")
        self.assertTrue(require_review_release(self.root, sealed)["all_text_read"])
        self.review.write_text(
            self.review.read_text(encoding="utf-8") + "\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "sealed contextual review batches"):
            verify_review_manifest(self.root, sealed)

    def test_drift_and_symlink_fail_closed(self):
        self.put(self.raw, {"video_id": BILIBILI, "segments": self.segments[:1]})
        with self.assertRaisesRegex(ValueError, "transcript bytes"):
            verify_review_manifest(self.root, self.inventory)
        path = self.raw.rename(self.raw.with_suffix(".moved"))
        self.raw.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            read_one(self.root, self.inventory, "bilibili", BILIBILI)

    def test_candidate_rank_context_and_citation_are_separate(self):
        self.put_review()
        self.put_observation("1" * 64, ranked=False)
        old = self.seal("old.json", "1" * 64)
        report = verify_review_manifest(self.root, old)
        self.assertEqual(report["retrieval"]["candidate_hits"], 1)
        self.assertEqual(report["retrieval"]["top_k_hits"], 0)
        with self.assertRaisesRegex(ValueError, "1 retrieval blockers"):
            require_review_release(self.root, old)
        untested = self.seal("untested.json", "2" * 64)
        with self.assertRaisesRegex(ValueError, "1 retrieval blockers"):
            require_review_release(self.root, untested)
        self.put_observation("2" * 64, ranked=True)
        passed = self.seal("passed.json", "2" * 64)
        report = require_review_release(self.root, passed)
        self.assertEqual(report["retrieval"]["top_k_hits"], 1)
        self.assertEqual(report["retrieval"]["selected_into_answer_context"], 1)
        self.assertEqual(report["retrieval"]["citations_observed"], 0)

    def test_text_only_confirmation_is_independent_of_full_read(self):
        issue = {
            "segment_start": 1,
            "segment_end": 2,
            "kind": "term",
            "note": "术语有两个读法。",
            "answer_impact": "blocking",
            "needs_human": True,
        }
        self.put_review(issues=[issue])
        sealed = self.seal("pending.json")
        report = verify_review_manifest(self.root, sealed)
        self.assertTrue(report["all_text_read"])
        self.assertFalse(report["eligible_for_release"])
        issue["editorial_confirmation"] = {
            "reviewer": "human-reader",
            "confirmed_at": "2026-11-29T17:00:00-05:00",
            "basis": "transcript_text",
            "resolution": "answer_unaffected",
            "note": "后一段重述使本问题的两个读法有同一结论。",
        }
        self.put_review(issues=[issue])
        confirmed = self.seal("confirmed.json")
        self.assertTrue(
            require_review_release(self.root, confirmed)["eligible_for_release"]
        )


if __name__ == "__main__":
    unittest.main()
