# -*- coding: utf-8 -*-
"""离线来源/信号评价器。

只读取本地预测归档和 signal_kb.jsonl 中已回填的收益，不抓取行情。
输出用于诊断，不构成自动调权或盈利证明。
"""

import argparse
import csv
import glob
import json
import math
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime

from market_symbols import normalize, strip_prefix
from prediction_recorder import normalize_prediction, prediction_identity


HORIZONS = ("1d", "5d")
BENCHMARKS = {
    "sh000001": "上证指数",
    "sh000300": "沪深300",
}
GROUP_FIELDS = ("overall", "source_role", "channel", "blogger", "intent", "direction")


def _safe_float(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_name(value):
    return re.sub(r"[\s\-—_（）()【】\[\]]", "", str(value or "")).upper()


SCALAR_FIELDS = ("date", "channel", "blogger", "target", "target_type", "code",
                 "direction", "intent", "horizon", "prediction_id")


def valid_scalar_record(record):
    """列表/字典等畸形字段不能进入字符串规范化或代码解析。"""
    if not isinstance(record, dict):
        return False
    return not any(isinstance(record.get(field), (dict, list, tuple, set))
                   for field in SCALAR_FIELDS)


def target_key(record):
    """同日期连接键：代码优先，并区分指数与个股；无代码才用名称。"""
    if not valid_scalar_record(record):
        return "", ""
    target_type = record.get("target_type") or "other"
    raw_code = record.get("code")
    code = ""
    if raw_code:
        normalized = normalize(raw_code, target_type if target_type in ("index", "stock") else None)
        code = normalized or strip_prefix(raw_code) or ""
    if not code:
        match = re.search(r"(?<!\d)\d{6}(?!\d)", str(record.get("target") or ""))
        if match:
            code = normalize(match.group(0), target_type if target_type in ("index", "stock") else None) or ""
    if code:
        return target_type, f"code:{code}"
    name = _clean_name(record.get("target"))
    return target_type, f"name:{name}" if name else ""


def prediction_uid(pred):
    explicit = pred.get("prediction_id")
    if explicit:
        return str(explicit)
    # 与新入库规则一致，忽略 record_time；旧记录缺省方向/意图不会造成随机身份。
    return prediction_identity(pred)


def load_prediction_records(archive_dir="archive"):
    """返回 (predictions, stats)；坏文件/坏行只计入错误，不中断评价。"""
    predictions = []
    stats = {"files_seen": 0, "invalid_files": 0, "invalid_records": 0, "duplicate_records": 0}
    seen = set()
    pattern = os.path.join(archive_dir, "*", "predictions_*.json")
    for path in sorted(glob.glob(pattern)):
        stats["files_seen"] += 1
        try:
            with open(path, encoding="utf-8") as f:
                rows = json.load(f)
            if not isinstance(rows, list):
                raise ValueError("top-level is not list")
        except Exception:
            stats["invalid_files"] += 1
            continue
        for raw in rows:
            if not valid_scalar_record(raw):
                stats["invalid_records"] += 1
                continue
            pred = normalize_prediction(raw)
            if not pred.get("date"):
                pred["date"] = os.path.basename(os.path.dirname(path))
            if not pred.get("channel"):
                filename = os.path.basename(path)
                match = re.match(r"predictions_([^_]+)_", filename)
                if match:
                    pred["channel"] = match.group(1)
            uid = prediction_uid(pred)
            if uid in seen:
                stats["duplicate_records"] += 1
                continue
            seen.add(uid)
            pred["_uid"] = uid
            predictions.append(pred)
    stats["unique_predictions"] = len(predictions)
    return predictions, stats


def load_signal_events(kb_path="state/signal_kb.jsonl"):
    events = []
    identities = set()
    stats = {"lines_seen": 0, "bad_lines": 0, "duplicate_events": 0,
             "return_conflicts": 0, "encoding_errors": 0}
    if not os.path.exists(kb_path):
        return events, stats
    try:
        with open(kb_path, "rb") as f:
            text = f.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        # 离线评价可继续使用预测归档，但不能假装 KB 为空或损坏行不存在。
        stats["encoding_errors"] += 1
        stats["load_error"] = str(e)
        return events, stats
    for line in text.splitlines():
            if not line.strip():
                continue
            stats["lines_seen"] += 1
            try:
                event = json.loads(line)
                if not valid_scalar_record(event):
                    raise ValueError("event has invalid scalar fields")
            except Exception:
                stats["bad_lines"] += 1
                continue
            identity = (
                str(event.get("date") or ""), str(event.get("target_type") or ""),
                target_key(event), str(event.get("advice_direction") or ""),
                json.dumps(event.get("signals", {}), sort_keys=True, ensure_ascii=False),
            )
            if identity in identities:
                stats["duplicate_events"] += 1
            else:
                identities.add(identity)
            # 保留每条原始事件作为收益候选；同值不会重复计数，异值由
            # resolve_returns 标记冲突，避免首条/末条决定统计结果。
            events.append(event)
    stats["unique_events"] = len(identities)
    stats["valid_events"] = len(events)
    return events, stats


def record_code(record):
    target_type = record.get("target_type") or "other"
    if target_type not in ("stock", "index"):
        return ""
    return target_key(record)[1] if target_key(record)[1].startswith("code:") else ""


def target_aliases(record):
    """代码索引 + 精确名称索引。

    查询时先比较双方代码：双方都有代码且不同则直接不匹配，不能走名称别名。
    """
    target_type = record.get("target_type") or "other"
    if target_type not in ("stock", "index"):
        return []
    aliases = []
    code_key = record_code(record)
    if code_key:
        aliases.append((target_type, code_key))
    name = _clean_name(record.get("target"))
    if name:
        aliases.append((target_type, f"name:{name}"))
    return list(dict.fromkeys(aliases))


def build_return_index(events, conflict_log=None):
    """收集代码/名称候选收益；冲突在匹配阶段统一判定，避免顺序依赖。"""
    index = {}
    for event in events:
        if not valid_scalar_record(event):
            continue
        date = event.get("date")[:10] if isinstance(event.get("date"), str) else ""
        if not date:
            continue
        values = {}
        for horizon in HORIZONS:
            value = _safe_float(event.get(f"actual_return_{horizon}"))
            if value is not None:
                values[horizon] = value
        if not values:
            continue
        for alias in target_aliases(event):
            candidates = index.setdefault((date, *alias), {})
            for horizon, value in values.items():
                candidates.setdefault(horizon, []).append({
                    "value": value, "code": record_code(event),
                    "record_time": str(event.get("record_time") or ""),
                })
    return index


def resolve_returns(candidates, conflict_log=None, context=None):
    """同一匹配键出现多个不同收益时，该周期标记 conflict 且不参与统计。"""
    resolved = {}
    for horizon, items in (candidates or {}).items():
        values = {item["value"] for item in items}
        if len(values) > 1:
            resolved[horizon] = None
            resolved[f"{horizon}_status"] = "conflict"
            if conflict_log is not None:
                conflict_log.append({**(context or {}), "horizon": horizon,
                                     "values": sorted(values)})
        else:
            resolved[horizon] = items[0]["value"]
            resolved[f"{horizon}_status"] = "matched"
    return resolved


def build_name_code_index(events):
    """记录同日同名称事件出现过的代码，用于阻止同名错配和歧义匹配。"""
    index = defaultdict(set)
    for event in events:
        if not valid_scalar_record(event):
            continue
        date = event.get("date")[:10] if isinstance(event.get("date"), str) else ""
        name = _clean_name(event.get("target"))
        target_type = event.get("target_type")
        code = record_code(event)
        if date and name and target_type in ("stock", "index") and code:
            index[(date, target_type, f"name:{name}")].add(code)
    return index


def _match_returns(pred, date, return_index, name_code_index):
    """返回代码/名称两路候选；是否冲突由 resolve_returns 统一判断。"""
    target_type = pred.get("target_type") or "other"
    pred_code = record_code(pred)
    pred_name = f"name:{_clean_name(pred.get('target'))}" if _clean_name(pred.get("target")) else ""
    aliases = []
    if pred_code:
        aliases.append((date, target_type, pred_code))
        # 同名代码为空，或所有同名事件都属于当前代码时，名称候选可用于
        # 交叉核对；存在其他代码时绝不把名称收益混入。
        same_name_codes = name_code_index.get((date, target_type, pred_name), set()) if pred_name else set()
        if pred_name and (not same_name_codes or same_name_codes == {pred_code}):
            aliases.append((date, target_type, pred_name))
    elif pred_name:
        codes = name_code_index.get((date, target_type, pred_name), set())
        if len(codes) > 1:
            return None
        if len(codes) == 1:
            aliases.append((date, target_type, f"code:{next(iter(codes))}"))
        aliases.append((date, target_type, pred_name))
    else:
        return None

    combined = {}
    for alias in aliases:
        candidates = return_index.get(alias)
        if not candidates:
            continue
        for horizon, items in candidates.items():
            combined.setdefault(horizon, []).extend(items)
    return combined or None


def build_benchmark_index(events):
    """基准收益保留候选；同键异值由 benchmark_value 判定为不可用。"""
    benchmarks = defaultdict(lambda: defaultdict(list))
    for event in events:
        if not valid_scalar_record(event) or event.get("target_type") != "index":
            continue
        code = ""
        raw_code = event.get("code")
        if raw_code:
            code = normalize(raw_code, "index") or ""
        if code not in BENCHMARKS:
            continue
        date = event.get("date")[:10] if isinstance(event.get("date"), str) else ""
        if not date:
            continue
        for horizon in HORIZONS:
            value = _safe_float(event.get(f"actual_return_{horizon}"))
            if value is not None:
                benchmarks[(date, code)][horizon].append(value)
    return benchmarks


def benchmark_value(benchmark_index, date, code, horizon):
    values = (benchmark_index.get((date, code), {}).get(horizon) or [])
    unique = set(values)
    return next(iter(unique)) if len(unique) == 1 else None


def _mean(values):
    return statistics.fmean(values) if values else None


def _summary(records, horizon, benchmark_index=None):
    values = [r["return"] for r in records if r.get("return") is not None]
    dates = sorted({r["date"] for r in records if r.get("return") is not None})
    by_date = defaultdict(list)
    excess_values = []
    excess_dates = defaultdict(list)
    benchmark_missing = 0
    if benchmark_index is not None:
        for record in records:
            if record.get("return") is None:
                continue
            bench_code = record.get("benchmark_code") or "sh000001"
            bench_return = benchmark_value(
                benchmark_index, record["date"], bench_code, horizon
            )
            if bench_return is None:
                benchmark_missing += 1
                continue
            excess = record["return"] - bench_return
            excess_values.append(excess)
            excess_dates[record["date"]].append(excess)
    for record in records:
        if record.get("return") is not None:
            by_date[record["date"]].append(record["return"])
    daily_means = [_mean(v) for v in by_date.values()]
    excess_daily_means = [_mean(v) for v in excess_dates.values()]
    return {
        "samples": len(values),
        "dates": len(dates),
        "mean_return_pct": round(_mean(values), 4) if values else None,
        "median_return_pct": round(statistics.median(values), 4) if values else None,
        "positive_rate_pct": round(sum(v > 0 for v in values) / len(values) * 100, 2) if values else None,
        "date_equal_mean_pct": round(_mean(daily_means), 4) if daily_means else None,
        "benchmark_pairs": len(excess_values),
        "benchmark_missing": benchmark_missing,
        "mean_excess_pct": round(_mean(excess_values), 4) if excess_values else None,
        "date_equal_excess_pct": round(_mean(excess_daily_means), 4) if excess_daily_means else None,
    }


def evaluate_predictions(predictions, events):
    return_conflicts = []
    return_index = build_return_index(events, return_conflicts)
    name_code_index = build_name_code_index(events)
    benchmark_index = build_benchmark_index(events)
    rows = []
    unmatched = defaultdict(int)
    for pred in predictions:
        if not valid_scalar_record(pred):
            unmatched["invalid_prediction_record"] += 1
            continue
        date = pred.get("date")[:10] if isinstance(pred.get("date"), str) else ""
        key = target_key(pred)
        base = {
            "prediction_id": pred.get("_uid") or prediction_uid(pred),
            "date": date,
            "channel": pred.get("channel") or "unknown",
            "blogger": pred.get("blogger") or "unknown",
            "intent": pred.get("intent", "other"),
            "direction": pred.get("direction", "unknown"),
            "source_role": "secondary_merged" if pred.get("channel") == "merged" else "original_kol",
            "target_type": pred.get("target_type") or "other",
            "target": pred.get("target") or "",
            "code": pred.get("code") or "",
        }
        if not date or not key[1]:
            unmatched["missing_date_or_target"] += 1
            for horizon in HORIZONS:
                rows.append({**base, "horizon": horizon, "return": None,
                             "excess": None, "match_status": "unmatched_target"})
            continue
        candidates = _match_returns(pred, date, return_index, name_code_index)
        returns = resolve_returns(
            candidates, return_conflicts,
            {"date": date, "target": base["target"], "code": base["code"]},
        ) if candidates else None
        if not returns:
            unmatched["no_matching_signal_event"] += 1
        for horizon in HORIZONS:
            value = returns.get(horizon) if returns else None
            if returns and returns.get(f"{horizon}_status") == "conflict":
                status = "conflict"
                unmatched[f"conflict_{horizon}_return"] += 1
            else:
                status = "matched" if value is not None else (
                    "return_not_ready" if returns else "no_return_event"
                )
            if value is None and returns and status != "conflict":
                unmatched[f"missing_{horizon}_return"] += 1
            bench_code = "sh000300" if base["target_type"] == "index" and str(base["code"]).endswith("000300") else "sh000001"
            bench = benchmark_value(benchmark_index, date, bench_code, horizon)
            excess = value - bench if value is not None and bench is not None else None
            rows.append({**base, "horizon": horizon, "return": value,
                         "benchmark_code": bench_code, "benchmark_return": bench,
                         "excess": excess, "match_status": status})

    groups = []
    group_values = defaultdict(list)
    for row in rows:
        group_values[("overall", "all", row["horizon"])].append(row)
        for field in ("source_role", "channel", "blogger", "intent", "direction"):
            group_values[(field, row[field], row["horizon"])].append(row)
    for (field, value, horizon), records in sorted(group_values.items(), key=lambda x: (x[0][0], str(x[0][1]), x[0][2])):
        matched = [r for r in records if r.get("return") is not None]
        summary = _summary(matched, horizon, benchmark_index)
        groups.append({
            "group_type": field,
            "group_value": value,
            "horizon": horizon,
            "prediction_rows": len(records),
            "matched_predictions": len(matched),
            "coverage_pct": round(len(matched) / len(records) * 100, 2) if records else 0,
            **summary,
        })

    metadata = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "method_version": "offline_prediction_join_v1",
        "return_definition": "预测日后首根日K开盘买入，第1/5根日K收盘卖出；来自现有知识库，未扣费用和滑点",
        "limitations": [
            "同一日期、同一行业的多个标的高度相关且不独立，样本数不等于独立交易数。",
            "仅能连接进入动量分析且已有收益的标的，存在选择偏差和未覆盖偏差。",
            "上证/沪深300只是宽基代理，未做行业、市值、风格和Beta中性调整，超额不等于选股Alpha。",
            "归档预测可能包含复盘、提及和条件观察；分组结果不等于实际交易收益。",
            "基准收益缺失时不计算超额收益，不能把缺失当作0。",
            "历史结果不代表未来，不构成自动调权或盈利证明。",
        ],
        "unmatched": dict(unmatched),
        "return_value_conflicts": len(return_conflicts),
        "return_value_conflict_samples": return_conflicts[:20],
        "benchmark_coverage": {
            code: len({date for date, c in benchmark_index if c == code})
            for code in BENCHMARKS
        },
        "benchmark_conflicts": sum(
            1 for by_horizon in benchmark_index.values()
            for values in by_horizon.values() if len(set(values)) > 1
        ),
    }
    return {"metadata": metadata, "groups": groups, "rows": rows}


def write_outputs(result, output_dir="state/evaluation", stamp=None):
    os.makedirs(output_dir, exist_ok=True)
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join(output_dir, f"source_evaluation_{stamp}.json")
    csv_path = os.path.join(output_dir, f"source_evaluation_{stamp}.csv")
    rows_path = os.path.join(output_dir, f"prediction_returns_{stamp}.csv")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    group_fields = [
        "group_type", "group_value", "horizon", "prediction_rows", "matched_predictions",
        "coverage_pct", "samples", "dates", "mean_return_pct", "median_return_pct",
        "positive_rate_pct", "date_equal_mean_pct", "benchmark_pairs",
        "benchmark_missing", "mean_excess_pct", "date_equal_excess_pct",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=group_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(result["groups"])
    row_fields = [
        "prediction_id", "date", "source_role", "channel", "blogger", "intent", "direction",
        "target_type", "target", "code", "horizon", "return", "benchmark_code",
        "benchmark_return", "excess", "match_status",
    ]
    with open(rows_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(result["rows"])
    return json_path, csv_path, rows_path


def format_summary(result, top=12):
    lines = ["离线来源/信号评价（不是实盘收益报告）"]
    groups = result["groups"]
    for role, label in (("original_kol", "原始KOL"), ("secondary_merged", "综合二手引用"), ("all", "全部归档")):
        rows = [g for g in groups if g["horizon"] in HORIZONS and (
            g["group_value"] == role if role != "all" else g["group_type"] == "overall"
        )]
        if not rows:
            continue
        lines.append(f"[{label}]")
        for group in rows:
            lines.append(
                f"  {group['horizon']}: 归档{group['prediction_rows']}条，"
                f"有收益{group['matched_predictions']}条（覆盖{group['coverage_pct']}%），"
                f"覆盖{group['dates']}个日期；均值{group['mean_return_pct']}%，"
                f"日期等权{group['date_equal_mean_pct']}%，"
                f"正收益{group['positive_rate_pct']}%"
            )
            if group["benchmark_pairs"]:
                lines.append(
                    f"    基准配对{group['benchmark_pairs']}条，平均超额"
                    f"{group['mean_excess_pct']}%，日期等权超额{group['date_equal_excess_pct']}%；"
                    f"基准缺失{group['benchmark_missing']}条"
                )
            else:
                lines.append(f"    基准收益不足，未计算超额；缺失{group['benchmark_missing']}条")
    lines.append("  注意：同日期标的不独立、存在选择偏差、未扣交易成本；不能据此自动调权或宣称盈利。")
    return "\n".join(lines)


def run_evaluation(archive_dir="archive", kb_path="state/signal_kb.jsonl",
                   output_dir="state/evaluation", write=True):
    predictions, prediction_stats = load_prediction_records(archive_dir)
    events, event_stats = load_signal_events(kb_path)
    result = evaluate_predictions(predictions, events)
    result["metadata"]["prediction_stats"] = prediction_stats
    result["metadata"]["event_stats"] = event_stats
    paths = write_outputs(result, output_dir) if write else None
    return result, paths


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线评价 KOL 来源与信号收益，不访问网络")
    parser.add_argument("--archive", default="archive", help="归档目录，默认 archive")
    parser.add_argument("--kb", default=os.path.join("state", "signal_kb.jsonl"), help="信号 JSONL 路径")
    parser.add_argument("--output", default=os.path.join("state", "evaluation"), help="输出目录")
    parser.add_argument("--no-write", action="store_true", help="只打印摘要，不写文件")
    args = parser.parse_args(argv)
    result, paths = run_evaluation(args.archive, args.kb, args.output, write=not args.no_write)
    print(format_summary(result))
    if paths:
        for path in paths:
            print(f"已输出: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
