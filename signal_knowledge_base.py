"""
信号-胜率知识库模块

长期统计"动量信号 + KOL共识 + 市场环境 → 实际涨跌"的组合胜率，
为未来决策提供历史经验参考。

数据结构：
    signal_kb.jsonl  - 每行一个信号事件记录
    {
        "date": "2025-06-18",
        "target": "创业板指",
        "target_type": "index",
        "code": "sz399006",
        "signals": {
            "momentum": {"trend": "上涨", "breakout": "20日新高突破", "rsi": 65, "macd": "金叉"},
            "kol_consensus": {"bullish": 3, "bearish": 1, "neutral": 0, "consensus_direction": "bullish"},
            "market_env": {"temperature": 65, "limit_up": 50, "north_flow": 30}
        },
        "advice_direction": "bullish",
        "actual_return_1d": 1.2,
        "actual_return_5d": 3.5,
        "is_correct_1d": true,
        "is_correct_5d": true
    }

使用方式：
    1. record_signal_event() - 每日分析后记录信号事件
    2. update_signal_outcomes() - 回填历史信号的实际收益
    3. get_signal_winrate_stats() - 查询特定信号组合的历史胜率
    4. format_kb_summary_for_prompt() - 格式化知识库摘要注入LLM
"""

import json
import math
import os
import re
import tempfile
from datetime import datetime, timedelta

from market_symbols import normalize
from prediction_recorder import normalize_prediction


KB_FILE = os.path.join("state", "signal_kb.jsonl")


def record_signal_event(date_str, target, target_type, code, signals, advice_direction,
                        market_advice_direction=None):
    """记录一个信号事件。

    advice_direction 是标的级方向；market_advice_direction 单独保存整篇计划方向。
    旧调用不传市场方向时保持 None，不反向填充为个股建议。
    """
    code = normalize(code, target_type if target_type in ("index", "stock") else None) or code
    event = {
        "date": date_str,
        "target": target,
        "target_type": target_type,
        "code": code,
        "signals": signals,
        "advice_direction": advice_direction if advice_direction in (
            "bullish", "bearish", "neutral", "mixed", "unknown") else "unknown",
        "market_advice_direction": market_advice_direction,
        "schema_version": 2,
        "actual_return_1d": None,
        "actual_return_5d": None,
        "is_correct_1d": None,
        "is_correct_5d": None,
        "record_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    
    try:
        with open(KB_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        print(f"记录信号事件失败: {e}")
        return False


def _valid_kb_event(event):
    if not isinstance(event, dict):
        return False
    for field in ("date", "target", "target_type", "code", "advice_direction", "record_time"):
        if isinstance(event.get(field), (list, dict, tuple, set)):
            return False
    return True


def _event_date(event):
    value = event.get("date")
    if not isinstance(value, str):
        return ""
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def load_all_events():
    """加载所有信号事件
    
    Returns:
        list: 信号事件列表
    """
    if not os.path.exists(KB_FILE):
        return []
    
    events = []
    invalid_lines = []
    encoding_error = False
    try:
        # 先完整解码再解析；UnicodeDecodeError 时不能只保留已读前缀后重写。
        with open(KB_FILE, "rb") as f:
            text = f.read().decode("utf-8")
        for line_no, line in enumerate(text.splitlines(), 1):
            raw = line.strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
                if not _valid_kb_event(event):
                    raise ValueError("event has invalid scalar fields")
                events.append(event)
            except (json.JSONDecodeError, ValueError):
                invalid_lines.append(line_no)
    except UnicodeDecodeError as e:
        encoding_error = True
        print(f"信号知识库不是有效 UTF-8，禁止回填重写: {e}")
    except Exception as e:
        print(f"加载信号知识库失败: {e}")
        encoding_error = True

    if invalid_lines or encoding_error:
        # 不静默丢弃坏行；回填需要原子重写时必须先拒绝，由人工修复。
        if invalid_lines:
            print(f"警告: 信号知识库有 {len(invalid_lines)} 行无法解析: {invalid_lines[:10]}")
        for event in events:
            event["_kb_has_invalid_lines"] = True
        if encoding_error:
            # 即使解码失败没有已解析事件，也给调用方一个明确的阻断标记。
            events.append({"_kb_has_invalid_lines": True, "_kb_unreadable": True})

    return events


def update_signal_outcomes():
    """回填历史信号的实际收益

    遍历所有未回填的信号事件，获取实际收益并更新。
    行情抓取走 backtest_analyzer → index_kline 本地持久缓存（与历史K线下载工具共用
    D:/work/quant/stock_data/csv：本地已覆盖就直接读盘、缺口才按日增量补齐，
    事件里已存的 code 直接使用，不再做"名称→代码"全市场解析），每条事件最多查 1日+5日 两次。
    逐条打印进度与耗时，便于观察（历史上曾无任何日志白跑 39 分钟）。

    Returns:
        int: 更新的事件数量
    """
    events = load_all_events()
    if not events:
        return 0
    if any(event.get("_kb_has_invalid_lines") for event in events):
        print("知识库存在无法解析的原始行，已禁止回填重写；请先备份并人工修复这些行。")
        return 0

    # 延迟导入避免循环依赖
    from backtest_analyzer import get_actual_performance

    import time as _tm
    t_start = _tm.time()

    def _days_since(dstr):
        try:
            return (datetime.now() - datetime.strptime(dstr, "%Y-%m-%d")).days
        except Exception:
            return 0

    # 按实际收益字段判断待办；unknown 没有对错标签，但收益仍需回填一次。
    pending = []
    for event in events:
        if not (event.get("target") and event.get("target_type") in ("index", "stock")):
            continue
        days = _days_since(event.get("date", ""))
        needs_1d = event.get("actual_return_1d") is None and days >= 1
        needs_5d = event.get("actual_return_5d") is None and days >= 5
        if needs_1d or needs_5d:
            pending.append(event)
    if not pending:
        print("没有待回填的历史信号事件")
        return 0
    print(f"开始回填 {len(pending)} 条信号事件的实际收益（1日/5日）...")

    updated = 0
    for i, event in enumerate(pending, 1):
        pred_date = event.get("date", "")
        target = event.get("target", "")
        target_type = event.get("target_type", "")
        code = event.get("code", "")

        days_since = _days_since(pred_date)
        r1 = r5 = None

        # 计算1日收益（已成功回填的不重复请求）
        if days_since >= 1 and event.get("actual_return_1d") is None:
            actual_1d = get_actual_performance(target, target_type, pred_date,
                                               horizon=1, code=code)
            if actual_1d:
                event["actual_return_1d"] = actual_1d["return_pct"]
                event["is_correct_1d"] = _check_correct(event.get("advice_direction"), actual_1d["return_pct"])
                r1 = actual_1d["return_pct"]

        # 计算5日收益
        if days_since >= 5 and event.get("actual_return_5d") is None:
            actual_5d = get_actual_performance(target, target_type, pred_date,
                                               horizon=5, code=code)
            if actual_5d:
                event["actual_return_5d"] = actual_5d["return_pct"]
                event["is_correct_5d"] = _check_correct(event.get("advice_direction"), actual_5d["return_pct"])
                r5 = actual_5d["return_pct"]

        if r1 is not None or r5 is not None:
            updated += 1

        print(f"  [{i}/{len(pending)}] {pred_date} {target_type}:{target}({code or '—'}) "
              f"1d={f'{r1:+.2f}%' if r1 is not None else '—'} "
              f"5d={f'{r5:+.2f}%' if r5 is not None else '—'}")

    # 原子重写 JSONL，避免回填中断损坏全部历史事件。
    if updated > 0:
        tmp_path = None
        try:
            directory = os.path.dirname(os.path.abspath(KB_FILE)) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".signal_kb_", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for event in events:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, KB_FILE)
            print(f"已更新 {updated} 条信号事件的实际收益（总耗时 {_tm.time() - t_start:.0f}s）")
        except Exception as e:
            print(f"保存信号知识库失败: {e}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    else:
        print(f"没有可判定的收益结果（总耗时 {_tm.time() - t_start:.0f}s）")

    return updated


def _finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if isinstance(value, bool) or not math.isfinite(number):
        return None
    return number


def _check_correct(advice_direction, actual_return):
    """白名单方向才产生布尔对错；None/unknown/mixed 均不进入胜率分母。"""
    if advice_direction == "bullish":
        return actual_return > 0
    if advice_direction == "bearish":
        return actual_return < 0
    if advice_direction == "neutral":
        return abs(actual_return) < 1
    return None


def parse_market_advice_direction(text):
    """解析明确的当日总决策，避免复盘段落或结构 No-Go 覆盖整体方向。

    优先报告开头的核心/总决策；只有开头缺失时才搜索“最终裁决/最终决策”。
    无法确定时返回 unknown，不根据全文关键词猜测。
    """
    lines = str(text or "").splitlines()

    def parse_line(line):
        # 去掉 Markdown 强调符，保留原始中英文括号内容。
        clean = line.replace("**", "").replace("__", "").strip()
        # “总决策（Go/No-Go）”或“Go/No-Go（待选择）”都是未选择标题。
        if re.search(r"No[-\s]?Go\s*/\s*Go|Go\s*/\s*No[-\s]?Go", clean, re.I):
            return None
        if "待选择" in clean:
            return "pending"
        # “若满足则Go，否则No-Go”是条件预案，不是已作出的总决策。
        if re.search(r"(若|如果|假如|否则|前提是)", clean):
            return None
        payload = clean
        colon = re.search(r"[:：]", clean)
        if colon and any(key in clean[:colon.start()] for key in (
            "一句话", "决策", "裁决", "结论"
        )):
            payload = clean[colon.end():]
        match = re.search(r"(?<![A-Za-z])(No[-\s]?Go|Go)(?![A-Za-z])", payload, re.I)
        if match:
            normalized = re.sub(r"\s+", "-", match.group(1).lower())
            return "bearish" if normalized in ("no-go", "nogo") else "bullish"
        if any(word in payload for word in ("看空", "做空", "防守空仓", "全面回避")):
            return "bearish"
        if any(word in payload for word in ("看多", "做多", "结构性进攻", "条件式参与")):
            return "bullish"
        return None

    decision_keys = ("一句话", "总决策", "核心裁决", "决策定位", "最终裁决",
                     "最终决策", "Go/No-Go裁决")
    for idx, line in enumerate(lines):
        late_heading = bool(re.search(
            r"^\s*#{0,6}\s*(?:最终)?(?:总决策|最终Go/No-Go裁决)", line
        ))
        if idx >= 12 and not late_heading and not any(
            k in line for k in ("最终裁决", "最终决策")
        ):
            continue
        if not any(key in line for key in decision_keys):
            continue
        # 复盘段常写“昨日/昨天总决策 No-Go”；若同句有明确“今日”，只看今日之后。
        if re.search(r"(昨日|昨天|前日|上一交易日|上个交易日|此前|历史)", line):
            today_matches = list(re.finditer(r"今日|今天|当日", line))
            if today_matches:
                line = line[today_matches[-1].start():]
            else:
                continue
        direction = parse_line(line)
        if direction == "pending":
            continue
        if direction:
            return direction
        # 兼容标题与明确结论分行；只向后看两行，不扫描整个正文。
        for following in lines[idx + 1:idx + 3]:
            if not following.strip() or following.lstrip().startswith("#"):
                continue
            direction = parse_line(following)
            if direction == "pending":
                break
            if direction:
                return direction
            break
    return "unknown"


def _clean_name(value):
    return re.sub(r"[\s\-—_（）()【】\[\]]", "", str(value or "")).upper()


def _prediction_code(pred):
    target_type = pred.get("target_type")
    code = pred.get("code")
    if code:
        normalized = normalize(code, target_type if target_type in ("index", "stock") else None)
        if normalized:
            return normalized
    match = re.search(r"(?<!\d)\d{6}(?!\d)", str(pred.get("target") or ""))
    if match:
        return normalize(match.group(0), target_type if target_type in ("index", "stock") else None)
    return ""


def _same_target(pred, target):
    """代码优先；无有效代码时使用规范化名称，避免仅凭子串误匹配。"""
    pred_type = pred.get("target_type")
    target_type = target.get("target_type")
    if pred_type and target_type and pred_type != target_type:
        # 000001 可同时是上证指数与平安银行；板块也不能与个股混配。
        return False
    pred_code = _prediction_code(pred)
    target_code = _prediction_code(target)
    if pred_code and target_code:
        return pred_code == target_code
    # 双方都有代码且不同的时候，即使名称相同也不能回退匹配；
    # 只有至少一方缺代码的旧记录，才允许精确名称匹配。
    pred_name = _clean_name(pred.get("target"))
    target_name = _clean_name(target.get("target"))
    return bool(pred_name and target_name and pred_name == target_name)


def _record_key(pred):
    prediction_id = pred.get("prediction_id")
    if prediction_id:
        return str(prediction_id)
    return "|".join([
        str(pred.get("channel") or ""), str(pred.get("blogger") or ""),
        str(pred.get("date") or ""), str(pred.get("target") or ""),
        str(pred.get("direction") or ""), str(pred.get("reason") or ""),
    ])


def _source_votes(predictions, target=None):
    """每个平台+作者只投一票；方向冲突的来源记为 mixed。"""
    target_code = _prediction_code(target) if target is not None else ""
    ambiguous_name = False
    if target is not None:
        target_name = _clean_name(target.get("target"))
        same_name_codes = set()
        for raw in predictions or []:
            if not isinstance(raw, dict):
                continue
            candidate = normalize_prediction(raw)
            if candidate.get("channel") == "merged" or candidate.get("intent") in ("recap", "mention"):
                continue
            if candidate.get("target_type") != target.get("target_type"):
                continue
            if _clean_name(candidate.get("target")) == target_name:
                code = _prediction_code(candidate)
                if code:
                    same_name_codes.add(code)
        if not target_code and len(same_name_codes) > 1:
            return []
        # 目标有代码时，其他同名代码证明名称回退有歧义；缺码名称票不得混入。
        ambiguous_name = any(code != target_code for code in same_name_codes)

    votes = {}
    for raw in predictions or []:
        if not isinstance(raw, dict):
            continue
        pred = normalize_prediction(raw)
        if pred.get("channel") == "merged" or pred.get("intent") in ("recap", "mention"):
            continue
        if target is not None and not _same_target(pred, target):
            continue
        if target is not None and ambiguous_name and not _prediction_code(pred):
            continue
        source = (str(pred.get("channel") or ""), str(pred.get("blogger") or ""))
        if not source[1]:
            source = ("prediction", _record_key(pred))
        vote = votes.setdefault(source, {
            "channel": source[0], "blogger": source[1],
            "directions": set(), "prediction_ids": set(),
            "intent": pred.get("intent", "other"),
            "horizon": pred.get("horizon", "unknown"),
        })
        vote["directions"].add(pred.get("direction", "unknown"))
        if pred.get("prediction_id"):
            vote["prediction_ids"].add(pred["prediction_id"])

    result = []
    for vote in votes.values():
        directions = vote["directions"]
        direction = next(iter(directions)) if len(directions) == 1 else "mixed"
        result.append({
            "channel": vote["channel"],
            "blogger": vote["blogger"],
            "direction": direction,
            "directions": sorted(directions),
            "prediction_ids": sorted(vote["prediction_ids"]),
            "intent": vote["intent"],
            "horizon": vote["horizon"],
        })
    return result


def _consensus_from_votes(votes):
    counts = {"bullish": 0, "bearish": 0, "neutral": 0}
    mixed_count = 0
    unknown_count = 0
    for vote in votes:
        if vote["direction"] in counts:
            counts[vote["direction"]] += 1
        elif vote["direction"] == "unknown":
            unknown_count += 1
        else:
            mixed_count += 1
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)
    if ranked[0][1] == 0:
        direction = "mixed" if mixed_count else "unknown"
    elif ranked[0][1] > ranked[1][1]:
        direction = ranked[0][0]
    else:
        direction = "mixed"
    return direction, counts, mixed_count, unknown_count


def build_target_consensus(target, predictions):
    """返回该标的自己的来源计数，不再使用全市场观点计数。"""
    sources = _source_votes(predictions, target=target)
    direction, counts, mixed_count, unknown_count = _consensus_from_votes(sources)
    return {
        "direction": direction,
        "counts": counts,
        "mixed_source_count": mixed_count,
        "unknown_source_count": unknown_count,
        "source_count": len(sources),
        "sources": sources,
        "method": "one_vote_per_channel_author_v1",
    }


def get_signal_winrate_stats(signal_type=None, signal_value=None, lookback_days=90):
    """查询特定信号组合的历史胜率
    
    Args:
        signal_type: 信号类型，如 'momentum.breakout' / 'kol_consensus.consensus_direction' / 'market_env.temperature'
        signal_value: 信号值，如 '20日新高突破' / 'bullish' / None（表示不筛选）
        lookback_days: 回溯天数
    
    Returns:
        dict: 胜率统计
    """
    events = load_all_events()
    if not events:
        return None
    
    cutoff_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    
    matched = []
    for event in events:
        if not _valid_kb_event(event) or _event_date(event) < cutoff_date:
            continue

        if signal_type:
            # 解析嵌套key
            keys = signal_type.split(".")
            value = event.get("signals", {})
            for k in keys:
                if isinstance(value, dict):
                    value = value.get(k)
                else:
                    value = None
                    break
            
            if value is None:
                continue
            if signal_value is not None and str(value) != str(signal_value):
                continue
        
        # 只统计明确方向且有实际数值收益的事件；现场重算，不信任旧布尔标签。
        if event.get("advice_direction") not in ("bullish", "bearish", "neutral"):
            continue
        return_1d = _finite_number(event.get("actual_return_1d"))
        correct_1d = _check_correct(event["advice_direction"], return_1d) if return_1d is not None else None
        if correct_1d is not None:
            event["_correct_1d_current"] = correct_1d
            matched.append(event)

    if not matched:
        return None

    correct_1d_count = sum(1 for e in matched if e["_correct_1d_current"])
    valid_5d = []
    for event in matched:
        return_5d = _finite_number(event.get("actual_return_5d"))
        correct_5d = _check_correct(event["advice_direction"], return_5d) if return_5d is not None else None
        if correct_5d is not None:
            event["_correct_5d_current"] = correct_5d
            valid_5d.append(event)

    avg_return_1d = sum(_finite_number(e["actual_return_1d"]) for e in matched) / len(matched)
    avg_return_5d = (sum(_finite_number(e["actual_return_5d"]) for e in valid_5d)
                     / len(valid_5d) if valid_5d else None)

    return {
        "total_count": len(matched),
        "winrate_1d": round(correct_1d_count / len(matched) * 100, 1),
        "winrate_5d": round(sum(1 for e in valid_5d if e["_correct_5d_current"]) / len(valid_5d) * 100, 1) if valid_5d else None,
        "avg_return_1d": round(avg_return_1d, 2),
        "avg_return_5d": round(avg_return_5d, 2) if avg_return_5d is not None else None,
        "sample_5d": len(valid_5d),
    }


def format_kb_summary_for_prompt(lookback_days=90):
    """格式化信号知识库摘要，供注入LLM prompt
    
    统计各类信号组合的历史胜率，让LLM知道哪些信号更可靠。
    
    Args:
        lookback_days: 回溯天数
    
    Returns:
        str: 格式化的知识库摘要文本
    """
    events = load_all_events()
    if not events or len(events) < 5:
        return ""
    
    lines = []
    lines.append("【信号-胜率知识库摘要（历史经验参考）】")
    lines.append("-" * 50)
    
    # 1. 整体胜率
    overall = get_signal_winrate_stats(lookback_days=lookback_days)
    if overall:
        lines.append(f"  整体统计（近{lookback_days}天）: 样本{overall['total_count']}条 | "
                    f"1日胜率{overall['winrate_1d']}% | 5日胜率{overall['winrate_5d']}% | "
                    f"平均1日收益{overall['avg_return_1d']}%")
    
    # 2. 按建议方向统计
    for direction in ["bullish", "bearish", "neutral"]:
        dir_events = []
        for event in events:
            if not _valid_kb_event(event) or event.get("advice_direction") != direction:
                continue
            actual_return = _finite_number(event.get("actual_return_1d"))
            correct = _check_correct(direction, actual_return) if actual_return is not None else None
            if correct is None:
                continue
            if _event_date(event) >= (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d"):
                event["_correct_1d_current"] = correct
                dir_events.append(event)
        if dir_events:
            correct = sum(1 for e in dir_events if e["_correct_1d_current"])
            winrate = correct / len(dir_events) * 100
            dir_label = {"bullish": "看多", "bearish": "看空", "neutral": "中性"}[direction]
            lines.append(f"  {dir_label}建议: 样本{len(dir_events)}条 | 1日胜率{winrate:.1f}%")
    
    # 3. 按突破信号统计
    breakout_signals = set()
    for event in events:
        if not _valid_kb_event(event):
            continue
        signals = event.get("signals")
        momentum = signals.get("momentum") if isinstance(signals, dict) else None
        bo = momentum.get("breakout") if isinstance(momentum, dict) else None
        if isinstance(bo, (str, int, float)) and bo:
            breakout_signals.add(bo)
    
    for bo in list(breakout_signals)[:5]:
        stats = get_signal_winrate_stats("momentum.breakout", bo, lookback_days)
        if stats and stats["total_count"] >= 3:
            lines.append(f"  突破信号「{bo}」: 样本{stats['total_count']}条 | 1日胜率{stats['winrate_1d']}%")
    
    # 4. 按KOL共识方向统计
    for direction in ["bullish", "bearish", "neutral"]:
        stats = get_signal_winrate_stats("kol_consensus.consensus_direction", direction, lookback_days)
        if stats and stats["total_count"] >= 3:
            dir_label = {"bullish": "看多共识", "bearish": "看空共识", "neutral": "中性共识"}[direction]
            lines.append(f"  KOL{dir_label}: 样本{stats['total_count']}条 | 1日胜率{stats['winrate_1d']}%")
    
    # 5. 按市场温度统计
    temp_events = []
    for event in events:
        if not _valid_kb_event(event):
            continue
        if event.get("advice_direction") not in ("bullish", "bearish", "neutral"):
            continue
        signals = event.get("signals")
        market_env = signals.get("market_env") if isinstance(signals, dict) else None
        if not isinstance(market_env, dict) or market_env.get("temperature") is None:
            continue
        temperature = _finite_number(market_env.get("temperature"))
        actual_return = _finite_number(event.get("actual_return_1d"))
        if temperature is None or actual_return is None:
            continue
        # 不信旧布尔标签，按当前白名单方向和实际收益重新判断。
        event["_correct_1d_current"] = _check_correct(event["advice_direction"], actual_return)
        event["_market_temperature"] = temperature
        if event["_correct_1d_current"] is None:
            continue
        if _event_date(event) >= (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d"):
            temp_events.append(event)
    if temp_events:
        hot = [e for e in temp_events if e["_market_temperature"] >= 60]
        cold = [e for e in temp_events if e["_market_temperature"] < 40]
        if hot:
            hot_correct = sum(1 for e in hot if e["_correct_1d_current"])
            lines.append(f"  高温环境(>=60°): 样本{len(hot)}条 | 1日胜率{hot_correct/len(hot)*100:.1f}%")
        if cold:
            cold_correct = sum(1 for e in cold if e["_correct_1d_current"])
            lines.append(f"  低温环境(<40°): 样本{len(cold)}条 | 1日胜率{cold_correct/len(cold)*100:.1f}%")
    
    lines.append("-" * 50)
    lines.append("提示：请参考上述历史胜率数据，对当前信号组合的可靠性进行评估。")
    
    return "\n".join(lines)


def _eligible_target_predictions(predictions):
    """综合报告是二手引用；复盘和仅提及也不是当前标的建议。"""
    result = []
    for raw in predictions or []:
        if not isinstance(raw, dict):
            continue
        pred = normalize_prediction(raw)
        if pred.get("channel") == "merged":
            continue
        if pred.get("intent") in ("recap", "mention"):
            continue
        result.append(pred)
    return result


def _global_consensus(predictions):
    votes = _source_votes(predictions)
    direction, counts, mixed_count, unknown_count = _consensus_from_votes(votes)
    return {
        **counts,
        "mixed": mixed_count,
        "unknown": unknown_count,
        "source_count": len(votes),
        "consensus_direction": direction,
        "method": "one_vote_per_channel_author_v1",
    }


def extract_signals_from_analysis(momentum_results, kol_predictions, market_breadth_data,
                                  advice_direction=None, market_advice_direction=None):
    """提取每个动量标的的行情信号和其自身的 KOL 来源证据。

    advice_direction 为兼容旧调用保留，视作 market_advice_direction；
    它不会再被复制成每个标的的 advice_direction。
    """
    events = []
    if not momentum_results:
        return events

    predictions = _eligible_target_predictions(kol_predictions)
    market_direction = market_advice_direction or advice_direction
    global_consensus = _global_consensus(predictions)
    market_env = {}
    if isinstance(market_breadth_data, dict):
        market_env = {
            "temperature": market_breadth_data.get("temperature"),
            "temperature_available_components": market_breadth_data.get("available_components"),
            "temperature_is_calibrated": market_breadth_data.get("is_calibrated", False),
            "limit_up": market_breadth_data.get("limit_up_count"),
        }

    date_str = momentum_results.get("analysis_date", datetime.now().strftime("%Y-%m-%d"))
    seen_targets = set()
    for target_type, collection in (("stock", "stocks"), ("index", "indices")):
        for item in momentum_results.get(collection, []) or []:
            if not isinstance(item, dict):
                continue
            target = {
                "name": item.get("name", ""),
                "target": item.get("name", ""),
                "target_type": target_type,
                "code": item.get("code", ""),
            }
            target_code = _prediction_code(target)
            target_key = (target_type, target_code or _clean_name(target["target"]))
            if target_key in seen_targets:
                continue
            seen_targets.add(target_key)

            factors = item.get("momentum_factors", {}) or {}
            trend = factors.get("trend_strength") or {}
            breakout = factors.get("breakout") or {}
            technical = factors.get("technical_indicators") or {}
            target_consensus = build_target_consensus(target, predictions)
            signals = {
                "momentum": {
                    "trend": trend.get("trend_direction"),
                    "breakout": breakout.get("breakout_signal"),
                    "rsi": technical.get("rsi_14"),
                    "macd": technical.get("macd_signal"),
                },
                "kol_consensus": target_consensus,
                "market_kol_consensus": global_consensus,
                "market_env": market_env,
            }
            events.append({
                "date": date_str,
                "target": target["name"],
                "target_type": target_type,
                "code": item.get("code", ""),
                "signals": signals,
                "advice_direction": target_consensus["direction"],
                "market_advice_direction": market_direction,
            })
    return events


def record_signals_from_analysis(momentum_results, kol_predictions, market_breadth_data,
                                 advice_direction=None, market_advice_direction=None):
    """记录信号事件；单条写入失败不影响其余事件和主分析。"""
    events = extract_signals_from_analysis(
        momentum_results, kol_predictions, market_breadth_data,
        advice_direction=advice_direction,
        market_advice_direction=market_advice_direction,
    )

    count = 0
    for event in events:
        try:
            if record_signal_event(
                event["date"], event["target"], event["target_type"],
                event["code"], event["signals"], event["advice_direction"],
                market_advice_direction=event.get("market_advice_direction"),
            ):
                count += 1
        except Exception as e:
            print(f"记录单条信号失败 {event.get('target')}: {e}")

    if count > 0:
        print(f"已记录 {count} 条信号事件到知识库")

    return count


if __name__ == "__main__":
    # 更新历史信号的实际收益
    updated = update_signal_outcomes()
    print(f"更新了 {updated} 条信号事件")
    
    # 打印知识库摘要
    summary = format_kb_summary_for_prompt()
    if summary:
        print(summary)
    else:
        print("知识库为空或样本不足")
