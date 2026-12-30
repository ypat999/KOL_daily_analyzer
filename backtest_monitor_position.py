#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按建议仓位比例回测历史价格警报。

正买：买入/加仓/建仓，至X%按目标组合权重补差额，直接买入X%按总资产新增。
反买：卖出已有仓位；卖出后下跌为避免亏损，上涨为错过上涨。
同时提供每10万元持仓的标准化卖出与历史实际持仓两种口径。

行情触发和K线缓存复用 backtest_monitor_params.py。
"""

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

import backtest_monitor_params as base
from market_symbols import is_etf_code, strip_prefix

BASE_DIR = base.BASE_DIR
ARCHIVE_DIR = base.ARCHIVE_DIR
OUT_DIR = BASE_DIR / "data" / "backtest_results"
TOTAL_ASSETS = 470_000.0
STD_POSITION = 100_000.0
INDEX_ETF = {
    "000300": "sh510300",
    "000688": "sh588000",
    "000905": "sh510500",
    "399006": "sz159915",
    "000016": "sh510050",
}
ETF_NAME_CODE = {
    "沪深300": "sh510300",
    "科创50": "sh588000",
    "中证500": "sh510500",
    "创业板": "sz159915",
}
NEUTRAL_RE = re.compile(r"不加仓|不追加|不买入|停止.*买入|取消.*买入|暂停.*买入|持有不加|持有不予|不追高|不予追高|持有底仓不动|持有（不追加）|持有\(不追加\)")
GROUP_RE = re.compile(r"总仓位|全仓|进攻仓|宽基类|创业板相关|科技仓|方向性持仓|科技/题材|宽基\+题材|防守ETF|中小盘方向|宽基/成长ETF")


def parse_args():
    today = datetime.now().date()
    default_end = today - timedelta(days=1) if datetime.now().hour < 15 or datetime.now().minute < 10 else today
    p = argparse.ArgumentParser(description="按建议仓位比例回测正买与反买（卖出）")
    p.add_argument("--start", default=(today - timedelta(days=60)).isoformat())
    p.add_argument("--end", default=default_end.isoformat())
    p.add_argument("--total-assets", type=float, default=TOTAL_ASSETS)
    p.add_argument("--slippage-bps", type=float, default=5.0)
    p.add_argument("--refresh", action="store_true")
    return p.parse_args()


def parse_action(action):
    """返回 side/subtype/fraction/target_pct；不猜测无数值的仓位。"""
    text = str(action or "").strip()
    if not text or NEUTRAL_RE.search(text):
        return {"side": "neutral", "status": "neutral"}
    if "或清仓" in text or "或者清仓" in text:
        return {"side": "sell", "status": "ambiguous"}
    if GROUP_RE.search(text) and "总仓位" not in text:
        return {"side": "group", "status": "group_scope"}

    sell = bool(re.search(r"减仓|清仓|卖出|止盈|止损|离场|降仓|减至", text))
    buy = bool(re.search(r"买入|加仓|建仓|低吸|开仓|介入|定投|补仓", text))
    if sell and not buy and re.search(r"总仓位|全仓", text):
        return {"side": "group", "status": "group_scope"}
    if sell and buy:
        return {"side": "both", "status": "ambiguous"}
    if sell:
        if re.search(r"清仓|全部卖出|卖出剩余|止损离场|止盈离场|止损清仓|止盈清仓", text):
            return {"side": "sell", "subtype": "exit", "fraction": 1.0, "status": "sized"}
        m = re.search(r"(?:减仓|降至|降到|减至)\s*(?:至|到)?\s*(\d+(?:\.\d+)?)\s*%", text)
        if m and re.search(r"减仓\s*(?:至|到)|降至|降到|减至", text):
            return {"side": "sell", "subtype": "target", "target_pct": float(m.group(1)), "status": "sized"}
        if "减半" in text:
            return {"side": "sell", "subtype": "fraction", "fraction": 0.5, "status": "sized"}
        m = re.search(r"(?:减仓|减掉|卖出|止盈)\s*(?:当前|剩余|剩下|原|原始)?(?:仓位|持仓)?(?:的)?\s*(\d+(?:\.\d+)?)\s*%", text)
        if m:
            return {"side": "sell", "subtype": "fraction", "fraction": float(m.group(1)) / 100,
                    "remaining_base": bool(re.search(r"剩余|剩下", text)), "status": "sized"}
        return {"side": "sell", "status": "unsized"}

    if buy:
        range_m = re.search(r"(\d+(?:\.\d+)?)\s*[-—~至]\s*(\d+(?:\.\d+)?)\s*%", text)
        if range_m:
            lo, hi = float(range_m.group(1)), float(range_m.group(2))
            return {"side": "buy", "subtype": "increment_range", "pct": (lo + hi) / 2,
                    "pct_low": lo, "pct_high": hi, "status": "sized"}
        target = bool(re.search(r"(?:买入|加仓|建仓)\s*(?:至|到)|买入总仓位\s*\d", text))
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
        if not m:
            return {"side": "buy", "status": "unsized"}
        pct = float(m.group(1))
        return {"side": "buy", "subtype": "target" if target else "increment",
                "pct": pct, "status": "sized"}
    return {"side": "neutral", "status": "neutral"}


def explicit_etf(alert):
    action = str(alert.get("action") or "")
    for code6 in re.findall(r"(?<!\d)(\d{6})(?!\d)", action):
        if is_etf_code(code6):
            return ("sh" if code6.startswith("5") else "sz") + code6, "etf"
    if str(alert.get("kind")) == "index" or INDEX_NAME_RE.search(str(alert.get("name") or "")):
        for name, code in ETF_NAME_CODE.items():
            if name in action and "ETF" in action.upper():
                return code, "etf"
    return None


INDEX_NAME_RE = re.compile(r"上证指数|上证综指|深证成指|创业板指|沪深300|科创50|中证500|中证1000|上证50|北证50")


def execution_code(signal):
    explicit = explicit_etf(signal)
    if explicit:
        return explicit
    code6 = strip_prefix(signal["code"])
    is_etf = signal["kind"] == "etf" or is_etf_code(code6)
    is_index = not is_etf and (signal["kind"] == "index" or bool(INDEX_NAME_RE.search(str(signal.get("name") or ""))))
    if is_index and code6 in INDEX_ETF:
        return INDEX_ETF[code6], "etf"
    if is_index:
        # 旧参数曾把 sh000300/sh000001 错存成 sz 前缀；按指数代码规则纠正。
        return ("sz" if code6.startswith("399") else "sh") + code6, "index"
    return signal["code"], signal["kind"]


def parse_snapshot(path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    positions = {}
    matches = list(re.finditer(r"(?m)^(.+?)\((sh\d{6}|sz\d{6}|bj\d{6})\)\s*$", text))
    for i, match in enumerate(matches):
        block = text[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(text)]
        qty = re.search(r"持仓:\s*([\d.]+)\s*(?:股|份)?\s*@", block)
        if qty:
            positions[match.group(2)] = float(qty.group(1))
    return positions


def load_positions(start, end):
    snapshots = []
    for path in ARCHIVE_DIR.glob("*/持仓动量分析_*.txt"):
        folder_date = path.parent.name
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", folder_date) and folder_date < end:
            snapshots.append((folder_date, path))
    snapshots.sort()
    return [(date, parse_snapshot(path)) for date, path in snapshots]


_MARKET_CACHE = {}
_DAILY_CACHE = {}


def local_daily(symbol):
    code6 = strip_prefix(symbol)
    if code6 in _DAILY_CACHE:
        return _DAILY_CACHE[code6]
    candidates = [
        Path(r"D:\work\quant\stock_data\csv") / f"fund_daily_{code6}.csv",
        Path(r"D:\work\quant\stock_data\csv") / f"daily_{code6}.csv",
    ]
    df = None
    for path in candidates:
        if not path.exists():
            continue
        try:
            raw = pd.read_csv(path)
            raw["date"] = pd.to_datetime(raw["date"], errors="coerce")
            for col in ("open", "high", "low", "close"):
                raw[col] = pd.to_numeric(raw[col], errors="coerce")
            raw = raw.dropna(subset=["date", "open", "high", "low", "close"])
            raw["datetime"] = raw["date"] + pd.Timedelta(hours=15)
            df = raw[["datetime", "open", "high", "low", "close"]].drop_duplicates("datetime").sort_values("datetime")
            break
        except Exception:
            continue
    _DAILY_CACHE[code6] = df
    return df


def get_market_data(symbol, date, refresh=False):
    key = (symbol, date, refresh)
    if key in _MARKET_CACHE:
        return _MARKET_CACHE[key]
    for scale in (5, 15):
        cache_key = (symbol, scale, refresh)
        if cache_key not in _MARKET_CACHE:
            _MARKET_CACHE[cache_key] = base.load_minute(symbol, scale, refresh)
        df = _MARKET_CACHE[cache_key]
        if df is None or df.empty:
            continue
        rows = df[df["datetime"].dt.strftime("%Y-%m-%d") == date].sort_values("datetime").reset_index(drop=True)
        if not rows.empty:
            result = (df, rows, scale)
            _MARKET_CACHE[key] = result
            return result
    df = local_daily(symbol)
    if df is not None:
        rows = df[df["datetime"].dt.strftime("%Y-%m-%d") == date].sort_values("datetime").reset_index(drop=True)
        if not rows.empty:
            result = (df, rows, "daily")
            _MARKET_CACHE[key] = result
            return result
    result = (None, None, None)
    _MARKET_CACHE[key] = result
    return result


def previous_close(df, date):
    if df is None or df.empty:
        return None
    rows = df[df["datetime"].dt.strftime("%Y-%m-%d") < date]
    if rows.empty:
        return None
    return float(rows.iloc[-1]["close"])


def latest_positions(parsed, signal_date, source=""):
    # 参数与持仓报告常在同一归档目录、于信号日前的凌晨一起生成，优先使用该快照。
    match = re.search(r"archive[\\/](\d{4}-\d{2}-\d{2})[\\/]", str(source))
    source_folder = match.group(1) if match else ""
    available = dict(parsed)
    if source_folder and source_folder < signal_date and source_folder in available:
        return available[source_folder]
    latest = {}
    for folder_date, positions in parsed:
        if folder_date >= signal_date:
            break
        latest = positions
    return latest


def fees(amount, kind):
    commission = max(amount * base.COMMISSION_RATE, base.MIN_COMMISSION)
    stamp = amount * base.STAMP_DUTY_RATE if kind == "stock" else 0.0
    transfer = amount * base.TRANSFER_FEE_RATE if kind == "stock" else 0.0
    return commission + stamp + transfer


def buy_pnl(qty, entry_raw, exit_raw, kind, slippage_bps):
    entry_fill = entry_raw * (1 + slippage_bps / 10000)
    exit_fill = exit_raw * (1 - slippage_bps / 10000)
    buy_amount = qty * entry_fill
    sell_amount = qty * exit_fill
    cost = fees(buy_amount, kind) + fees(sell_amount, kind)
    gross = qty * (exit_raw - entry_raw)
    slip = qty * (entry_raw * slippage_bps / 10000 + exit_raw * slippage_bps / 10000)
    net = sell_amount - buy_amount - cost
    return gross, cost, slip, net, qty * entry_raw


def sell_pnl(qty, entry_raw, exit_raw, kind, slippage_bps):
    entry_fill = entry_raw * (1 - slippage_bps / 10000)
    sell_amount = qty * entry_fill
    cost = fees(sell_amount, kind)
    gross = qty * (entry_raw - exit_raw)
    avoided = qty * max(entry_raw - exit_raw, 0)
    missed = qty * max(exit_raw - entry_raw, 0)
    slip = qty * entry_raw * slippage_bps / 10000
    net = sell_amount - cost - qty * exit_raw
    return gross, cost, slip, net, avoided, missed, qty * entry_raw


def round_buy_qty(amount, price, code, kind, slippage_bps):
    if kind == "index":
        return amount / (price * (1 + slippage_bps / 10000))
    raw = amount / (price * (1 + slippage_bps / 10000))
    code6 = strip_prefix(code)
    if code6.startswith(("688", "689")):
        return float(math.floor(raw)) if raw >= 200 else 0.0
    return float(math.floor(raw / 100) * 100)


def round_sell_qty(qty, code, exit_all=False):
    if exit_all:
        return float(max(0, qty))
    code6 = strip_prefix(code)
    lot = 1 if code6.startswith(("688", "689")) else 100
    if lot == 1:
        return float(math.floor(qty))
    return float(math.floor(qty / 100) * 100)


def aggregate(rows):
    n = len(rows)
    if not n:
        return {"trades": 0}
    amount = sum(r["amount"] for r in rows)
    net = sum(r["net"] for r in rows)
    return {
        "trades": n,
        "wins": sum(r["net"] > 0 for r in rows),
        "win_rate_pct": sum(r["net"] > 0 for r in rows) / n * 100,
        "amount": amount,
        "gross": sum(r["gross"] for r in rows),
        "fees": sum(r["fees"] for r in rows),
        "slippage": sum(r["slippage"] for r in rows),
        "net": net,
        "avoided": sum(r["avoided"] for r in rows),
        "missed": sum(r["missed"] for r in rows),
        "avg_net": net / n,
        "net_return_pct": net / amount * 100 if amount else None,
    }


def main():
    args = parse_args()
    files, _ = base.load_param_files(args.start, args.end)
    signals, unsupported = base.build_signals(files)
    parsed_positions = load_positions(args.start, args.end)
    print(f"参数日 {len(files)}，价格信号 {len(signals)}，持仓快照 {len(parsed_positions)}")

    events, skips = [], []
    parse_counts = Counter()
    for signal in signals:
        plan = parse_action(signal["action"])
        parse_counts[(plan["side"], plan["status"])] += 1
        if plan["status"] != "sized":
            if plan["side"] in ("buy", "sell", "both", "group"):
                skips.append({**signal, "reason": plan["status"]})
            continue
        signal = {**signal, **plan}
        signal["exec_code"], signal["exec_kind"] = execution_code(signal)
        trigger_code, trigger_kind = signal["code"], signal["kind"]
        code6 = strip_prefix(signal["code"])
        is_etf = signal["kind"] == "etf" or is_etf_code(code6)
        if not is_etf and (signal["kind"] == "index" or INDEX_NAME_RE.search(str(signal.get("name") or ""))):
            trigger_code = ("sz" if code6.startswith("399") else "sh") + code6
            trigger_kind = "index"
        exec_code, exec_kind = signal["exec_code"], signal["exec_kind"]
        is_index_proxy = exec_code != trigger_code and exec_kind == "etf"
        price_basis = "原标的价格"
        if is_index_proxy:
            tdf, trows, tscale = get_market_data(trigger_code, signal["date"], args.refresh)
            edf, erows, escale = get_market_data(exec_code, signal["date"], args.refresh)
            if erows is None or erows.empty:
                skips.append({**signal, "reason": "no_etf_market_data"})
                continue
            if escale == "daily" and str(signal.get("window") or "intraday") != "intraday":
                skips.append({**signal, "reason": "daily_data_cannot_test_time_window"})
                continue
            prev_e = previous_close(edf, signal["date"])
            if not prev_e:
                skips.append({**signal, "reason": "missing_etf_previous_close"})
                continue
            if signal["value"] < 100:
                # 早期部分参数虽写指数名称，阈值实际直接采用ETF价格（如3.958、4.10）。
                mapped_signal = signal
                price_basis = "ETF价格直接触发"
            else:
                prev_i = previous_close(tdf, signal["date"])
                if not prev_i:
                    skips.append({**signal, "reason": "missing_previous_close_for_etf_mapping"})
                    continue
                mapped_signal = {**signal, "value": signal["value"] * prev_e / prev_i}
                price_basis = "指数阈值按前收换算ETF"
            entry_raw, entry_bar, reason = base.find_entry(edf, erows, mapped_signal, "positive")
            if entry_raw is None:
                continue
            exit_bar = erows.iloc[-1]
            exit_raw = float(exit_bar.close)
            scale = escale
        else:
            df, day_rows, scale = get_market_data(trigger_code, signal["date"], args.refresh)
            if day_rows is None or day_rows.empty:
                skips.append({**signal, "reason": "no_market_data"})
                continue
            if scale == "daily" and str(signal.get("window") or "intraday") != "intraday":
                skips.append({**signal, "reason": "daily_data_cannot_test_time_window"})
                continue
            entry_raw, entry_bar, reason = base.find_entry(df, day_rows, signal, "positive")
            if entry_raw is None:
                continue
            exit_bar = day_rows.iloc[-1]
            exit_raw = float(exit_bar.close)
        events.append({
            **signal,
            "entry_time": entry_bar.datetime.strftime("%Y-%m-%d %H:%M"),
            "exit_time": exit_bar.datetime.strftime("%Y-%m-%d %H:%M"),
            "entry_raw": entry_raw,
            "exit_raw": exit_raw,
            "minute_scale": scale,
            "price_basis": price_basis,
        })

    events.sort(key=lambda e: (e["date"], e["entry_time"], e["code"], str(e.get("alert_id"))))
    states = {}
    rows = []
    for event in events:
        date = event["date"]
        if date not in states:
            snapshot = latest_positions(parsed_positions, date, event["source"])
            states[date] = defaultdict(lambda: {"qty": 0.0, "sellable": 0.0, "baseline": 0.0, "start_qty": 0.0})
            for code, qty in snapshot.items():
                states[date][code] = {"qty": qty, "sellable": qty, "baseline": qty, "start_qty": qty}
        state = states[date][event["exec_code"]]
        kind = event["exec_kind"]
        entry, exit_ = event["entry_raw"], event["exit_raw"]
        common = {
            "date": date, "side": "正买" if event["side"] == "buy" else "反买",
            "signal_code": event["code"], "code": event["exec_code"], "name": event["name"],
            "kind": "指数" if kind == "index" else ("ETF" if kind == "etf" else "股票"),
            "action": event["action"], "subtype": event["subtype"],
            "entry_time": event["entry_time"], "exit_time": event["exit_time"],
            "entry": entry, "exit": exit_, "source": event["source"],
            "price_basis": event.get("price_basis", "原标的价格"),
            "minute_scale": event.get("minute_scale", ""),
        }

        if event["side"] == "buy":
            if event["subtype"] == "target":
                target_value = args.total_assets * event["pct"] / 100
                # 标准独立信号按盘前仓位；实际账户模型按当日已成交后的剩余仓位。
                start_value = state["start_qty"] * entry if kind != "index" else 0.0
                suggested_amount = max(0.0, target_value - start_value)
                current_value = state["qty"] * entry if kind != "index" else 0.0
                actual_suggested = max(0.0, target_value - current_value)
            else:
                suggested_amount = args.total_assets * event["pct"] / 100
                actual_suggested = suggested_amount
            if suggested_amount > 0:
                qty = suggested_amount / entry
                gross, cost, slip, net, raw_amount = buy_pnl(qty, entry, exit_, kind, args.slippage_bps)
                rows.append({**common, "model": "正买_建议比例47万", "qty": qty, "amount": raw_amount,
                             "gross": gross, "fees": cost, "slippage": slip, "net": net,
                             "avoided": 0.0, "missed": 0.0, "pct": event["pct"]})
            else:
                skips.append({**event, "reason": "standard_target_already_met"})
            if kind != "index":
                actual_qty = round_buy_qty(actual_suggested, entry, event["exec_code"], kind, args.slippage_bps)
                if actual_qty > 0:
                    gross, cost, slip, net, raw_amount = buy_pnl(actual_qty, entry, exit_, kind, args.slippage_bps)
                    rows.append({**common, "model": "正买_实际整手", "qty": actual_qty, "amount": raw_amount,
                                 "gross": gross, "fees": cost, "slippage": slip, "net": net,
                                 "avoided": 0.0, "missed": 0.0, "pct": event["pct"]})
                    state["qty"] += actual_qty
                else:
                    skips.append({**event, "reason": "actual_buy_below_min_lot_or_target_met"})
            else:
                skips.append({**event, "reason": "index_no_actual_underlying"})

        else:
            fraction = event.get("fraction")
            if fraction is not None:
                std_qty = STD_POSITION * fraction / entry
                gross, cost, slip, net, avoided, missed, raw_amount = sell_pnl(
                    std_qty, entry, exit_, kind, args.slippage_bps)
                rows.append({**common, "model": "反买_每10万持仓", "qty": std_qty, "amount": raw_amount,
                             "gross": gross, "fees": cost, "slippage": slip, "net": net,
                             "avoided": avoided, "missed": missed, "pct": fraction * 100})
            if kind == "index":
                skips.append({**event, "reason": "index_no_actual_position"})
                continue
            if state["sellable"] <= 0:
                skips.append({**event, "reason": "no_sellable_position"})
                continue
            if event["subtype"] == "exit":
                desired = state["sellable"]
                actual_qty = round_sell_qty(desired, event["exec_code"], exit_all=True)
            elif event["subtype"] == "fraction":
                base_qty = state["qty"] if event.get("remaining_base") else state["baseline"]
                desired = min(state["sellable"], base_qty * fraction)
                actual_qty = round_sell_qty(desired, event["exec_code"])
            else:
                target_value = args.total_assets * event["target_pct"] / 100
                desired = max(0.0, state["qty"] - target_value / entry)
                desired = min(desired, state["sellable"])
                actual_qty = round_sell_qty(desired, event["exec_code"])
            if actual_qty <= 0:
                skips.append({**event, "reason": "actual_sell_below_min_lot_or_target_met"})
                continue
            actual_qty = min(actual_qty, state["sellable"])
            gross, cost, slip, net, avoided, missed, raw_amount = sell_pnl(
                actual_qty, entry, exit_, kind, args.slippage_bps)
            rows.append({**common, "model": "反买_实际持仓", "qty": actual_qty, "amount": raw_amount,
                         "gross": gross, "fees": cost, "slippage": slip, "net": net,
                         "avoided": avoided, "missed": missed,
                         "pct": fraction * 100 if fraction is not None else event["target_pct"]})
            state["qty"] = max(0.0, state["qty"] - actual_qty)
            state["sellable"] = max(0.0, state["sellable"] - actual_qty)

    # 每个模型独立标记同标的当日首笔，不影响实际持仓顺序。
    rows.sort(key=lambda r: (r["date"], r["model"], r["side"], r["code"], r["entry_time"], r["name"]))
    seen = set()
    seen_nonindex = set()
    for row in rows:
        key = (row["date"], row["model"], row["side"], row["code"])
        row["first"] = "是" if key not in seen else ""
        seen.add(key)
        nonindex_key = (row["date"], row["model"], row["side"], row["code"])
        row["first_nonindex"] = ""
        if row["kind"] != "指数":
            row["first_nonindex"] = "是" if nonindex_key not in seen_nonindex else ""
            seen_nonindex.add(nonindex_key)

    summary = {}
    for model in sorted({r["model"] for r in rows}):
        model_rows = [r for r in rows if r["model"] == model]
        summary[model] = {
            "all_independent": aggregate(model_rows),
            "all_first": aggregate([r for r in model_rows if r["first"] == "是"]),
            "stocks_etfs_independent": aggregate([r for r in model_rows if r["kind"] != "指数"]),
            "stocks_etfs_first": aggregate([r for r in model_rows if r["kind"] != "指数" and r["first_nonindex"] == "是"]),
            "by_subtype": {k: aggregate([r for r in model_rows if r["subtype"] == k])
                           for k in sorted({r["subtype"] for r in model_rows})},
        }
    daily = []
    for date, _, _ in files:
        item = {"date": date}
        for model in sorted(summary):
            stats = aggregate([r for r in rows if r["date"] == date and r["model"] == model])
            for key in ("trades", "amount", "gross", "net", "avoided", "missed"):
                item[f"{model}_{key}"] = stats.get(key, 0)
        daily.append(item)

    result = {
        "period": {"start": args.start, "end": args.end},
        "assumptions": {
            "total_assets": args.total_assets,
            "standard_sell_position": STD_POSITION,
            "buy_target": "target weight minus current position value at trigger; no existing position assumed when snapshot absent",
            "buy_increment": "total assets × stated percentage",
            "sell_fraction": "fraction × position; baseline is start-of-day holdings unless text explicitly says remaining",
            "sell_target": "sell current shares down to total assets × target weight; actual holdings only",
            "actual_positions": "latest archive snapshot strictly before signal date; T+1 sellable constraint; sequential sells capped at holdings",
            "exit": "same day last minute bar close; index-mapped ETF execution uses same bar close for touches and open for gaps",
            "costs": f"commission {base.COMMISSION_RATE}, min 5; stock stamp duty {base.STAMP_DUTY_RATE}; stock transfer {base.TRANSFER_FEE_RATE}; slippage {args.slippage_bps}bp each side",
            "missing_dates": "no params = skipped; no substitution",
        },
        "param_files": len(files),
        "parse_counts": {f"{k[0]}_{k[1]}": v for k, v in parse_counts.items()},
        "unsupported_conditions": dict(unsupported),
        "skip_reasons": dict(Counter(s["reason"] for s in skips)),
        "summary": summary,
        "daily": daily,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{args.start}_{args.end}"
    pd.DataFrame(rows).to_csv(OUT_DIR / f"position_trades_{stamp}.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(skips).to_csv(OUT_DIR / f"position_skips_{stamp}.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(daily).to_csv(OUT_DIR / f"position_daily_{stamp}.csv", index=False, encoding="utf-8-sig")
    with (OUT_DIR / f"position_summary_{stamp}.json").open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    xlsx = export_excel(result, rows, skips, stamp)

    print("\n=== 按建议比例 ===")
    for model, views in summary.items():
        s = views["all_independent"]
        print(f"{model}: {s['trades']}笔, 金额{s['amount']:.0f}, 毛损益{s['gross']:.2f}, "
              f"净损益{s['net']:.2f}, 避免亏损{s['avoided']:.2f}, 错过上涨{s['missed']:.2f}")
    print("跳过:", result["skip_reasons"])
    print("Excel:", xlsx)


def export_excel(result, rows, skips, stamp):
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    path = OUT_DIR / f"monitor_position_backtest_{stamp}.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    detail = wb.create_sheet("逐笔明细")
    daily_ws = wb.create_sheet("逐日")
    skip_ws = wb.create_sheet("未执行与跳过")
    note_ws = wb.create_sheet("口径与假设")

    columns = [
        ("date", "日期"), ("model", "模型"), ("side", "方向"), ("first", "当日首笔"),
        ("first_nonindex", "首笔_个股ETF"),
        ("name", "名称"), ("code", "成交代码"), ("signal_code", "信号代码"), ("kind", "类型"),
        ("subtype", "比例类型"), ("pct", "建议百分比"), ("action", "原动作"),
        ("qty", "数量"), ("amount", "成交名义金额"), ("entry", "触发/卖出价"),
        ("exit", "当日收盘价"), ("entry_time", "触发时间"), ("exit_time", "平仓时间"),
        ("price_basis", "价格口径"), ("minute_scale", "行情周期"),
        ("avoided", "避免亏损"), ("missed", "错过上涨"), ("gross", "毛择时/交易损益"),
        ("fees", "费用"), ("slippage", "滑点成本"), ("net", "净损益"), ("source", "参数来源"),
    ]
    detail.append([label for _, label in columns])
    for row in rows:
        detail.append([row.get(key) for key, _ in columns])
    max_row = detail.max_row
    col = {label: get_column_letter(i + 1) for i, (_, label) in enumerate(columns)}

    def dr(label):
        letter = col[label]
        return f"'逐笔明细'!${letter}$2:${letter}${max_row}"

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1F2937")
    zebra = PatternFill("solid", fgColor="F7F9FC")
    total_fill = PatternFill("solid", fgColor="DCE6F1")
    thin = Side(style="thin", color="D9DEE7")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    green = Font(name="Microsoft YaHei", size=10, color="008000")
    red = Font(name="Microsoft YaHei", size=10, color="C00000")
    money = '#,##0.00;[Red](#,##0.00);-'
    pct = '0.00'

    def style(sheet, widths=None, filter_on=True):
        sheet.freeze_panes = "A2"
        if filter_on and sheet.max_row > 1:
            sheet.auto_filter.ref = f"A1:{get_column_letter(sheet.max_column)}{sheet.max_row}"
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
        sheet.row_dimensions[1].height = 30
        for r in range(2, sheet.max_row + 1):
            for c in range(1, sheet.max_column + 1):
                cell = sheet.cell(r, c)
                cell.font = body_font
                cell.border = border
                if r % 2 == 1:
                    cell.fill = zebra
        for i in range(1, sheet.max_column + 1):
            letter = get_column_letter(i)
            if widths and i in widths:
                sheet.column_dimensions[letter].width = widths[i]
            else:
                vals = [str(sheet.cell(r, i).value or "") for r in range(1, min(sheet.max_row, 200) + 1)]
                sheet.column_dimensions[letter].width = min(max(max(map(len, vals), default=8) + 2, 10), 24)

    ws.append(["模型", "范围", "信号口径", "笔数", "盈利笔数", "避免亏损", "错过上涨",
               "毛损益", "费用", "滑点", "净损益", "平均每笔净损益", "净损益/成交金额"])
    summary_specs = []
    for model in sorted(result["summary"]):
        for scope, extra in (("全部", []), ("个股/ETF", [(dr("类型"), '"<>指数"')])):
            for mode, first_only in (("逐信号", False), ("同标的当日首笔", True)):
                summary_specs.append((model, scope, mode, extra, first_only))
    for model, scope, mode, extra, first_only in summary_specs:
        r = ws.max_row + 1
        pairs = [(dr("模型"), f'"{model}"')] + extra
        if first_only:
            pairs.append((dr("首笔_个股ETF" if scope == "个股/ETF" else "当日首笔"), '"是"'))
        args = ",".join(f"{rng},{crit}" for rng, crit in pairs)
        win_args = args + f',{dr("净损益")},">0"'
        ws.append([
            model, scope, mode, f"=COUNTIFS({args})", f'=IF(D{r}=0,0,COUNTIFS({win_args}))',
            f"=SUMIFS({dr('避免亏损')},{args})", f"=SUMIFS({dr('错过上涨')},{args})",
            f"=SUMIFS({dr('毛择时/交易损益')},{args})", f"=SUMIFS({dr('费用')},{args})",
            f"=SUMIFS({dr('滑点成本')},{args})", f"=SUMIFS({dr('净损益')},{args})",
            f'=IF(D{r}=0,"-",K{r}/D{r})',
            f'=IFERROR(K{r}/SUMIFS({dr("成交名义金额")},{args}),"-")',
        ])
    style(ws, widths={1: 24, 2: 13, 3: 20, 12: 20, 13: 22}, filter_on=False)
    for r in range(2, ws.max_row + 1):
        for c in range(6, 13):
            ws.cell(r, c).number_format = money
        ws.cell(r, 13).number_format = "0.00%"

    daily_columns = ["日期", "模型", "笔数", "避免亏损", "错过上涨", "毛损益", "净损益", "成交金额"]
    daily_ws.append(daily_columns)
    for item in result["daily"]:
        for model in sorted(result["summary"]):
            r = daily_ws.max_row + 1
            args = f'{dr("日期")},"{item["date"]}",{dr("模型")},"{model}"'
            daily_ws.append([
                item["date"], model, f"=COUNTIFS({args})",
                f"=SUMIFS({dr('避免亏损')},{args})", f"=SUMIFS({dr('错过上涨')},{args})",
                f"=SUMIFS({dr('毛择时/交易损益')},{args})", f"=SUMIFS({dr('净损益')},{args})",
                f"=SUMIFS({dr('成交名义金额')},{args})",
            ])
    style(daily_ws, widths={1: 13, 2: 24})
    for r in range(2, daily_ws.max_row + 1):
        for c in range(4, 9):
            daily_ws.cell(r, c).number_format = money

    skip_columns = ["date", "name", "code", "action", "side", "status", "reason", "source"]
    skip_labels = ["日期", "名称", "代码", "原动作", "方向", "解析状态", "跳过原因", "来源"]
    skip_ws.append(skip_labels)
    for row in skips:
        skip_ws.append([row.get(k) for k in skip_columns])
    style(skip_ws, widths={4: 46, 7: 34, 8: 50})

    note_ws.append(["项目", "内容"])
    note_ws.append(["区间", f"{result['period']['start']} 至 {result['period']['end']}"])
    note_ws.append(["参数文件数", result["param_files"]])
    note_ws.append(["解析统计", json.dumps(result["parse_counts"], ensure_ascii=False)])
    note_ws.append(["跳过统计", json.dumps(result["skip_reasons"], ensure_ascii=False)])
    note_ws.append(["未纳入条件", json.dumps(result["unsupported_conditions"], ensure_ascii=False)])
    for k, v in result["assumptions"].items():
        note_ws.append([k, str(v)])
    style(note_ws, widths={1: 30, 2: 115}, filter_on=False)
    for r in range(2, note_ws.max_row + 1):
        note_ws.cell(r, 2).alignment = Alignment(wrap_text=True, vertical="top")

    style(detail, widths={5: 26, 11: 44, 26: 50})
    for name in ("成交名义金额", "触发/卖出价", "当日收盘价", "避免亏损", "错过上涨",
                 "毛择时/交易损益", "费用", "滑点成本", "净损益"):
        letter = col[name]
        for r in range(2, max_row + 1):
            detail[f"{letter}{r}"].number_format = money
    for name in ("毛择时/交易损益", "净损益"):
        letter = col[name]
        rng = f"{letter}2:{letter}{max_row}"
        detail.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], font=red))
        detail.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], font=green))
    for sheet, columns_letters in ((ws, ("F", "G", "H", "K", "L")), (daily_ws, ("D", "E", "F", "G"))):
        for letter in columns_letters:
            rng = f"{letter}2:{letter}{sheet.max_row}"
            sheet.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], font=red))
            sheet.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], font=green))
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.forceFullCalc = True
    wb.save(path)
    return path


if __name__ == "__main__":
    main()
