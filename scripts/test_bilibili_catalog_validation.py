import copy
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from bilibili_catalog_validation import validate_archived_plan, validate_current_catalog
from bilibili_pipeline import classify_video, load_rules, normalize_video
from build_bilibili_transcription_plan import stable_payload_sha256


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data/snapshots/bilibili_profile_full_archive.json"
NEW_BVID = "BV9999999999"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class BilibiliCatalogValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = load(ROOT / "config/bilibili_source.json")
        cls.rules = load_rules()
        cls.plan = load(ROOT / "data/processing/bilibili_transcription_plan.json")
        cls.baseline = validate_archived_plan(cls.plan, ARCHIVE, cls.source)
        cls.index = load(ROOT / "data/bilibili_video_index.json")
        cls.ledger = load(ROOT / "data/bilibili_classification_ledger.json")
        cls.review = load(ROOT / "data/processing/bilibili_origin_review_queue.json")

    def catalog_with_increment(self):
        index = {**self.index, "videos": list(self.index["videos"])}
        ledger = {**self.ledger, "videos": list(self.ledger["videos"])}
        profile_id = self.source["profile_id"]
        group = self.rules["collection_policy"]["required_transcription"][0]
        video = normalize_video({
            "bvid": NEW_BVID,
            "title": "新发布的教学视频",
            "uploader_profile_id": profile_id,
            "collection_memberships": [{
                "name": group["name"],
                "url": f"https://space.bilibili.com/{profile_id}/lists/{group['list_id']}",
            }],
        })
        classified = classify_video(video, self.rules)
        classified["origin_verification"] = {
            "status": "verified_collection_policy",
            "methods": ["verified_uploader_profile", "user_confirmed_collection_policy"],
            "verified_at": "2026-11-29T20:00:00+00:00",
            "signals": {
                "video_id_matches": True,
                "uploader_profile_matches": True,
                "canonical_url_matches": True,
                "duration_valid": True,
            },
        }
        classified["knowledge_admission_eligible"] = True
        index["videos"].append(video)
        ledger["videos"].append(classified)
        ledger["counts"] = Counter(row["decision"] for row in ledger["videos"])
        return index, ledger

    def validate_catalog(self, index, ledger, review=None):
        return validate_current_catalog(
            index,
            ledger,
            self.review if review is None else review,
            rules=self.rules,
            source=self.source,
            archived_plan=self.baseline,
        )

    def test_a_verified_increment_enters_the_release_set_without_rewriting_the_plan(self):
        index, ledger = self.catalog_with_increment()
        previous = self.validate_catalog(self.index, self.ledger)
        self.assertEqual(self.validate_catalog(index, ledger), previous | {NEW_BVID})
        self.assertNotIn(NEW_BVID, self.plan["required_bvids"])

    def test_frozen_plan_cannot_be_replaced_with_a_rehashed_plan(self):
        plan = copy.deepcopy(self.plan)
        plan.pop("plan_id")
        plan["baseline_completed_bvids"].pop()
        plan["plan_id"] = stable_payload_sha256(plan)
        with self.assertRaisesRegex(ValueError, "fingerprint changed"):
            validate_archived_plan(plan, ARCHIVE, self.source)

    def test_frozen_full_archive_is_checked_against_actual_bytes(self):
        payload = load(ARCHIVE)
        payload["generated_at"] = self.plan["archive"]["generated_at"]
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.json"
            archive.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "frozen full archive differs"):
                validate_archived_plan(self.plan, archive, self.source)

    def test_later_full_archive_must_still_pass_page_coverage_check(self):
        payload = load(ARCHIVE)
        payload["generated_at"] = "2026-11-29T20:00:00Z"
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.json"
            archive.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(validate_archived_plan(self.plan, archive, self.source), self.baseline)
            payload["profile_pages"][0]["sorted_bvid_sha256"] = "0" * 64
            archive.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "content hash"):
                validate_archived_plan(self.plan, archive, self.source)

    def test_catalog_rejects_a_missing_frozen_video_even_if_both_files_agree(self):
        index, ledger = self.catalog_with_increment()
        missing = self.plan["excluded_bvids"][0]
        index["videos"] = [row for row in index["videos"] if row["bvid"] != missing]
        ledger["videos"] = [row for row in ledger["videos"] if row["bvid"] != missing]
        ledger["counts"] = Counter(row["decision"] for row in ledger["videos"])
        with self.assertRaisesRegex(ValueError, "missing records from a complete archive"):
            self.validate_catalog(index, ledger)

    def test_catalog_rejects_duplicate_records(self):
        index, ledger = self.catalog_with_increment()
        ledger["videos"].append(ledger["videos"][-1])
        with self.assertRaisesRegex(ValueError, "classification ledger repeats"):
            self.validate_catalog(index, ledger)

    def test_catalog_rejects_a_required_increment_without_verified_origin(self):
        index, ledger = self.catalog_with_increment()
        item = ledger["videos"][-1]
        item.pop("origin_verification")
        with self.assertRaisesRegex(ValueError, "admission differs"):
            self.validate_catalog(index, ledger)
        item["knowledge_admission_eligible"] = False
        with self.assertRaisesRegex(ValueError, "no verified origin"):
            self.validate_catalog(index, ledger)

    def test_catalog_rejects_an_increment_that_forges_a_collection_policy(self):
        index, ledger = self.catalog_with_increment()
        index["videos"][-1]["collection_memberships"] = []
        with self.assertRaisesRegex(ValueError, "does not match the current source policy"):
            self.validate_catalog(index, ledger)

    def test_optional_review_candidates_must_stay_out_of_release_and_in_review_queue(self):
        cases = {
            "反手高远球提高稳定性的技巧": "review_pending",
            "刘辉教练教你反手万能握拍": "candidate_liuhui_teaching",
        }
        previous = self.validate_catalog(self.index, self.ledger)
        for title, decision in cases.items():
            with self.subTest(decision=decision):
                index, ledger = self.catalog_with_increment()
                video = normalize_video({
                    "bvid": NEW_BVID,
                    "title": title,
                    "uploader_profile_id": self.source["profile_id"],
                })
                classified = classify_video(video, self.rules)
                self.assertEqual(classified["decision"], decision)
                index["videos"][-1] = video
                ledger["videos"][-1] = classified
                ledger["counts"] = Counter(row["decision"] for row in ledger["videos"])
                review = {**self.review, "items": [*self.review["items"], classified]}
                self.assertEqual(self.validate_catalog(index, ledger, review), previous)
                with self.assertRaisesRegex(ValueError, "review queue does not match"):
                    self.validate_catalog(index, ledger)
