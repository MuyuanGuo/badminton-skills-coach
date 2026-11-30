import contextlib
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import build_bilibili_incremental as incremental
import build_bilibili_knowledge as bilibili
import build_douyin_knowledge as douyin
import run_full_update_pipeline as pipeline


OLD = "BV1ABCDEFG01"
NEW = "BV1ABCDEFG02"
SHA = "a" * 64


def evidence(bvid):
    return {
        "video_id": f"bilibili:{bvid}",
        "evidence_id": f"bilibili:{bvid}",
        "source_video_id": bvid,
        "source_type": "bilibili_video",
        "processing_status": "ready",
        "answer_eligibility": "primary",
        "runtime_evidence_mode": "full_transcript",
        "transcript_segments": [],
        "quality": {"transcript": {"integrity": {"transcript_sha256": SHA}}},
    }


def ledger_row(bvid):
    return {
        "bvid": bvid,
        "decision": "required_transcription_policy",
        "last_seen_at": "base",
    }


def queue_row(bvid):
    return {
        "video_id": bvid,
        "evidence_id": f"bilibili:{bvid}",
        "status": "transcribed",
        "transcript_source_sha256": SHA,
        "transcript_source_bytes": 10,
    }


class BilibiliIncrementalTests(unittest.TestCase):
    def setUp(self):
        old = evidence(OLD)
        self.inputs = {
            "baseline": (
                {
                    "build_id": SHA,
                    "corpus": {"source_hashes": {incremental.KNOWLEDGE: SHA}},
                },
                {"videos": [old]},
                {"items": [queue_row(OLD)]},
                {"videos": [ledger_row(OLD)]},
            ),
            "queue": {
                "items": [queue_row(OLD), queue_row(NEW)],
                "counts": {"transcribed": 2},
            },
            "ledger": {
                "videos": [
                    {**ledger_row(OLD), "last_seen_at": "current"},
                    ledger_row(NEW),
                ]
            },
            "existing": {"videos": [copy.deepcopy(old)]},
            "transcripts": {},
            "rules": {"version": 12},
            "douyin": {"videos": []},
            "review_fingerprint": SHA,
            "reviewed_transcripts": {NEW: SHA},
        }

    def test_reuses_signed_records_and_only_builds_reviewed_delta(self):
        with (
            mock.patch.object(incremental, "BASELINE_RECORD_COUNT", 1),
            mock.patch.object(
                incremental, "may_enter_knowledge_base", return_value=True
            ),
            mock.patch.object(
                incremental, "build_queue_records", return_value=[evidence(NEW)]
            ) as build,
            mock.patch.object(
                incremental, "migrate_record", side_effect=lambda row, _rules: row
            ),
        ):
            output = incremental.build_incremental_knowledge(**self.inputs)
            local = incremental.build_incremental_knowledge(
                **self.inputs, local_candidate=True
            )

        self.assertEqual(output["videos"], [evidence(OLD), evidence(NEW)])
        self.assertEqual(output["knowledge_counts"]["videos"], 2)
        self.assertEqual(output["bilibili_build"]["raw_verified_bvids"], [NEW])
        self.assertEqual(output["bilibili_build"]["historical_records_reused"], 1)
        self.assertEqual(output["bilibili_build"]["review_fingerprint"], SHA)
        self.assertNotIn("local_candidate", output["bilibili_build"])
        self.assertEqual(
            local["bilibili_build"],
            {**output["bilibili_build"], "local_candidate": True},
        )
        self.assertEqual(local["videos"], output["videos"])
        self.assertEqual(build.call_args.args[0], {"items": [queue_row(NEW)]})
        self.assertEqual(build.call_args.kwargs["reviewed_transcripts"], {NEW: SHA})

    def test_rejects_origin_only_review_and_historical_changes(self):
        with (
            mock.patch.object(incremental, "BASELINE_RECORD_COUNT", 1),
            mock.patch.object(
                incremental, "may_enter_knowledge_base", return_value=True
            ),
        ):
            args = {**self.inputs, "reviewed_transcripts": {}}
            with self.assertRaisesRegex(ValueError, "not reviewed as native ASR"):
                incremental.build_incremental_knowledge(**args)

            self.inputs["queue"]["items"][0]["transcript_source_sha256"] = "b" * 64
            with self.assertRaisesRegex(
                ValueError, "Historical Bilibili record .* changed"
            ):
                incremental.build_incremental_knowledge(**self.inputs)

    def test_does_not_pair_reviewed_historical_revision_with_old_knowledge(self):
        self.inputs["reviewed_transcripts"][OLD] = SHA
        self.inputs["transcripts"][OLD] = [Path("old.json")]
        with (
            mock.patch.object(incremental, "BASELINE_RECORD_COUNT", 1),
            mock.patch.object(
                incremental, "load_valid_queue_transcript", return_value={}
            ),
            mock.patch.object(
                incremental,
                "transcript_integrity",
                return_value={"transcript_sha256": "b" * 64},
            ),
        ):
            with self.assertRaisesRegex(
                ValueError, "Reviewed historical Bilibili transcript changed"
            ):
                incremental.build_incremental_knowledge(**self.inputs)

    def test_native_byte_binding_before_building_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "transcript.json"
            path.write_bytes(b"{}")
            with self.assertRaisesRegex(
                ValueError, "Bilibili transcript differs from the reviewed bytes"
            ):
                bilibili.load_valid_queue_transcript(
                    queue_row(NEW), path, reviewed_sha256=SHA
                )
            item = {
                "video_id": "123",
                "status": "transcribed",
                "classification_decision": "保留：教学",
            }
            with self.assertRaisesRegex(
                ValueError, "Douyin transcript differs from the reviewed bytes"
            ):
                douyin.build_knowledge(
                    {"items": [item]},
                    {"videos": []},
                    {},
                    {"123": path},
                    {},
                    reviewed_transcripts={"123": SHA},
                )

    def test_baseline_rejects_tampered_manifest_bytes(self):
        with mock.patch.object(
            incremental.subprocess, "check_output", return_value=b"{}"
        ):
            with self.assertRaisesRegex(ValueError, "baseline hash mismatch"):
                incremental.load_baseline(Path("."))

    def test_unreviewed_incremental_stops_before_building(self):
        with (
            mock.patch.object(pipeline, "impact_snapshot"),
            mock.patch.object(
                pipeline,
                "artifact_rollback_guard",
                return_value=contextlib.nullcontext(),
            ),
            mock.patch.object(
                pipeline,
                "verify_incremental_review",
                side_effect=ValueError("review incomplete"),
            ),
            mock.patch.object(
                pipeline, "build_reviewed_incremental_knowledge"
            ) as build,
            mock.patch.object(pipeline, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "review incomplete"):
                pipeline.rebuild_and_validate(
                    bilibili_incremental_review=Path("review.json")
                )
        build.assert_not_called()
        run.assert_not_called()

    def test_incremental_keeps_full_retrieval_rebuild(self):
        incremental_scripts = [
            command[1] for command in pipeline.build_commands(incremental_bilibili=True)
        ]
        full_scripts = [command[1] for command in pipeline.build_commands()]
        self.assertNotIn("scripts/build_bilibili_knowledge.py", incremental_scripts)
        self.assertEqual(full_scripts[0], "scripts/build_bilibili_knowledge.py")
        self.assertEqual(incremental_scripts, full_scripts[4:])
        self.assertIn("scripts/build_retrieval_index.py", incremental_scripts)
        self.assertIn("scripts/build_runtime_store.py", incremental_scripts)

    def test_local_candidate_cannot_issue_a_formal_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "data/knowledge/build_manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps({"build_id": SHA, "bilibili_build": {"local_candidate": True}}),
                encoding="utf-8",
            )
            receipt = root / "receipt.json"
            with (
                mock.patch.object(pipeline, "ROOT", root),
                mock.patch.object(pipeline, "validate_bilibili_release_completeness"),
                self.assertRaisesRegex(ValueError, "local candidate build"),
            ):
                pipeline.write_validation_receipt(receipt)
            self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
