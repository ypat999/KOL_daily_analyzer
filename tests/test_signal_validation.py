import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from prediction_recorder import (  # noqa: E402
    _atomic_write_json,
    normalize_prediction,
    prediction_identity,
    save_predictions,
)
import signal_knowledge_base as skb  # noqa: E402
import market_breadth as mb  # noqa: E402
import signal_evaluator as se  # noqa: E402
import backtest_analyzer as ba  # noqa: E402
import prediction_recorder as pr  # noqa: E402


class PredictionStructureTests(unittest.TestCase):
    def test_enums_and_legacy_defaults(self):
        item = normalize_prediction({
            "direction": "sideways", "intent": "BUY", "horizon": "forever",
            "target": "示例", "target_type": "stock",
        })
        self.assertEqual(item["direction"], "unknown")
        self.assertEqual(item["intent"], "other")
        self.assertEqual(item["horizon"], "unknown")
        self.assertEqual(item["evidence"], "")
        legacy = normalize_prediction({"target": "旧记录"})
        self.assertEqual(legacy["intent"], "other")
        self.assertEqual(legacy["horizon"], "unknown")
        self.assertEqual(legacy["direction"], "unknown")

    def test_identity_distinguishes_sources_and_targets(self):
        base = {
            "date": "2026-12-04", "channel": "wechat", "blogger": "甲",
            "target": "甲公司", "target_type": "stock", "code": "sh600000",
            "direction": "bullish", "intent": "recommend", "reason": "理由",
        }
        same = dict(base)
        same["record_time"] = "2026-12-05 00:00:00"
        self.assertEqual(prediction_identity(base), prediction_identity(same))
        other_author = dict(base, blogger="乙")
        other_target = dict(base, code="sz000001", target="乙公司")
        self.assertNotEqual(prediction_identity(base), prediction_identity(other_author))
        self.assertNotEqual(prediction_identity(base), prediction_identity(other_target))

    def test_save_deduplicates_and_preserves_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            pred = {
                "date": "2026-12-04", "channel": "bili", "blogger": "甲",
                "target": "示例", "target_type": "stock", "code": "600000",
                "direction": "bullish", "intent": "recommend", "reason": "理由",
            }
            save_predictions([pred], "bili", "2026-12-04", tmp)
            save_predictions([dict(pred)], "bili", "2026-12-04", tmp)
            path = os.path.join(tmp, "predictions_bili_2026-12-04.json")
            with open(path, encoding="utf-8") as f:
                rows = json.load(f)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["prediction_id"])

            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken")
            save_predictions([dict(pred, reason="新观点")], "bili", "2026-12-04", tmp)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "{broken")

    def test_atomic_write_failure_keeps_original_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "predictions.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("original")
            with mock.patch("prediction_recorder.os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    _atomic_write_json(path, [{"new": True}])
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "original")
            self.assertFalse([n for n in os.listdir(tmp) if n.endswith(".tmp")])


class TargetConsensusTests(unittest.TestCase):
    def setUp(self):
        self.predictions = [
            {"date": "2026-12-04", "channel": "wechat", "blogger": "甲",
             "target": "示例股份", "target_type": "stock", "code": "sh600000",
             "direction": "bearish", "intent": "warn", "reason": "破位"},
            {"date": "2026-12-04", "channel": "bili", "blogger": "乙",
             "target": "市场整体", "target_type": "index", "code": "sh000001",
             "direction": "bullish", "intent": "recommend", "reason": "看多"},
        ]
        self.momentum = {
            "analysis_date": "2026-12-04",
            "stocks": [
                {"name": "示例股份", "code": "sh600000", "momentum_factors": {}},
                {"name": "无观点公司", "code": "sz000002", "momentum_factors": {}},
            ],
            "indices": [],
        }

    def test_target_direction_is_not_market_direction(self):
        events = skb.extract_signals_from_analysis(
            self.momentum, self.predictions, None,
            market_advice_direction="bullish",
        )
        self.assertEqual(len(events), 2)
        a, b = events
        self.assertEqual(a["advice_direction"], "bearish")
        self.assertEqual(a["market_advice_direction"], "bullish")
        self.assertEqual(a["signals"]["kol_consensus"]["source_count"], 1)
        self.assertEqual(a["signals"]["kol_consensus"]["counts"]["bearish"], 1)
        self.assertEqual(b["advice_direction"], "unknown")
        self.assertEqual(b["market_advice_direction"], "bullish")
        self.assertEqual(b["signals"]["kol_consensus"]["source_count"], 0)
        self.assertEqual(b["signals"]["kol_consensus"]["counts"],
                         {"bullish": 0, "bearish": 0, "neutral": 0})

    def test_name_fallback_type_safety_and_source_one_vote(self):
        predictions = self.predictions + [
            dict(self.predictions[0], reason="同一作者第二篇"),
            dict(self.predictions[0], reason="重复内容"),
            {"channel": "merged", "blogger": "综合分析", "target": "示例股份",
             "target_type": "stock", "direction": "bullish", "intent": "recommend"},
            {"channel": "wechat", "blogger": "丙", "target": "示例股份历史",
             "target_type": "stock", "direction": "bullish", "intent": "recap"},
        ]
        target = {"target": "示例股份", "target_type": "stock"}
        consensus = skb.build_target_consensus(target, predictions)
        self.assertEqual(consensus["source_count"], 1)
        self.assertEqual(consensus["direction"], "bearish")

        index_pred = {"target": "000001", "target_type": "index", "code": "sh000001",
                      "channel": "x", "blogger": "x", "direction": "bullish"}
        stock_target = {"target": "平安银行", "target_type": "stock", "code": "sz000001"}
        self.assertFalse(skb._same_target(index_pred, stock_target))

    def test_conflicting_author_and_bad_records(self):
        predictions = [
            dict(self.predictions[0], direction="bullish", intent="recommend"),
            self.predictions[0], None, "bad",
        ]
        consensus = skb.build_target_consensus(
            {"target": "示例股份", "target_type": "stock", "code": "sh600000"},
            predictions,
        )
        self.assertEqual(consensus["source_count"], 1)
        self.assertEqual(consensus["direction"], "mixed")
        self.assertEqual(consensus["mixed_source_count"], 1)

    def test_no_go_is_not_go(self):
        self.assertEqual(skb.parse_market_advice_direction("一句话裁决：No-Go，禁止重仓"), "bearish")
        self.assertEqual(skb.parse_market_advice_direction("一句话裁决：Go，防守型轻仓"), "bullish")
        self.assertEqual(skb.parse_market_advice_direction("后文出现Go，但开头没有裁决"), "unknown")


class MarketTemperatureTests(unittest.TestCase):
    def test_stale_north_flow_excluded_and_normalized(self):
        limit = {"limit_up_ratio": 80, "max_consecutive_height": 6, "limit_up_count": 50}
        indices = [{"dev_ma20": 4}]
        stale = {"date": "2024-08-16", "net_flow_yi": 100, "is_stale": True}
        result = mb.calculate_market_temperature(
            limit, stale, indices, analysis_date="2026-12-04"
        )
        # limit: +20 ratio +10 height = +30/30; index +15/15.
        # 两个成分均满分，score = 50 + 50 * (1+1)/2 = 100。
        self.assertEqual(result["temperature"], 100.0)
        self.assertEqual(result["available_components"], ["index_deviation", "limit"])
        self.assertEqual(result["coverage"], 0.75)
        self.assertFalse(result["is_calibrated"])
        self.assertEqual(result["excluded_components"][0]["component"], "north_flow")

    def test_north_flow_requires_current_date(self):
        valid = {"date": "2026-12-04", "net_flow_yi": 60, "is_stale": False}
        result = mb.calculate_market_temperature(
            None, valid, None, analysis_date="2026-12-04"
        )
        self.assertEqual(result["temperature"], 100.0)
        self.assertEqual(result["available_components"], ["north_flow"])
        for bad in (
            {"date": "2026-12-03", "net_flow_yi": 60},
            {"date": "", "net_flow_yi": 60},
            {"date": "2026-12-04", "net_flow_yi": 60, "is_stale": True},
        ):
            excluded = mb.calculate_market_temperature(
                None, bad, None, analysis_date="2026-12-04"
            )
            self.assertIsNone(excluded["temperature"])

    def test_all_missing_and_report_wording(self):
        result = mb.calculate_market_temperature(None, None, None)
        self.assertIsNone(result["temperature"])
        self.assertEqual(result["description"], "数据不足，不生成温度结论")
        self.assertEqual(result["coverage"], 0)
        with mock.patch.object(mb, "get_limit_up_down_stats", return_value=None), \
             mock.patch.object(mb, "get_north_flow", return_value=None), \
             mock.patch.object(mb, "get_index_ma_deviation", return_value=None), \
             mock.patch.object(mb, "get_dragon_tiger_list", return_value=None), \
             mock.patch.object(mb, "get_limit_up_pool_detail", return_value=None):
            report, snapshot = mb.run_market_breadth_analysis(return_snapshot=True)
        self.assertIn("市场规则温度（未校准）", report)
        self.assertIn("数据不足", report)
        self.assertIn("不构成买卖或仓位依据", report)
        self.assertIsNone(snapshot["temperature"])


class EvaluatorTests(unittest.TestCase):
    def test_fixed_statistics_and_benchmark_excess(self):
        predictions = [
            {"prediction_id": "p1", "date": "2026-12-01", "channel": "wechat",
             "blogger": "甲", "target": "A", "target_type": "stock", "code": "sh600001",
             "direction": "bullish", "intent": "recommend"},
            {"prediction_id": "p2", "date": "2026-12-01", "channel": "bili",
             "blogger": "乙", "target": "B", "target_type": "stock", "code": "sh600002",
             "direction": "bearish", "intent": "warn"},
            {"prediction_id": "p3", "date": "2026-12-02", "channel": "wechat",
             "blogger": "甲", "target": "C", "target_type": "stock", "code": "sh600003",
             "direction": "bullish", "intent": "watch"},
            {"prediction_id": "p4", "date": "2026-12-02", "channel": "wechat",
             "blogger": "甲", "target": "无行情", "target_type": "stock", "code": "sh600004",
             "direction": "bullish", "intent": "recommend"},
        ]
        events = [
            {"date": "2026-12-01", "target": "A", "target_type": "stock", "code": "sh600001",
             "actual_return_1d": 2.0, "actual_return_5d": 4.0},
            {"date": "2026-12-01", "target": "B", "target_type": "stock", "code": "sh600002",
             "actual_return_1d": -1.0, "actual_return_5d": -3.0},
            {"date": "2026-12-02", "target": "C", "target_type": "stock", "code": "sh600003",
             "actual_return_1d": 3.0, "actual_return_5d": None},
            {"date": "2026-12-01", "target": "上证", "target_type": "index", "code": "sh000001",
             "actual_return_1d": 1.0, "actual_return_5d": 2.0},
            {"date": "2026-12-02", "target": "上证", "target_type": "index", "code": "sh000001",
             "actual_return_1d": 0.0, "actual_return_5d": 1.0},
        ]
        result = se.evaluate_predictions(predictions, events)
        overall_1d = next(g for g in result["groups"]
                          if g["group_type"] == "overall" and g["horizon"] == "1d")
        self.assertEqual(overall_1d["prediction_rows"], 4)
        self.assertEqual(overall_1d["matched_predictions"], 3)
        self.assertEqual(overall_1d["coverage_pct"], 75.0)
        self.assertEqual(overall_1d["samples"], 3)
        self.assertEqual(overall_1d["dates"], 2)
        self.assertEqual(overall_1d["mean_return_pct"], 1.3333)
        self.assertEqual(overall_1d["median_return_pct"], 2.0)
        self.assertEqual(overall_1d["positive_rate_pct"], 66.67)
        # 日期等权：12-01均值0.5，12-02为3，总均值1.75。
        self.assertEqual(overall_1d["date_equal_mean_pct"], 1.75)
        self.assertEqual(overall_1d["benchmark_pairs"], 3)
        self.assertEqual(overall_1d["mean_excess_pct"], 0.6667)
        # 超额：1, -2, 3；日期等权为(-0.5 + 3)/2=1.25。
        self.assertEqual(overall_1d["date_equal_excess_pct"], 1.25)

        overall_5d = next(g for g in result["groups"]
                          if g["group_type"] == "overall" and g["horizon"] == "5d")
        self.assertEqual(overall_5d["samples"], 2)
        self.assertEqual(overall_5d["coverage_pct"], 50.0)
        self.assertEqual(overall_5d["benchmark_pairs"], 2)
        self.assertEqual(overall_5d["mean_excess_pct"], -1.5)
        self.assertIn("no_matching_signal_event", result["metadata"]["unmatched"])

    def test_archive_loader_bad_records_duplicates_and_no_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            day_dir = os.path.join(tmp, "2026-12-01")
            os.makedirs(day_dir)
            row = {"date": "2026-12-01", "channel": "bili", "blogger": "甲",
                   "target": "A", "target_type": "stock", "code": "600001"}
            path = os.path.join(day_dir, "predictions_bili_2026-12-01.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump([row, row, None], f)
            bad = os.path.join(day_dir, "predictions_wechat_2026-12-01.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{bad")
            kb = os.path.join(tmp, "kb.jsonl")
            with open(kb, "w", encoding="utf-8") as f:
                f.write('{"date":"2026-12-01","target":"A","target_type":"stock","code":"sh600001"}\n')
                f.write("bad\n")
            predictions, pred_stats = se.load_prediction_records(tmp)
            events, event_stats = se.load_signal_events(kb)
            self.assertEqual(len(predictions), 1)  # 两条完全相同的旧记录只保留一个 UID
            self.assertEqual(pred_stats["invalid_files"], 1)
            self.assertEqual(pred_stats["invalid_records"], 1)
            self.assertEqual(event_stats["bad_lines"], 1)
            self.assertEqual(len(events), 1)

    def test_legacy_code_prediction_matches_named_event(self):
        predictions = [{
            "prediction_id": "legacy-no-code", "date": "2026-12-01", "channel": "wechat",
            "blogger": "甲", "target": "示例股份", "target_type": "stock",
            "direction": "bullish",
        }]
        events = [{
            "date": "2026-12-01", "target": "示例股份", "target_type": "stock",
            "code": "sh600000", "actual_return_1d": 1.5,
        }]
        result = se.evaluate_predictions(predictions, events)
        row = next(r for r in result["rows"] if r["horizon"] == "1d")
        self.assertEqual(row["return"], 1.5)
        self.assertEqual(row["match_status"], "matched")

    def test_outputs_and_summary_disclose_limitations(self):
        result = se.evaluate_predictions([], [])
        self.assertIn("不是实盘收益报告", se.format_summary(result))
        self.assertTrue(any("不独立" in x for x in result["metadata"]["limitations"]))
        with tempfile.TemporaryDirectory() as tmp:
            paths = se.write_outputs(result, tmp, stamp="fixed")
            self.assertTrue(all(os.path.exists(p) for p in paths))
            self.assertTrue(any(p.endswith(".csv") for p in paths))


class ReviewRegressionTests(unittest.TestCase):
    def test_conflicting_codes_with_same_name_do_not_match(self):
        pred = {"date": "2026-12-01", "target": "同名公司", "target_type": "stock",
                "code": "sh600001", "direction": "bullish"}
        event = {"date": "2026-12-01", "target": "同名公司", "target_type": "stock",
                 "code": "sh600002", "actual_return_1d": 7.0}
        result = se.evaluate_predictions([pred], [event])
        row = next(r for r in result["rows"] if r["horizon"] == "1d")
        self.assertIsNone(row["return"])
        self.assertEqual(row["match_status"], "no_return_event")

    def test_name_containment_is_not_match(self):
        pred = {"date": "2026-12-01", "target": "示例", "target_type": "stock",
                "direction": "bullish"}
        event = {"date": "2026-12-01", "target": "示例股份", "target_type": "stock",
                 "code": "sh600000", "actual_return_1d": 2.0}
        result = se.evaluate_predictions([pred], [event])
        self.assertIsNone(result["rows"][0]["return"])
        self.assertFalse(skb._same_target(
            {"target": "示例", "target_type": "stock"}, event
        ))

    def test_ambiguous_legacy_name_does_not_guess(self):
        pred = {"date": "2026-12-01", "target": "同名公司", "target_type": "stock",
                "direction": "bullish"}
        events = [
            {"date": "2026-12-01", "target": "同名公司", "target_type": "stock",
             "code": "sh600001", "actual_return_1d": 2.0},
            {"date": "2026-12-01", "target": "同名公司", "target_type": "stock",
             "code": "sh600002", "actual_return_1d": 3.0},
        ]
        result = se.evaluate_predictions([pred], events)
        self.assertIsNone(result["rows"][0]["return"])

    def test_prediction_save_failure_does_not_raise(self):
        from prediction_recorder import record_predictions_from_advice
        with mock.patch("prediction_recorder.extract_predictions", return_value=[{
            "direction": "bullish", "target": "A", "target_type": "stock", "code": "600000",
        }]), mock.patch("prediction_recorder.save_predictions", side_effect=OSError("disk")):
            result = record_predictions_from_advice(
                "这是一段足够长的投资建议正文，用于验证保存失败时的异常隔离。",
                "bili", "甲", "2026-12-04", "unused"
            )
        self.assertEqual(result, [])

    def test_unknown_direction_not_scored_or_counted_as_wrong(self):
        actual = {"return_pct": 3.0, "max_return": 4.0, "min_return": -1.0}
        for direction in ("unknown", "mixed", ""):
            self.assertIsNone(ba.score_prediction({"direction": direction}, actual))
            self.assertIsNone(skb._check_correct(direction or "unknown", 3.0))

    def test_bad_jsonl_blocks_rewrite_without_deleting_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kb.jsonl")
            original = '{"date":"2026-12-01"}\n{bad-line\n'
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
            old_file = skb.KB_FILE
            skb.KB_FILE = path
            try:
                events = skb.load_all_events()
                self.assertTrue(events[0]["_kb_has_invalid_lines"])
                with mock.patch("backtest_analyzer.get_actual_performance") as fetch:
                    updated = skb.update_signal_outcomes()
                self.assertEqual(updated, 0)
                fetch.assert_not_called()
            finally:
                skb.KB_FILE = old_file
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), original)

    def test_north_flow_requires_explicit_freshness_flag_and_weighted_score(self):
        missing_flag = {"date": "2026-12-04", "net_flow_yi": 60}
        result = mb.calculate_market_temperature(None, missing_flag, None, "2026-12-04")
        self.assertIsNone(result["temperature"])

        limit = {"limit_up_ratio": 80, "max_consecutive_height": 6}
        flat_index = [{"dev_ma20": 0}]
        mixed = mb.calculate_market_temperature(limit, None, flat_index, "2026-12-04")
        # limit +30，index 0；可用正向满分45：50 + 50*30/45 = 83.3。
        self.assertEqual(mixed["temperature"], 83.3)

        negative_limit = {"limit_up_ratio": 20, "max_consecutive_height": 0,
                          "limit_up_count": 3}
        negative_index = [{"dev_ma20": -4}]
        negative = mb.calculate_market_temperature(
            negative_limit, None, negative_index, "2026-12-04"
        )
        # limit -25/25，index -15/15 => 0。
        self.assertEqual(negative["temperature"], 0.0)

    def test_event_semantic_dedup_ignores_record_time(self):
        event = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                 "code": "sh600001", "advice_direction": "unknown", "signals": {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kb.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                for i in range(2):
                    f.write(json.dumps({**event, "record_time": f"2026-12-0{i+1}"}) + "\n")
            events, stats = se.load_signal_events(path)
        self.assertEqual(stats["unique_events"], 1)
        self.assertEqual(len(events), 2)  # 原始事件均保留作收益候选
        self.assertEqual(stats["duplicate_events"], 1)

    def test_valid_enums_preserved(self):
        item = normalize_prediction({
            "direction": "bearish", "intent": "warn", "horizon": "intraday",
        })
        self.assertEqual(item["direction"], "bearish")
        self.assertEqual(item["intent"], "warn")
        self.assertEqual(item["horizon"], "intraday")


class ReviewRoundTwoTests(unittest.TestCase):
    def test_market_ruling_formats_and_late_final(self):
        cases = {
            "**总决策：Go（条件式轻仓）；科技 No-Go。**": "bullish",
            "**核心裁决：No-Go（整体防守）＋条件性结构Go。**": "bearish",
            "### 总决策（Go/No-Go）\n\n今日维持 **Go（条件式）**。": "bullish",
            "前文无关内容\n" * 20 + "**最终裁决：Go（条件性）。**": "bullish",
            "复盘：昨日总决策 No-Go，今日暂无明确裁决。": "unknown",
        }
        for text, expected in cases.items():
            self.assertEqual(skb.parse_market_advice_direction(text), expected, text)

    def test_non_finite_and_insufficient_components(self):
        base = {"date": "2026-12-04", "is_stale": False}
        for value in (float("nan"), float("inf"), "-inf", "bad"):
            result = mb.calculate_market_temperature(
                None, {**base, "net_flow_yi": value}, None, "2026-12-04"
            )
            self.assertIsNone(result["temperature"])
        self.assertIsNone(mb.calculate_market_temperature(
            {"limit_up_count": 50}, None, None, "2026-12-04"
        )["temperature"])
        self.assertIsNone(mb.calculate_market_temperature(
            None, None, [{"dev_ma20": float("nan")}, {"dev_ma20": float("inf")}],
            "2026-12-04"
        )["temperature"])

    def test_invalid_utf8_blocks_rewrite_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kb.jsonl")
            original = b'{"date":"2026-12-01","target":"A"}\n\xff\xfe\n{"date":"2026-12-02"}\n'
            with open(path, "wb") as f:
                f.write(original)
            old_file = skb.KB_FILE
            skb.KB_FILE = path
            try:
                events = skb.load_all_events()
                self.assertTrue(any(e.get("_kb_unreadable") for e in events))
                with mock.patch("backtest_analyzer.get_actual_performance") as fetch:
                    self.assertEqual(skb.update_signal_outcomes(), 0)
                fetch.assert_not_called()
            finally:
                skb.KB_FILE = old_file
            with open(path, "rb") as f:
                self.assertEqual(f.read(), original)

    def test_legacy_none_direction_is_not_wrong(self):
        self.assertIsNone(skb._check_correct(None, 3.0))
        self.assertIsNone(skb._check_correct("", -3.0))

    def test_duplicate_event_merges_later_returns(self):
        event = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                 "code": "sh600001", "advice_direction": "unknown", "signals": {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kb.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({**event, "record_time": "first"}) + "\n")
                f.write(json.dumps({**event, "record_time": "second",
                                    "actual_return_1d": 2.0}) + "\n")
            events, stats = se.load_signal_events(path)
        self.assertEqual(stats["unique_events"], 1)
        self.assertEqual(len(events), 2)
        index = se.build_return_index(events)
        candidates = index[("2026-12-01", "stock", "code:sh600001")]
        resolved = se.resolve_returns(candidates)
        self.assertEqual(resolved["1d"], 2.0)

    def test_missing_code_consensus_rejects_multiple_same_name_codes(self):
        predictions = [
            {"channel": "a", "blogger": "甲", "target": "同名", "target_type": "stock",
             "code": "sh600001", "direction": "bullish"},
            {"channel": "b", "blogger": "乙", "target": "同名", "target_type": "stock",
             "code": "sh600002", "direction": "bullish"},
        ]
        consensus = skb.build_target_consensus(
            {"target": "同名", "target_type": "stock"}, predictions
        )
        self.assertEqual(consensus["source_count"], 0)
        self.assertEqual(consensus["direction"], "unknown")


class ReviewRoundThreeTests(unittest.TestCase):
    def test_yesterday_and_today_ruling_clauses(self):
        cases = {
            "昨天总决策：No-Go": "unknown",
            "昨日复盘后，今日总决策：Go": "bullish",
            "今日总决策：Go/No-Go（待选择）": "unknown",
            "### 最终Go/No-Go裁决\n**Go（条件式）**": "bullish",
        }
        for text, expected in cases.items():
            self.assertEqual(skb.parse_market_advice_direction(text), expected, text)

    def test_coded_target_excludes_ambiguous_legacy_name_vote(self):
        predictions = [
            {"channel": "a", "blogger": "甲", "target": "同名", "target_type": "stock",
             "direction": "bullish"},
            {"channel": "b", "blogger": "乙", "target": "同名", "target_type": "stock",
             "code": "sh600001", "direction": "bullish"},
            {"channel": "c", "blogger": "丙", "target": "同名", "target_type": "stock",
             "code": "sh600002", "direction": "bullish"},
        ]
        consensus = skb.build_target_consensus(
            {"target": "同名", "target_type": "stock", "code": "sh600001"}, predictions
        )
        self.assertEqual(consensus["source_count"], 1)
        self.assertEqual(consensus["sources"][0]["blogger"], "乙")

    def test_evaluator_bad_encoding_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "kb.jsonl")
            with open(path, "wb") as f:
                f.write(b"\xff\xfe")
            events, stats = se.load_signal_events(path)
        self.assertEqual(events, [])
        self.assertEqual(stats["encoding_errors"], 1)

    def test_return_index_conflicts_are_not_last_write_wins(self):
        events = [
            {"date": "2026-12-01", "target": "A", "target_type": "stock",
             "code": "sh600001", "actual_return_1d": 2.0},
            {"date": "2026-12-01", "target": "A", "target_type": "stock",
             "actual_return_1d": 9.0},
        ]
        conflicts = []
        index = se.build_return_index(events, conflicts)
        coded = se.resolve_returns(index[("2026-12-01", "stock", "code:sh600001")])
        named = se.resolve_returns(index[("2026-12-01", "stock", "name:A")], conflicts)
        self.assertEqual(coded["1d"], 2.0)
        self.assertIsNone(named["1d"])
        self.assertEqual(named["1d_status"], "conflict")
        self.assertTrue(conflicts)
        pred = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                "code": "sh600001", "direction": "bullish"}
        result = se.evaluate_predictions([pred], events)
        self.assertGreater(result["metadata"]["return_value_conflicts"], 0)

    def test_temperature_winrate_ignores_unknown_and_stale_boolean(self):
        event = {
            "date": "2026-12-04", "target": "A", "target_type": "stock",
            "advice_direction": "unknown", "actual_return_1d": 3.0,
            "is_correct_1d": True,
            "signals": {"market_env": {"temperature": 70}},
        }
        with mock.patch.object(skb, "load_all_events", return_value=[event]), \
             mock.patch.object(skb, "get_signal_winrate_stats", return_value=None):
            report = skb.format_kb_summary_for_prompt()
        self.assertNotIn("高温环境", report)

    def test_review_fetch_exception_is_cached_and_not_raised(self):
        preds = [{
            "date": "2026-12-03", "channel": "wechat", "blogger": "甲",
            "target": "A", "target_type": "stock", "code": "sh600001",
            "direction": "bullish", "intent": "recommend", "reason": "理由",
        }]
        with mock.patch("prediction_recorder.find_previous_archive_folder",
                         return_value=("archive/2026-12-03", "2026-12-03")), \
             mock.patch("prediction_recorder.load_predictions", return_value=preds), \
             mock.patch("backtest_analyzer.get_actual_performance", side_effect=OSError("network")) as fetch:
            report = pr.generate_yesterday_review("2026-12-04")
        self.assertIn("昨日预测复盘", report)
        self.assertEqual(fetch.call_count, 1)

    def test_market_report_renders_malformed_fields(self):
        with mock.patch.object(mb, "get_limit_up_down_stats", return_value={"limit_up_count": "x"}), \
             mock.patch.object(mb, "get_north_flow", return_value={"net_flow_yi": "bad"}), \
             mock.patch.object(mb, "get_index_ma_deviation", return_value=[{"name": "上证", "dev_ma20": "bad"}]), \
             mock.patch.object(mb, "get_dragon_tiger_list", return_value=None), \
             mock.patch.object(mb, "get_limit_up_pool_detail", return_value=None):
            report = mb.run_market_breadth_analysis()
        self.assertIn("暂无", report)
        self.assertNotIn("Traceback", report)


class ReviewRoundFourTests(unittest.TestCase):
    def test_pending_title_does_not_consume_conditional_following(self):
        text = "今日总决策：Go/No-Go（待选择）\n若条件满足则Go，否则No-Go。"
        self.assertEqual(skb.parse_market_advice_direction(text), "unknown")
        self.assertEqual(skb.parse_market_advice_direction(
            "### 总决策（Go/No-Go）\n**Go（条件式，轻仓）**"
        ), "bullish")

    def test_conflicting_returns_are_order_independent(self):
        pred = {"prediction_id": "p", "date": "2026-12-01", "channel": "wechat",
                "blogger": "甲", "target": "A", "target_type": "stock",
                "code": "sh600001", "direction": "bullish"}
        coded = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                 "code": "sh600001", "actual_return_1d": 2.0}
        named = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                 "actual_return_1d": 9.0}
        results = []
        for events in ([coded, named], [named, coded]):
            result = se.evaluate_predictions([pred], events)
            row = next(r for r in result["rows"] if r["horizon"] == "1d")
            self.assertIsNone(row["return"])
            self.assertEqual(row["match_status"], "conflict")
            overall = next(g for g in result["groups"]
                           if g["group_type"] == "overall" and g["horizon"] == "1d")
            self.assertEqual(overall["samples"], 0)
            self.assertGreater(result["metadata"]["return_value_conflicts"], 0)
            results.append(row["match_status"])
        self.assertEqual(results[0], results[1])

    def test_malformed_scalar_types_are_skipped(self):
        predictions = [
            {"date": "2026-12-01", "target": "A", "target_type": [], "channel": ["x"]},
            {"date": "2026-12-01", "target": "B", "target_type": "stock"},
        ]
        events = [
            {"date": "2026-12-01", "target": "A", "target_type": {}, "code": "x"},
            {"date": "2026-12-01", "target": "B", "target_type": "stock",
             "code": "sh600002", "actual_return_1d": 1.0},
        ]
        clean_predictions = [p for p in predictions if se.valid_scalar_record(p)]
        clean_events = [e for e in events if se.valid_scalar_record(e)]
        result = se.evaluate_predictions(clean_predictions, clean_events)
        self.assertEqual(len(result["rows"]), 2)  # 一条有效预测 × 两个周期
        self.assertEqual(result["rows"][0]["return"], 1.0)
        # 直接评价入口也必须对坏类型安全降级，而不是抛出 TypeError。
        direct = se.evaluate_predictions(predictions, events)
        self.assertEqual(len(direct["rows"]), 2)  # 非法预测被跳过，不产生评价行
        self.assertEqual(direct["rows"][0]["return"], 1.0)

    def test_overall_and_direction_winrate_recompute_returns(self):
        events = [{
            "date": "2026-12-04", "target": "A", "target_type": "stock",
            "advice_direction": "bullish", "actual_return_1d": -3.0,
            "actual_return_5d": -5.0, "is_correct_1d": True, "is_correct_5d": True,
            "signals": {},
        }]
        with mock.patch.object(skb, "load_all_events", return_value=events):
            stats = skb.get_signal_winrate_stats(lookback_days=90)
        self.assertEqual(stats["total_count"], 1)
        self.assertEqual(stats["winrate_1d"], 0.0)
        self.assertEqual(stats["winrate_5d"], 0.0)
        report_events = events + [
            {"advice_direction": "unknown", "signals": {}} for _ in range(4)
        ]
        with mock.patch.object(skb, "load_all_events", return_value=report_events), \
             mock.patch.object(skb, "get_signal_winrate_stats", return_value=None):
            report = skb.format_kb_summary_for_prompt()
        self.assertIn("看多建议: 样本1条 | 1日胜率0.0%", report)


class ReviewRoundFiveTests(unittest.TestCase):
    def test_duplicate_event_return_conflict_order_independent(self):
        base = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                "code": "sh600001", "advice_direction": "unknown", "signals": {}}
        pred = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                "code": "sh600001", "direction": "unknown"}
        outcomes = []
        for first, second in ((2.0, 9.0), (9.0, 2.0)):
            events = [{**base, "actual_return_1d": first},
                      {**base, "actual_return_1d": second}]
            result = se.evaluate_predictions([pred], events)
            row = next(r for r in result["rows"] if r["horizon"] == "1d")
            outcomes.append((row["return"], row["match_status"]))
        self.assertEqual(outcomes, [(None, "conflict"), (None, "conflict")])

    def test_benchmark_conflict_invalidates_excess(self):
        pred = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                "code": "sh600001", "direction": "bullish"}
        stock = {"date": "2026-12-01", "target": "A", "target_type": "stock",
                 "code": "sh600001", "actual_return_1d": 3.0}
        benchmarks = [
            {"date": "2026-12-01", "target": "上证", "target_type": "index",
             "code": "sh000001", "actual_return_1d": b}
            for b in (1.0, 3.0)
        ]
        result = se.evaluate_predictions([pred], [stock] + benchmarks)
        row = next(r for r in result["rows"] if r["horizon"] == "1d")
        self.assertEqual(row["return"], 3.0)
        self.assertIsNone(row["benchmark_return"])
        self.assertIsNone(row["excess"])
        self.assertGreater(result["metadata"]["benchmark_conflicts"], 0)

    def test_bad_kb_date_and_non_dict_event_do_not_crash(self):
        bad_date = {"date": [], "advice_direction": "bullish",
                    "actual_return_1d": 2.0, "signals": {}}
        with mock.patch.object(skb, "load_all_events", return_value=[bad_date, None]):
            self.assertIsNone(skb.get_signal_winrate_stats(lookback_days=90))
        invalid_calendar_date = dict(bad_date, date="2026-13-01")
        with mock.patch.object(skb, "load_all_events", return_value=[invalid_calendar_date]):
            self.assertIsNone(skb.get_signal_winrate_stats(lookback_days=90))
        result = se.evaluate_predictions([{"date": "2026-12-01", "target": "A"}], [None])
        self.assertEqual(len(result["rows"]), 2)

    def test_non_finite_temperature_returns_excluded(self):
        fillers = [
            {"date": "2026-12-04", "advice_direction": "unknown", "signals": {}}
            for _ in range(4)
        ]
        for value in (float("nan"), float("inf"), "-inf"):
            event = {"date": "2026-12-04", "advice_direction": "bullish",
                     "actual_return_1d": 3.0, "is_correct_1d": True,
                     "signals": {"market_env": {"temperature": value}}}
            with mock.patch.object(skb, "load_all_events", return_value=[event] + fillers), \
                 mock.patch.object(skb, "get_signal_winrate_stats", return_value=None):
                report = skb.format_kb_summary_for_prompt()
            self.assertIn("信号-胜率知识库摘要", report)
            self.assertNotIn("高温环境", report)

        control = {"date": "2026-12-04", "advice_direction": "bullish",
                   "actual_return_1d": 3.0, "signals": {"market_env": {"temperature": 70}}}
        with mock.patch.object(skb, "load_all_events", return_value=[control] + fillers), \
             mock.patch.object(skb, "get_signal_winrate_stats", return_value=None):
            report = skb.format_kb_summary_for_prompt()
        self.assertIn("高温环境", report)


if __name__ == "__main__":
    unittest.main()
