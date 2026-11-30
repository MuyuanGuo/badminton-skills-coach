#!/usr/bin/env python3
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "evaluate_diagnostic_answer_contract.py"


def load_module():
    spec = importlib.util.spec_from_file_location(
        "diagnostic_answer_contract_test", MODULE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DiagnosticAnswerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_module()
        cls.runtime = cls.module.load_runtime()
        cls.source_case = cls.module.load_json(cls.module.CASES_PATH)["cases"][0]
        cls.source_context = cls.runtime.prepare_answer_context(
            cls.source_case["query"], local_personalization=False
        )

    def test_user_hypothesis_is_not_promoted_to_fact(self):
        self.assertEqual(
            self.module.case_mismatches(
                self.source_context,
                self.source_case["expected"],
            ),
            [],
        )

    def test_false_either_or_keeps_both_supported_branches(self):
        runtime = self.module.load_runtime()
        context = runtime.prepare_answer_context(
            "双打接杀挡网总冒高，是拍面还是击球点问题？",
            local_personalization=False,
        )
        hypotheses = self.module.hypothesis_by_text(context)
        self.assertEqual(hypotheses["拍面"]["status"], "conditional")
        self.assertEqual(hypotheses["击球点"]["status"], "conditional")
        self.assertEqual(
            hypotheses["拍面"]["eligible_video_labels"],
            hypotheses["击球点"]["eligible_video_labels"],
        )
        self.assertFalse(
            any(
                claim["kind"] == "question_unit"
                for claim in context["claim_evidence_map"]
            )
        )

    def test_exact_reviewed_comparison_preserves_both_hypotheses(self):
        runtime = self.module.load_runtime()
        search = runtime.load_search_module()
        query = "反手被动高远球老打不正，是拍面太开还是击球点太后？"
        plan = search.plan_query(query)
        interpretation = {
            "intent_frame": plan["retrieval_guidance"]["intent_frame"],
            "strategy": plan["retrieval_guidance"]["strategy"],
            "query_units": [query],
            "constraints": {},
        }
        window = {
            "timestamp": "01:32-01:41",
            "text": "可以先检查拍面，再核对击球点",
            "source_seconds": [92.38, 101.1],
        }
        video = {
            "evidence_id": "bilibili:BV19GmKBsEJ8",
            "label": "V1",
            "claim_scope_policy": "exact_question_scope",
            "verified_transcript_windows": [
                {"timestamp": window["timestamp"], "text": window["text"]}
            ],
        }
        atom = {
            "evidence_id": video["evidence_id"],
            "claim_kind": "question_unit",
            "canonical_claim": query,
            "suppress_inferred_diagnostics": True,
            "scope": {},
            "evidence_windows": [window],
        }
        verified = {video["evidence_id"]: [atom]}
        covered_atoms = runtime.covered_reviewed_question_atoms(
            [query, "是拍面太开还是击球点太后？"], verified, [video]
        )
        self.assertEqual(covered_atoms, {query: [atom]})
        self.assertEqual(
            runtime.covered_reviewed_question_atoms(
                [query], verified, [{**video, "verified_transcript_windows": []}]
            ),
            {},
        )
        context = runtime.build_diagnostic_contract(
            search,
            query,
            plan,
            interpretation,
            {"type": "none"},
            [],
            runtime.load_diagnostic_rules(),
            reviewed_question_atoms=covered_atoms,
        )
        runtime.authorize_reviewed_atom_evidence(
            context, [video], [atom], interpretation, query, query
        )
        question_claim = next(
            claim for claim in context["claim_evidence_map"]
            if claim["kind"] == "question_unit"
        )
        self.assertEqual(question_claim["text"], query)
        self.assertEqual(question_claim["status"], "conditional")
        self.assertEqual(question_claim["evidence"][0]["claim_windows"], [window])
        self.assertEqual(
            {
                item["text"]: item["status"]
                for item in context["diagnostic_model"]["user_hypotheses"]
            },
            {"拍面太开": "unverified", "击球点太后": "unverified"},
        )
        self.assertTrue(
            context["clarification_decision"]["can_provide_useful_answer_now"]
        )

    def test_opted_in_exact_question_omits_inferred_branches(self):
        runtime = self.module.load_runtime()
        search = runtime.load_search_module()
        query = "高远球为什么不该刻意转出内旋，大臂带小臂是什么先后？"
        plan = search.plan_query(query)
        interpretation = {
            "intent_frame": plan["retrieval_guidance"]["intent_frame"],
            "strategy": plan["retrieval_guidance"]["strategy"],
            "query_units": [query],
            "constraints": {"shot_family": ["clear"]},
        }
        diagnostic = runtime._diagnostic_contract
        for opted_in in (False, True):
            with self.subTest(opted_in=opted_in), patch.object(
                diagnostic, "material_diagnostic_branches", return_value=[]
            ) as infer_branches:
                context = runtime.build_diagnostic_contract(
                    search,
                    query,
                    plan,
                    interpretation,
                    {"type": "none"},
                    [],
                    runtime.load_diagnostic_rules(),
                    reviewed_question_atoms={
                        query: [{"suppress_inferred_diagnostics": opted_in}]
                    },
                )
                self.assertEqual(infer_branches.called, not opted_in)
                self.assertEqual(
                    context["claim_evidence_map"][0]["text"], query
                )

    def test_reviewed_face_side_match_requires_right_handed_passive_backhand(self):
        runtime = self.module.load_runtime()
        atom = {"action": "backhand_passive_clear_frame_location"}
        for question in (
            "我是右撇子，反手被动高远总打不正，脸的哪一边架拍更好？",
            "我右手持拍，反手被动高远容易打歪，球拍摆在面部哪一侧比较容易打正？",
        ):
            with self.subTest(question=question):
                self.assertTrue(runtime.reviewed_right_hand_face_side_match(atom, question))
                self.assertEqual(
                    runtime.analyze_query_units([question])[0]["role"],
                    "evidence_question",
                )
        for question in (
            "我是左手球员，反手被动高远总打不正，架拍在脸右边还是左边？",
            "我用右手打球，正手高远打不正，架拍在脸哪边？",
            "为什么右撇子打反手被动高远不正，是架拍在脸哪一边的问题吗？",
            "我是右撇子，反手被动高远总打不正，怎么判断架拍时机？",
        ):
            with self.subTest(question=question):
                self.assertFalse(runtime.reviewed_right_hand_face_side_match(atom, question))

    def test_left_handed_face_side_does_not_inherit_generic_preparation_evidence(self):
        runtime = self.module.load_runtime()
        for query in (
            "我是左手球员，反手被动高远总打不正，架拍在脸右边还是左边？",
            "我左手拿拍，被动反手高远老打偏，准备时应该把拍举在脸左边还是右边？",
        ):
            with self.subTest(query=query):
                context = runtime.prepare_answer_context(query, local_personalization=False)
                self.assertEqual(
                    [
                        (claim["kind"], claim["text"], claim["status"], claim["evidence"])
                        for claim in context["claim_evidence_map"]
                    ],
                    [("question_unit", query, "unsupported", [])],
                )

    def test_verified_technique_choice_preserves_question_and_stated_hypotheses(self):
        runtime = self.module.load_runtime()
        search = runtime.load_search_module()
        question = "反手被动高远球老打不正，架拍是放脸左边还是右边？"
        plan = search.plan_query(question)
        interpretation = {
            "intent_frame": plan["retrieval_guidance"]["intent_frame"],
            "strategy": plan["retrieval_guidance"]["strategy"],
            "query_units": [question],
            "query_unit_records": [
                {"role": "user_observation", "source_unit": "反手被动高远球老打不正"}
            ],
            "constraints": {},
        }
        observed_statement = "我怀疑是架拍太左，也可能是触球点不对。"
        for statement, expected in (
            ("", set()),
            (observed_statement, {"架拍太左", "触球点不对"}),
        ):
            with self.subTest(statement=statement):
                contract = runtime.build_diagnostic_contract(
                    search,
                    question + statement,
                    plan,
                    interpretation,
                    {"type": "none"},
                    [],
                    runtime.load_diagnostic_rules(),
                    reviewed_question_atoms={
                        question: [{"answers_technique_choice": True}]
                    },
                )
                self.assertEqual(
                    contract["claim_evidence_map"][0]["text"], question
                )
                self.assertEqual(
                    set(self.module.hypothesis_by_text(contract)), expected
                )
                self.assertEqual(
                    contract["diagnostic_model"]["clarification_observations"][0]["text"],
                    "反手被动高远球老打不正",
                )

    def test_reviewed_anchor_replaces_generic_window_only_for_its_source(self):
        runtime = self.module.load_runtime()
        query = "右手遁地炮先击球还是先落左脚？"
        window = {
            "timestamp": "08:26-08:35",
            "text": "先击球后落地",
            "source_seconds": [506.25, 515.39],
        }
        video = {
            "evidence_id": "bilibili:BV1Vm4y1Y7as",
            "label": "V1",
            "confidence": "reviewed_transcript",
            "verified_transcript_windows": [window],
            "transcript_evidence": [window],
        }
        alternate = {"evidence_id": "bilibili:BV1p34y1V7qa", "label": "V2"}
        atom = {
            "evidence_id": video["evidence_id"],
            "claim_kind": "question_unit",
            "canonical_claim": query,
            "scope": {},
            "evidence_windows": [window],
        }
        generic = {"timestamp": "07:43-07:55", "text": "卡一下左脚落地的时间"}
        for verified in ([], [window]):
            with self.subTest(verified=bool(verified)):
                existing = {
                    "evidence_id": video["evidence_id"],
                    "label": "V1",
                    "directness": "direct",
                    "claim_windows": [generic],
                }
                alternate_evidence = {**alternate, "directness": "component"}
                claim = {
                    "kind": "question_unit",
                    "text": query,
                    "status": "supported",
                    "confidence_ceiling": "high",
                    "evidence": [existing, alternate_evidence],
                }
                runtime.authorize_reviewed_atom_evidence(
                    {"claim_evidence_map": [claim]},
                    [{**video, "verified_transcript_windows": verified}, alternate],
                    [atom],
                    {"constraints": {}},
                    query,
                    query,
                )
                self.assertEqual(existing["claim_windows"], verified or [generic])
                self.assertIs(claim["evidence"][1], alternate_evidence)
                self.assertEqual(claim["confidence_ceiling"], "high")

    def test_enumerated_diagnostic_request_preserves_each_hypothesis(self):
        runtime = self.module.load_runtime()
        context = runtime.prepare_answer_context(
            "请帮我区分拍面、击球点和到位问题。",
            local_personalization=False,
        )
        hypotheses = self.module.hypothesis_by_text(context)
        self.assertEqual(set(hypotheses), {"拍面", "击球点", "到位"})
        self.assertEqual(hypotheses["拍面"]["status"], "conditional")
        self.assertEqual(hypotheses["击球点"]["status"], "conditional")
        self.assertIn(hypotheses["到位"]["status"], {"conditional", "unverified"})

    def test_component_evidence_does_not_prove_the_user_hypothesis(self):
        runtime = self.module.load_runtime()
        context = runtime.prepare_answer_context(
            "我正手高远总出界但反手正常，是不是拍面问题？",
            local_personalization=False,
        )
        hypothesis = self.module.hypothesis_by_text(context)["拍面"]
        self.assertEqual(hypothesis["status"], "unverified")
        hypothesis_claim = next(
            claim
            for claim in context["claim_evidence_map"]
            if claim["kind"] == "user_hypothesis"
            and claim["text"] == "拍面"
        )
        self.assertEqual(hypothesis_claim["evidence"], [])
        question_claim = next(
            claim
            for claim in context["claim_evidence_map"]
            if claim["kind"] == "question_unit"
        )
        question_evidence = {
            item["evidence_id"]: item for item in question_claim["evidence"]
        }
        self.assertEqual(
            question_evidence["7453420876076240188"]["directness"],
            "component",
        )
        claim_ids = {
            item["evidence_id"]
            for claim in context["claim_evidence_map"]
            for item in claim["evidence"]
        }
        self.assertNotIn("7112628690395106560", claim_ids)

    def test_claim_maps_are_subsets_of_the_selected_allowlist(self):
        runtime = self.module.load_runtime()
        context = runtime.prepare_answer_context(
            "我反手高远球总是出界，到底哪里有问题？",
            local_personalization=False,
        )
        selected = {item["label"] for item in context["selected_videos"]}
        directives = {
            item["claim_id"]: item
            for item in context["answer_plan"]["claim_directives"]
        }
        atoms = {
            item["atom_id"]: item
            for item in context["answer_plan"]["selected_evidence_atoms"]
        }
        for claim in context["claim_evidence_map"]:
            labels = {item["label"] for item in claim["evidence"]}
            self.assertLessEqual(labels, selected)
            self.assertEqual(labels, set(claim["eligible_video_labels"]))
            directive = directives[claim["claim_id"]]
            synthesis_labels = set(directive.get("evidence_labels", []))
            synthesis_labels.update(
                atoms[atom_id]["video_label"]
                for atom_id in directive.get("atom_ids", [])
                if atom_id in atoms
            )
            self.assertLessEqual(synthesis_labels, labels)
            self.assertLessEqual(len(synthesis_labels), 3)

    def test_nested_symptom_terms_are_not_repeated(self):
        runtime = self.module.load_runtime()
        search = runtime.load_search_module()
        rules = runtime.load_diagnostic_rules()
        symptoms = runtime.diagnostic_observed_symptoms(
            search,
            "我总是到得太晚",
            {"literal_symptoms": ["到得太晚", "太晚"]},
            [],
            rules,
        )
        self.assertEqual([item["text"] for item in symptoms], ["到得太晚"])

    def test_evaluator_reports_a_changed_expectation(self):
        expected = json.loads(json.dumps(self.source_case["expected"]))
        expected["clarification_action"] = "ask_first"
        self.assertEqual(
            self.module.case_mismatches(self.source_context, expected),
            ["clarification_action"],
        )


if __name__ == "__main__":
    unittest.main()
