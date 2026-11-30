import hashlib
import json
import unittest
from pathlib import Path

from build_retrieval_index import build_chunk_index
from test_search_knowledge import load_search_module


RULES_PATH = Path(__file__).resolve().parents[1] / "config/retrieval_rules.json"


class ContextualAsrRetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = json.loads(RULES_PATH.read_bytes())
        cls.search = load_search_module()

    def expansion(self, query):
        return self.search.expand_query(query, {"topics": []}, self.rules)

    def test_query_expansion_is_one_way_and_contextual(self):
        expansion = self.expansion("来球快时怎么用简化马来步和垫步突击")
        self.assertGreater(expansion["term_weights"]["马来步"], 0.9)
        self.assertEqual(expansion["term_weights"]["简易板的马来布"], 0.9)
        self.assertNotIn("马来不", expansion["term_weights"])
        self.assertNotIn("马来布", expansion["term_weights"])
        self.assertNotIn("简易板的马来布", expansion["original_terms"])
        self.assertNotIn("马来步", self.expansion("马来布的材质")["term_weights"])
        self.assertNotIn(
            "去做马来布", self.expansion("不要讲马来步，只讲并步")["term_weights"]
        )

    def test_high_and_low_tension_expand_independently(self):
        higher = self.expansion("高磅的手感")["term_weights"]
        lower = self.expansion("低磅的手感")["term_weights"]
        self.assertIn("棒术高的话", higher)
        self.assertNotIn("棒术低是", higher)
        self.assertIn("棒术低是", lower)
        self.assertNotIn("棒术高的话", lower)
        self.assertNotIn("高价", higher)
        self.assertNotIn("低价", lower)

    def test_receive_setup_alias_does_not_intercept_a_shot_comparison(self):
        setup = self.expansion("双打接发球站位该怎么准备")["term_weights"]
        comparison = self.expansion("双打接发拿到特别低的球，提拉与直接打腰有什么不同？")[
            "term_weights"
        ]
        self.assertIn("揭发球的准备步法", setup)
        self.assertNotIn("揭发球的准备步法", comparison)
        self.assertNotIn("揭发球有很多种状态", comparison)

    def test_chunk_indexes_contextual_phrase_without_changing_source_text(self):
        texts = ["现在你架好球拍去做马来布。", "这种马来布适合做衣服。"]
        videos = [
            {
                "video_id": f"source-{index}",
                "evidence_id": f"source-{index}",
                "source_type": "bilibili_video",
                "processing_status": "ready",
                "transcript_segments": [{"start": 3, "end": 8, "text": text}],
            }
            for index, text in enumerate(texts)
        ]
        terms = self.expansion("马来步怎么做")["term_weights"]
        index = build_chunk_index(videos, {"videos": videos}, terms, (2, 3, 4))
        self.assertEqual(index["term_postings"]["去做马来布"], [0])
        self.assertEqual(videos[0]["transcript_segments"][0]["text"], texts[0])
        self.assertEqual(index["chunks"][0]["start_ms"], 3000)
        self.assertEqual(index["chunks"][0]["end_ms"], 8000)
        self.assertEqual(
            index["chunks"][0]["text_sha256"],
            hashlib.sha256(texts[0].encode()).hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
