#!/usr/bin/env python3
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_v3_evidence_core import (
    append_current,
    published_claim,
    verified_event,
    verified_transcript,
)
from v3.canonical import sha256_text
from v3.audit import audit_public_v3_tree, audit_shadow_artifacts
from v3.build import build_shadow_artifacts
from v3.canonical import read_json
from v3.ledger import ReviewLedger, dependency_for
from v3.publication import (
    assert_no_private_leaks,
    empty_publication,
    export_publication,
    finalize_publication,
    validate_publication,
    write_publication,
)
from v3.runtime import (
    RETRIEVAL_RULE_VERSION,
    build_runtime,
    runtime_metadata,
    shadow_answer_packet,
)
from v3.transcript import evidence_window


ROOT = Path(__file__).resolve().parents[1]


class PublicationContractTests(unittest.TestCase):
    def test_empty_publication_builds_an_empty_readonly_shadow_runtime(self):
        publication = empty_publication()
        self.assertEqual(
            validate_publication(publication),
            {"sources": 0, "events": 0, "claims": 0},
        )
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "shadow.sqlite3"
            manifest = build_runtime(publication, store)
            self.assertEqual(manifest["row_counts"]["claims"], 0)
            packet = shadow_answer_packet(store, "正手后场")
            self.assertEqual(packet["claims"], [])
            self.assertTrue(packet["evidence_gap"])
            self.assertEqual(
                packet["retrieval_rule_version"], RETRIEVAL_RULE_VERSION
            )
            readonly = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    readonly.execute("DELETE FROM metadata")
            finally:
                readonly.close()

    def test_checked_in_artifacts_match_the_deterministic_builder(self):
        checked_in = read_json(ROOT / "data/v3/publication.json")
        report = validate_publication(checked_in)
        self.assertGreaterEqual(report["claims"], 1)
        for evidence_unit in checked_in["teaching_events"]:
            self.assertTrue(evidence_unit["evidence_ranges"])
            for evidence_range in evidence_unit["evidence_ranges"]:
                self.assertEqual(
                    set(evidence_range),
                    {"range_id", "start_ms", "end_ms", "evidence_text"},
                )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = build_shadow_artifacts(
                ROOT / "data/v3/publication.json",
                root / "shadow.sqlite3",
                root / "manifest.json",
            )
            self.assertEqual(manifest, read_json(ROOT / "data/v3/build-manifest.json"))
            audit = audit_shadow_artifacts(
                ROOT / "data/v3/publication.json",
                root / "manifest.json",
                root / "shadow.sqlite3",
            )
            self.assertEqual(audit["runtime"], "valid")
        self.assertEqual(audit_public_v3_tree(ROOT)["private_leaks"], 0)

    def test_first_approved_claim_handles_a_paraphrased_user_query(self):
        publication = read_json(ROOT / "data/v3/publication.json")
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "shadow.sqlite3"
            build_runtime(publication, store)
            packet = shadow_answer_packet(
                store,
                "正手后场被动球时，为什么球拍追着球走，来不及架拍和发力？",
            )
        self.assertEqual(
            packet["claims"][0]["claim_id"],
            "claim_86db9db46f65ac031864654d",
        )
        self.assertEqual(packet["claims"][0]["evidence_labels"], ["V1"])
        self.assertEqual(packet["evidence"][0]["label"], "V1")
        self.assertEqual(packet["evidence_gap"], "")

    def test_explicit_hand_side_excludes_only_the_opposite_side(self):
        publication = read_json(ROOT / "data/v3/publication.json")
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "shadow.sqlite3"
            build_runtime(publication, store)
            backhand = shadow_answer_packet(
                store,
                "反手后场被动球为什么来不及架拍和发力？",
            )
            forehand = shadow_answer_packet(
                store,
                "正手后场被动球为什么动作不走，发力太早？",
            )
            mixed = shadow_answer_packet(
                store,
                "正反手后场被动球的架拍和发力分别要注意什么？",
            )
            unspecified = shadow_answer_packet(
                store,
                "后场被动球的架拍和发力问题",
            )

        self.assertEqual(
            [claim["claim_id"] for claim in backhand["claims"]],
            ["claim_78bcfcdbb4600f3b7d75a774"],
        )
        self.assertEqual(
            [claim["claim_id"] for claim in forehand["claims"]],
            ["claim_86db9db46f65ac031864654d"],
        )
        self.assertEqual(
            {claim["claim_id"] for claim in mixed["claims"]},
            {
                "claim_78bcfcdbb4600f3b7d75a774",
                "claim_86db9db46f65ac031864654d",
            },
        )
        self.assertEqual(
            {claim["claim_id"] for claim in unspecified["claims"]},
            {
                "claim_78bcfcdbb4600f3b7d75a774",
                "claim_86db9db46f65ac031864654d",
            },
        )

    def test_explicit_court_area_excludes_only_the_opposite_area(self):
        publication = read_json(ROOT / "data/v3/publication.json")
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "shadow.sqlite3"
            build_runtime(publication, store)
            frontcourt = shadow_answer_packet(
                store,
                "左脚启动并注意左手摆放，正手网前短距离长距离步法",
            )
            rearcourt = shadow_answer_packet(
                store,
                "向前蹬以后怎么做正手后场被动架拍",
            )
            mixed = shadow_answer_packet(
                store,
                "正手前后场：正手网前短距离长距离步法和正手后场被动架拍",
            )

        self.assertEqual(
            [claim["claim_id"] for claim in frontcourt["claims"]],
            ["claim_3ab3616d5f7e2e1c997a0a54"],
        )
        self.assertEqual(
            [claim["claim_id"] for claim in rearcourt["claims"]],
            ["claim_86db9db46f65ac031864654d"],
        )
        self.assertEqual(
            {claim["claim_id"] for claim in mixed["claims"]},
            {
                "claim_3ab3616d5f7e2e1c997a0a54",
                "claim_86db9db46f65ac031864654d",
            },
        )

    def test_explicit_play_mode_excludes_only_the_opposite_mode(self):
        publication = read_json(ROOT / "data/v3/publication.json")
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory) / "shadow.sqlite3"
            build_runtime(publication, store)
            attack = shadow_answer_packet(
                store,
                "右手头顶突击架拍太低，杀球落点偏长怎么办？",
            )
            passive = shadow_answer_packet(
                store,
                "后场被动球来不及架拍和发力怎么办？",
            )
            mixed = shadow_answer_packet(
                store,
                "后场突击和被动球的架拍分别要注意什么？",
            )

        attack_ids = {claim["claim_id"] for claim in attack["claims"]}
        passive_ids = {claim["claim_id"] for claim in passive["claims"]}
        mixed_ids = {claim["claim_id"] for claim in mixed["claims"]}
        self.assertIn("claim_e21c34d827bd54886c4b6fdb", attack_ids)
        self.assertNotIn("claim_e21c34d827bd54886c4b6fdb", passive_ids)
        self.assertIn("claim_e21c34d827bd54886c4b6fdb", mixed_ids)
        self.assertTrue(
            {
                "claim_78bcfcdbb4600f3b7d75a774",
                "claim_86db9db46f65ac031864654d",
            }
            & passive_ids
        )
        self.assertTrue(
            {
                "claim_78bcfcdbb4600f3b7d75a774",
                "claim_86db9db46f65ac031864654d",
            }
            & mixed_ids
        )


class SanitizedPublicationTests(unittest.TestCase):
    def build_fixture_publication(self, ledger):
        candidate, compiled, transcript_head = verified_transcript(ledger)
        event_head = verified_event(ledger, candidate, compiled, transcript_head)
        published_claim(ledger, event_head)
        return export_publication(ledger)

    def test_export_is_deterministic_minimal_and_queryable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ReviewLedger(root / "ledger.sqlite3") as ledger:
                publication = self.build_fixture_publication(ledger)
                self.assertEqual(publication, export_publication(ledger))
            report = validate_publication(publication)
            self.assertEqual(report, {"sources": 1, "events": 1, "claims": 1})
            serialized = json.dumps(publication, ensure_ascii=False)
            self.assertNotIn("人工核对后的第一句话 第二句话", serialized)
            self.assertNotIn("fixture-reviewer", serialized)
            self.assertNotIn("raw_asr_sha256", serialized)
            first_store = root / "shadow-a.sqlite3"
            second_store = root / "shadow-b.sqlite3"
            first = build_runtime(publication, first_store)
            second = build_runtime(publication, second_store)
            self.assertEqual(
                first["runtime_fingerprint"], second["runtime_fingerprint"]
            )
            self.assertEqual(
                runtime_metadata(first_store)["runtime_fingerprint"],
                first["runtime_fingerprint"],
            )
            self.assertEqual(
                runtime_metadata(first_store)["retrieval_rule_version"],
                RETRIEVAL_RULE_VERSION,
            )
            packet = shadow_answer_packet(first_store, "fixture-only")
            self.assertEqual(packet["runtime_version"], "v3-shadow")
            self.assertEqual(packet["claims"][0]["claim_id"], "claim_fixture_1")
            self.assertEqual(packet["claims"][0]["evidence_labels"], ["V1"])
            self.assertEqual(packet["evidence"][0]["label"], "V1")

            paraphrase = shadow_answer_packet(
                first_store,
                "我遇到合成症状但不知道怎么办",
            )
            self.assertEqual(paraphrase["claims"][0]["claim_id"], "claim_fixture_1")

            unrelated = shadow_answer_packet(first_store, "双打发球站位怎么选")
            self.assertEqual(unrelated["claims"], [])
            self.assertTrue(unrelated["evidence_gap"])

    def test_explicit_racket_handedness_excludes_only_the_opposite_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ReviewLedger(root / "ledger.sqlite3") as ledger:
                publication = self.build_fixture_publication(ledger)

            body = copy.deepcopy(publication)
            body.pop("publication_id")
            body.pop("publication_fingerprint")
            body["semantic_claims"][0]["applicability"] = [
                "右手持拍者从准备位向正手网前移动"
            ]
            right_handed_publication = finalize_publication(body)
            right_handed_store = root / "right-handed.sqlite3"
            build_runtime(right_handed_publication, right_handed_store)

            right_handed = shadow_answer_packet(
                right_handed_store, "右手持拍 fixture-only"
            )
            left_handed = shadow_answer_packet(
                right_handed_store, "左手持拍 fixture-only"
            )
            mixed = shadow_answer_packet(
                right_handed_store, "左右手持拍 fixture-only"
            )
            unspecified = shadow_answer_packet(
                right_handed_store, "fixture-only"
            )
            action_side_only = shadow_answer_packet(
                right_handed_store, "左脚启动并注意左手摆放 fixture-only"
            )

            self.assertEqual(
                [claim["claim_id"] for claim in right_handed["claims"]],
                ["claim_fixture_1"],
            )
            self.assertEqual(left_handed["claims"], [])
            self.assertTrue(left_handed["evidence_gap"])
            for packet in (mixed, unspecified, action_side_only):
                self.assertEqual(
                    [claim["claim_id"] for claim in packet["claims"]],
                    ["claim_fixture_1"],
                )

            left_body = copy.deepcopy(body)
            left_body["semantic_claims"][0]["applicability"] = [
                "左手握拍者从准备位向正手网前移动"
            ]
            left_handed_publication = finalize_publication(left_body)
            left_handed_store = root / "left-handed.sqlite3"
            build_runtime(left_handed_publication, left_handed_store)
            opposite = shadow_answer_packet(
                left_handed_store, "右手握拍 fixture-only"
            )
            self.assertEqual(opposite["claims"], [])
            self.assertTrue(opposite["evidence_gap"])

    def test_approved_projection_exports_one_unit_with_disjoint_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ReviewLedger(root / "ledger.sqlite3") as ledger:
                candidate, compiled, transcript_head = verified_transcript(ledger)
                formal = compiled["formal_projection"]
                selected = formal["segments"][:2]
                event_content = {
                    "source_id": candidate["source"]["source_id"],
                    "source": candidate["source"],
                    "start_ms": selected[0]["start_ms"],
                    "end_ms": selected[-1]["end_ms"],
                    "modality": "language",
                    "evidence_boundary": "两个不连续片段仅用于投影测试",
                    "formal_projection_sha256": formal["formal_projection_sha256"],
                    "evidence_window": evidence_window(
                        formal,
                        [segment["segment_id"] for segment in selected],
                    ),
                    "viewing_value": "验证多片段不会伪装成连续窗口",
                    "watch_focus": "分别核对两个公开证据范围",
                }
                event_payload = {
                    "content": event_content,
                    "dependencies": [dependency_for(transcript_head)],
                }
                append_current(
                    ledger,
                    "teaching_event",
                    "event_fixture_1",
                    "create_draft",
                    event_payload,
                    "system:fixture-candidate",
                    False,
                )
                append_current(
                    ledger,
                    "teaching_event",
                    "event_fixture_1",
                    "source_verify",
                    event_payload,
                )
                event_head = ledger.head("teaching_event", "event_fixture_1")
                assert event_head is not None
                published_claim(ledger, event_head)
                projection_payload = {
                    "content": {
                        "teaching_event_id": "event_fixture_1",
                        "clips": [
                            {
                                "start_ms": segment["start_ms"],
                                "end_ms": segment["end_ms"],
                                "segment_ids": [segment["segment_id"]],
                            }
                            for segment in selected
                        ],
                        "evidence_boundary": "两个片段分别公开，不补齐中间内容",
                        "visual_observation": "",
                        "viewing_value": "核对两个独立来源事实",
                        "watch_focus": "逐段查看，不把时间间隔当作连续口播",
                    },
                    "dependencies": [dependency_for(event_head)],
                }
                append_current(
                    ledger,
                    "publication_projection",
                    "projection_fixture_1",
                    "create_draft",
                    projection_payload,
                    "system:projection-builder",
                    False,
                )
                append_current(
                    ledger,
                    "publication_projection",
                    "projection_fixture_1",
                    "approve",
                    projection_payload,
                )
                publication = export_publication(ledger)

            event = publication["teaching_events"][0]
            self.assertEqual(len(event["evidence_ranges"]), 2)
            self.assertEqual(
                [item["start_ms"] for item in event["evidence_ranges"]],
                [segment["start_ms"] for segment in selected],
            )
            serialized = json.dumps(publication, ensure_ascii=False)
            self.assertNotIn("segment_ids", serialized)
            self.assertNotIn("人工补录漏句", serialized)
            store = root / "shadow.sqlite3"
            build_runtime(publication, store)
            packet = shadow_answer_packet(store, "fixture-only")
            self.assertEqual(len(packet["evidence"]), 1)
            self.assertEqual(len(packet["evidence"][0]["evidence_ranges"]), 2)

    def test_multirange_unit_keeps_visual_observation_only_at_unit_level(self):
        publication = read_json(ROOT / "data/v3/publication.json")
        event = next(
            item
            for item in publication["teaching_events"]
            if item["teaching_event_id"] == "event_cae9b9dc1ddd91cb06e2bdab"
        )

        self.assertEqual(len(event["evidence_ranges"]), 2)
        self.assertIn("00:34–01:18", event["visual_observation"])
        self.assertTrue(
            all(
                "visual_observation" not in evidence_range
                and "modality" not in evidence_range
                for evidence_range in event["evidence_ranges"]
            )
        )

    def test_approved_projection_is_validated_and_written_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "publication.json"
            with ReviewLedger(root / "ledger.sqlite3") as ledger:
                expected = self.build_fixture_publication(ledger)
                report = write_publication(ledger, output)
            self.assertEqual(read_json(output), expected)
            self.assertEqual(report["claims"], 1)
            self.assertEqual(report["events"], 1)
            self.assertEqual(report["sources"], 1)
            self.assertEqual(
                report["publication_fingerprint"],
                expected["publication_fingerprint"],
            )

    def test_tampered_or_private_publication_fails_closed(self):
        publication = empty_publication()
        tampered = copy.deepcopy(publication)
        tampered["scope"]["topics"] = ["changed-after-fingerprint"]
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            validate_publication(tampered)
        with self.assertRaisesRegex(ValueError, "private data leak"):
            assert_no_private_leaks({"media_path": "/Users/example/private.mp4"})

    def test_source_change_removes_stale_claim_from_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            with ReviewLedger(Path(directory) / "ledger.sqlite3") as ledger:
                publication = self.build_fixture_publication(ledger)
                self.assertEqual(len(publication["semantic_claims"]), 1)
                transcript_head = ledger.heads("transcript")[0]
                append_current(
                    ledger,
                    "transcript",
                    transcript_head["entity_id"],
                    "invalidate",
                    {
                        "content": {
                            "reason": "source bytes changed",
                            "replacement_media_sha256": sha256_text("replacement"),
                        },
                        "dependencies": [],
                    },
                    "system:source-watcher",
                    False,
                )
                ledger.propagate_stale("upstream transcript changed")
                after = export_publication(ledger)
                self.assertEqual(after["semantic_claims"], [])
                self.assertEqual(after["teaching_events"], [])
                self.assertEqual(after["sources"], [])


if __name__ == "__main__":
    unittest.main()
