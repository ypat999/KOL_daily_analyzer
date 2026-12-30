#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史盯盘价格条件的日内触发回测。

正买：按 params 中原始价格方向触发。
反买：反转 price/ cross 的上下破方向。
两种方向均只做多，触发后以当日最后一根分钟K收盘价平仓。

数据：新浪分钟K（5分钟；历史覆盖不足时自动用15分钟）。
输出：data/backtest_results/ 下的逐笔明细、逐日汇总和 JSON 摘要。
"""

import argparse
import json
import math
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

from market_symbols import is_etf_code, market_prefix, strip_prefix

BASE_DIR = Path(__file__).resolve().parent
ARCHIVE_DIR = BASE_DIR / "archive"
CACHE_DIR = BASE_DIR / "data" / "backtest_minute"
OUT_DIR = BASE_DIR / "data" / "backtest_results"
SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/=/"
    "CN_MarketDataService.getKLineData"
)
HEADERS = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0",
}
NOTIONAL = 100_000.0
COMMISSION_RATE = 0.00025
MIN_COMMISSION = 5.0
STAMP_DUTY_RATE = 0.0005
TRANSFER_FEE_RATE = 0.00001
INDEX_NAME_RE = re.compile(
    r"上证指数|上证综指|深证成指|创业板指|沪深300|科创50|中证500|中证1000|上证50|北证50"
)

PRICE_TYPES = {"price_above", "price_below", "cross_above", "cross_below"}
REVERSE_TYPE = {
    "price_above": "price_below",
    "price_below": "price_above",
    "cross_above": "cross_below",
    "cross_below": "cross_above",
}


def parse_args():
    today = datetime.now().date()
    default_end = today if datetime.now().hour >= 15 and datetime.now().minute >= 10 else today - timedelta(days=1)
    p = argparse.ArgumentParser(description="回测历史 monitor_params 价格条件的正买/反买日内损益")
    p.add_argument("--start", default=(today - timedelta(days=60)).isoformat(), help="信号日期起，含当天")
    p.add_argument("--end", default=default_end.isoformat(), help="信号日期止，含当天；默认不含未收盘今日")
    p.add_argument("--slippage-bps", type=float, default=5.0, help="买入和卖出各自的不利滑点，默认5bp")
    p.add_argument("--refresh", action="store_true", help="忽略已有分钟线缓存并重新下载")
    return p.parse_args()


def load_param_files(start, end):
    paths = set(ARCHIVE_DIR.glob("*/monitor_params_*.json"))
    paths.update(BASE_DIR.glob("monitor_params_*.json"))
    paths.update((BASE_DIR / "data").glob("monitor_params_*.json"))
    if (BASE_DIR / "params.json").exists():
        paths.add(BASE_DIR / "params.json")

    files = []
    for path in sorted(paths):
        try:
            with path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception as exc:
            print(f"[跳过] 参数读取失败 {path}: {exc}")
            continue
        date = str((data.get("meta") or {}).get("date") or "")[:10]
        if not date:
            m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
            date = m.group(1) if m else ""
        if not date or not (start <= date <= end):
            continue
        files.append((date, path, data))
    return sorted(files, key=lambda x: (x[0], str(x[1]))), {}


def canonical_code(alert):
    raw = str(alert.get("code") or "").strip()
    code6 = strip_prefix(raw)
    if not code6 or not re.fullmatch(r"\d{6}", code6):
        return None, None
    name = str(alert.get("name") or "")
    kind = str(alert.get("kind") or "").lower()
    is_etf = "ETF" in name.upper() or is_etf_code(code6)
    is_index = (kind == "index" or bool(INDEX_NAME_RE.search(name))) and not is_etf
    if is_index:
        kind = "index"
    elif is_etf:
        kind = "etf"
    elif kind not in ("stock", "etf", "index"):
        kind = "stock"
    prefix = market_prefix(code6, kind)
    if not prefix:
        return None, kind
    return f"{prefix}{code6}", kind


def window_bounds(window):
    text = str(window or "intraday")
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*[-~至]\s*(\d{1,2}):(\d{2})", text)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    if text in ("half", "午前", "上午"):
        return 570, 690
    if text in ("afternoon", "午后", "下午"):
        return 780, 900
    if text in ("close", "尾盘"):
        return 870, 900
    return 570, 900


def action_group(action):
    text = str(action or "")
    if re.search(r"减仓|清仓|止损|止盈|卖出|离场|降仓|降至|减至", text):
        return "reduce_exit"
    if re.search(r"买入|加仓|建仓|低吸|回踩|承接|开仓|介入", text):
        return "buy_add"
    return "other"


def build_signals(files):
    signals = []
    unsupported = Counter()
    seen = set()
    for date, path, data in files:
        for alert in data.get("alerts") or []:
            cond = alert.get("condition") or {}
            ctype = cond.get("type")
            if ctype not in PRICE_TYPES:
                unsupported[str(ctype)] += 1
                continue
            value = pd.to_numeric(cond.get("value"), errors="coerce")
            if pd.isna(value) or not math.isfinite(float(value)) or float(value) <= 0:
                unsupported["invalid_price"] += 1
                continue
            code, kind = canonical_code(alert)
            if not code:
                unsupported["missing_code"] += 1
                continue
            action = str(alert.get("action") or "")
            window = str(alert.get("window") or "intraday")
            # 完全相同的提醒只保留一次；不同动作/窗口仍分别核算。
            key = (date, code, kind, window, ctype, float(value), action, str(alert.get("id")))
            dedup_key = key[:-1]
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            signals.append({
                "date": date,
                "source": str(path.relative_to(BASE_DIR)),
                "alert_id": alert.get("id") or "",
                "name": alert.get("name") or code,
                "code": code,
                "kind": kind,
                "window": window,
                "type": ctype,
                "value": float(value),
                "action": action,
                "action_group": action_group(action),
            })
    return signals, unsupported


_LAST_REQUEST = [0.0]


def download_minute(symbol, scale):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        wait = 0.35 - (time.time() - _LAST_REQUEST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST[0] = time.time()
        try:
            resp = requests.get(
                SINA_KLINE_URL,
                params={"symbol": symbol, "scale": str(scale), "ma": "no", "datalen": "1970"},
                headers=HEADERS,
                timeout=15,
            )
            text = resp.text
            left, right = text.find("(["), text.rfind("])")
            if left < 0 or right <= left:
                raise ValueError(f"返回非K线内容: {text[:80]}")
            payload = json.loads(text[left + 1:right + 1])
            if not payload:
                raise ValueError("空K线")
            df = pd.DataFrame(payload)
            df = df.rename(columns={"day": "datetime"})
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
            df = df.dropna(subset=["datetime", "open", "high", "low", "close"])
            df = df.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime")
            if df.empty:
                raise ValueError("清洗后为空")
            path = CACHE_DIR / f"{symbol}_{scale}m.csv"
            tmp = path.with_suffix(".tmp")
            df.to_csv(tmp, index=False, encoding="utf-8-sig")
            tmp.replace(path)
            return df
        except Exception as exc:
            if attempt == 2:
                print(f"  [行情失败] {symbol} {scale}分钟: {exc}")
                return None
            time.sleep(1.0 + attempt)
    return None


def load_minute(symbol, scale, refresh=False):
    path = CACHE_DIR / f"{symbol}_{scale}m.csv"
    if path.exists() and not refresh:
        try:
            df = pd.read_csv(path, encoding="utf-8-sig", parse_dates=["datetime"])
            if not df.empty:
                return df
        except Exception:
            pass
    return download_minute(symbol, scale)


def get_day_bars(symbol, date, refresh=False):
    """优先5分钟；若该日期早于5分钟缓存覆盖范围，回退15分钟。"""
    day = pd.Timestamp(date)
    for scale in (5, 15):
        df = load_minute(symbol, scale, refresh)
        if df is None or df.empty:
            continue
        rows = df[df["datetime"].dt.normalize() == day].copy()
        if not rows.empty:
            rows = rows.sort_values("datetime").reset_index(drop=True)
            return df, rows, scale
    return None, None, None


def bar_minute(ts):
    return ts.hour * 60 + ts.minute


def find_entry(df, day_rows, alert, direction):
    ctype = alert["type"] if direction == "positive" else REVERSE_TYPE[alert["type"]]
    value = alert["value"]
    start, end = window_bounds(alert["window"])
    day_index = {ts: i for i, ts in enumerate(df["datetime"])}

    for pos, bar in day_rows.iterrows():
        minute = bar_minute(bar["datetime"])
        # 分钟K时间戳是该根K线结束时刻，如10:00代表9:45-10:00。
        if minute <= start or minute > end:
            continue
        open_, high, low = float(bar.open), float(bar.high), float(bar.low)
        prev_close = None
        global_pos = day_index.get(bar["datetime"])
        if global_pos is not None and global_pos > 0:
            prev_close = float(df.iloc[global_pos - 1]["close"])

        if ctype == "price_above":
            if open_ >= value:
                return open_, bar, "gap_or_open"
            if high >= value:
                return value, bar, "touch"
        elif ctype == "price_below":
            if open_ <= value:
                return open_, bar, "gap_or_open"
            if low <= value:
                return value, bar, "touch"
        elif ctype == "cross_above":
            if prev_close is not None and prev_close < value:
                if open_ >= value:
                    return open_, bar, "gap_or_open"
                if high >= value:
                    return value, bar, "cross_touch"
        elif ctype == "cross_below":
            if prev_close is not None and prev_close >= value:
                if open_ <= value:
                    return open_, bar, "gap_or_open"
                if low <= value:
                    return value, bar, "cross_touch"
    return None, None, None


def position_quantity(entry_raw, slippage_bps, kind, code):
    """股票/ETF按整手规则，指数理论点位允许按名义本金拆分。"""
    entry_fill = entry_raw * (1 + slippage_bps / 10_000.0)
    if kind == "index":
        return NOTIONAL / entry_fill
    max_shares = math.floor(NOTIONAL / entry_fill + 1e-12)
    code6 = strip_prefix(code)
    if code6.startswith(("688", "689")):
        # 科创板限价申报最低200股，超过200股后可按1股递增。
        return float(max_shares) if max_shares >= 200 else 0.0
    lots = math.floor(max_shares / 100.0)
    return float(lots * 100)


def pnl_for_trade(entry_raw, exit_raw, slippage_bps, kind, qty):
    entry_fill = entry_raw * (1 + slippage_bps / 10_000.0)
    exit_fill = exit_raw * (1 - slippage_bps / 10_000.0)
    buy_value = qty * entry_fill
    sell_value = qty * exit_fill

    def calc_fees(buy_amount, sell_amount):
        commission = (
            max(buy_amount * COMMISSION_RATE, MIN_COMMISSION)
            + max(sell_amount * COMMISSION_RATE, MIN_COMMISSION)
        )
        # ETF 免印花税和过户费；指数仅作理论点位合约，按股票佣金估计。
        stamp = sell_amount * STAMP_DUTY_RATE if kind == "stock" else 0.0
        transfer = (buy_amount + sell_amount) * TRANSFER_FEE_RATE if kind == "stock" else 0.0
        return commission + stamp + transfer

    fees = calc_fees(buy_value, sell_value)
    gross = qty * (exit_raw - entry_raw)
    raw_buy_value = qty * entry_raw
    raw_sell_value = qty * exit_raw
    raw_fees = calc_fees(raw_buy_value, raw_sell_value)
    fee_pnl = gross - raw_fees
    net = sell_value - buy_value - fees
    return {
        "quantity": qty,
        "capital": raw_buy_value,
        "gross_pnl": gross,
        "fees": raw_fees,
        "fee_pnl": fee_pnl,
        "slippage_cost": fee_pnl - net,
        "net_pnl": net,
        "net_return_pct": net / raw_buy_value * 100 if raw_buy_value else None,
    }


def first_per_symbol_day(rows):
    """同一标的同一方向当天只保留最早成交，避免多档提醒重复放大。"""
    ordered = sorted(
        rows,
        key=lambda r: (
            r["date"], r["code"], r["direction"], r.get("entry_time") or "",
            float(r.get("value") or 0), str(r.get("alert_id") or ""),
            str(r.get("action") or ""), str(r.get("source") or ""),
        ),
    )
    seen = set()
    out = []
    for row in ordered:
        key = (row["date"], row["code"], row["direction"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def summarize(rows, key_name=None):
    if key_name:
        groups = defaultdict(list)
        for row in rows:
            groups[row[key_name]].append(row)
        return {str(k): summarize(v) for k, v in sorted(groups.items())}
    n = len(rows)
    if not n:
        return {"trades": 0, "wins": 0, "win_rate_pct": None, "capital": 0.0,
                "gross_pnl": 0.0, "fee_pnl": 0.0, "net_pnl": 0.0, "avg_net_pnl": None,
                "avg_net_return_pct": None, "net_return_on_deployed_pct": None}
    net = sum(r["net_pnl"] for r in rows)
    capital = sum(r["capital"] for r in rows)
    return {
        "trades": n,
        "wins": sum(r["net_pnl"] > 0 for r in rows),
        "win_rate_pct": sum(r["net_pnl"] > 0 for r in rows) / n * 100,
        "capital": capital,
        "gross_pnl": sum(r["gross_pnl"] for r in rows),
        "fees": sum(r["fees"] for r in rows),
        "fee_pnl": sum(r["fee_pnl"] for r in rows),
        "slippage_cost": sum(r["slippage_cost"] for r in rows),
        "net_pnl": net,
        "avg_net_pnl": net / n,
        "avg_net_return_pct": sum(r["net_return_pct"] for r in rows) / n,
        "net_return_on_deployed_pct": net / capital * 100 if capital else None,
    }


def export_excel(summary, trade_df, daily_rows):
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    path = OUT_DIR / "monitor_backtest.xlsx"
    df = trade_df.copy()
    if df.empty:
        return path
    df = df.sort_values(
        ["date", "direction", "code", "entry_time", "value", "alert_id", "action", "source"],
        kind="mergesort",
    )
    flag_columns = {
        "first_symbol_day": lambda r: True,
        "first_stock_etf_day": lambda r: r.get("kind") != "index",
        "first_buy_add_day": lambda r: r.get("action_group") == "buy_add",
        "first_buy_add_stock_etf_day": lambda r: r.get("action_group") == "buy_add" and r.get("kind") != "index",
    }
    seen = {name: set() for name in flag_columns}
    flags = {name: [] for name in flag_columns}
    for _, row in df.iterrows():
        for name, predicate in flag_columns.items():
            flag = ""
            if row.get("status") == "triggered" and predicate(row):
                key = (row["date"], row["direction"], row["code"])
                if key not in seen[name]:
                    seen[name].add(key)
                    flag = "是"
            flags[name].append(flag)
    for name, values in flags.items():
        df[name] = values

    rename = {
        "date": "日期", "direction": "方向", "status": "状态", "name": "名称", "code": "代码",
        "kind": "类型", "alert_id": "警报ID", "trigger_type": "触发类型", "value": "阈值",
        "window": "窗口", "entry_time": "买入时间", "entry_raw": "买入价", "entry_reason": "成交方式",
        "exit_time": "平仓时间", "exit_raw": "平仓价", "quantity": "数量", "capital": "名义本金",
        "gross_pnl": "毛损益", "fees": "费用(未滑点)", "slippage_cost": "滑点成本",
        "net_pnl": "净损益", "net_return_pct": "单笔净收益率(%)", "action": "原动作",
        "action_group": "动作分组", "minute_scale": "分钟周期", "source": "参数来源",
        "first_symbol_day": "首笔_全部警报", "first_stock_etf_day": "首笔_个股ETF",
        "first_buy_add_day": "首笔_买入动作", "first_buy_add_stock_etf_day": "首笔_买入个股ETF",
        "round_lot_feasible": "整手可行", "lot_quantity": "整手数量(参考)",
        "lot_net_pnl": "整手净损益(参考)",
    }
    columns = [c for c in rename if c in df.columns]
    df = df[columns].rename(columns=rename)
    df["方向"] = df["方向"].map({"positive": "正买", "reverse": "反买"})
    df["状态"] = df["状态"].map({
        "triggered": "已成交", "not_triggered": "未触发", "no_minute_data": "无分钟数据",
        "below_min_lot": "不足一手",
    }).fillna(df["状态"])
    df["类型"] = df["类型"].map({"stock": "股票", "etf": "ETF", "index": "指数"})
    df["动作分组"] = df["动作分组"].map({
        "buy_add": "买入/加仓", "reduce_exit": "减仓/退出", "other": "其他",
    })
    df["成交方式"] = df["成交方式"].map({
        "touch": "阈值触及", "gap_or_open": "跳空/开盘越过", "cross_touch": "穿越触及",
    }).fillna("")
    df["整手可行"] = df["整手可行"].map({True: "是", False: "否"}).fillna("")

    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    detail = wb.create_sheet("逐笔明细")
    daily = wb.create_sheet("逐日")
    notes = wb.create_sheet("跳过与假设")

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1F2937")
    zebra = PatternFill("solid", fgColor="F7F9FC")
    kpi_fill = PatternFill("solid", fgColor="EAF2FF")
    total_fill = PatternFill("solid", fgColor="DCE6F1")
    thin = Side(style="thin", color="D9DEE7")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    green_font = Font(name="Microsoft YaHei", size=10, color="008000")
    red_font = Font(name="Microsoft YaHei", size=10, color="C00000")
    money_fmt = '#,##0.00;[Red](#,##0.00);-'
    pct_fmt = '0.00%;[Red](0.00%);-'

    detail.append(list(df.columns))
    for row in df.itertuples(index=False, name=None):
        detail.append([None if pd.isna(v) else v for v in row])

    max_row, max_col = detail.max_row, detail.max_column
    col = {name: get_column_letter(i + 1) for i, name in enumerate(df.columns)}

    def detail_range(name):
        letter = col[name]
        return f"'逐笔明细'!${letter}$2:${letter}${max_row}"

    base_criteria = [
        (detail_range("方向"), None), (detail_range("状态"), '"已成交"'),
    ]

    def formula_args(direction, extra, count_col=None, count_criterion=None):
        pairs = [(detail_range("方向"), f'"{direction}"')]
        pairs += [(rng, crit) for rng, crit in base_criteria[1:]]
        pairs += extra
        if count_col:
            pairs.append((detail_range(count_col), count_criterion))
        return ",".join(f"{rng},{crit}" for rng, crit in pairs)

    scope_rows = [
        ("全部价格条件（含指数）", "all_price_alerts_view", [], "首笔_全部警报"),
        ("个股/ETF（剔除指数）", "stocks_etfs_only_view", [(detail_range("类型"), '"<>指数"')], "首笔_个股ETF"),
        ("买入/加仓/建仓动作（含指数）", "buy_add_alerts_view", [(detail_range("动作分组"), '"买入/加仓"')], "首笔_买入动作"),
        ("买入/加仓/建仓且剔除指数", "buy_add_stocks_etfs_view", [
            (detail_range("动作分组"), '"买入/加仓"'), (detail_range("类型"), '"<>指数"'),
        ], "首笔_买入个股ETF"),
    ]
    ws.append(["范围", "执行口径", "方向", "成交笔数", "胜率", "毛损益(元)", "净损益(元)",
               "平均每笔净损益(元)", "净收益率(每笔10万)"])
    summary_cells = []
    for scope, key, extra, first_col in scope_rows:
        for mode, mode_label in (("independent_signals", "逐信号"), ("first_per_symbol_day", "同标的当日首笔")):
            mode_extra = extra + ([(detail_range(first_col), '"是"')] if mode == "first_per_symbol_day" else [])
            for direction, label in (("positive", "正买"), ("reverse", "反买")):
                r = ws.max_row + 1
                args = formula_args(label, mode_extra)
                win_args = formula_args(label, mode_extra, "净损益", '">0"')
                ws.append([
                    scope, mode_label, label,
                    f"=COUNTIFS({args})",
                    f'=IF(D{r}=0,"-",COUNTIFS({win_args})/D{r})',
                    f"=SUMIFS({detail_range('毛损益')},{args})",
                    f"=SUMIFS({detail_range('净损益')},{args})",
                    f'=IF(D{r}=0,"-",G{r}/D{r})',
                    f'=IF(D{r}=0,"-",G{r}/(D{r}*100000))',
                ])
                if key == "buy_add_alerts_view":
                    summary_cells.extend([f"G{r}", f"I{r}"])

    daily.append(["日期", "参数文件", "有效价格条件", "无行情信号",
                  "正买笔数", "正买毛损益", "正买净损益", "反买笔数", "反买毛损益", "反买净损益"])
    for item in daily_rows:
        r = daily.max_row + 1
        date = item["date"]
        common = [(detail_range("日期"), f'"{date}"'), (detail_range("状态"), '"已成交"')]
        pos_args = ",".join([f"{detail_range('方向')},\"正买\""] + [f"{rng},{crit}" for rng, crit in common])
        rev_args = ",".join([f"{detail_range('方向')},\"反买\""] + [f"{rng},{crit}" for rng, crit in common])
        daily.append([
            date, item["param_file"], item["valid_price_signals"], item["no_data_signals"],
            f"=COUNTIFS({pos_args})", f"=SUMIFS({detail_range('毛损益')},{pos_args})",
            f"=SUMIFS({detail_range('净损益')},{pos_args})",
            f"=COUNTIFS({rev_args})", f"=SUMIFS({detail_range('毛损益')},{rev_args})",
            f"=SUMIFS({detail_range('净损益')},{rev_args})",
        ])
    total_r = daily.max_row + 1
    daily.append(["合计", "", f"=SUM(C2:C{total_r - 1})", f"=SUM(D2:D{total_r - 1})",
                  f"=SUM(E2:E{total_r - 1})", f"=SUM(F2:F{total_r - 1})", f"=SUM(G2:G{total_r - 1})",
                  f"=SUM(H2:H{total_r - 1})", f"=SUM(I2:I{total_r - 1})", f"=SUM(J2:J{total_r - 1})"])

    notes.append(["项目", "内容"])
    notes.append(["回测区间", f"{summary['period']['start']} 至 {summary['period']['end']}"])
    notes.append(["有参数日期数", summary["param_files"]])
    notes.append(["缺参数跳过日期", "、".join(summary["missing_param_dates_skipped"]) or "无"])
    notes.append(["无分钟数据信号", summary["no_data_signals"]])
    notes.append(["补充：10万预算不足整手的成交", summary["below_min_lot_supplementary"]])
    notes.append(["未纳入的条件类型", json.dumps(summary["unsupported_conditions"], ensure_ascii=False)])
    for key, value in summary["assumptions"].items():
        notes.append([key, str(value)])
    notes.append(["数据源", "新浪财经5分钟K线；历史覆盖不足时使用15分钟K线，未复权"])

    def style_sheet(sheet, widths=None, freeze="A2", filter_ref=True):
        sheet.freeze_panes = freeze
        if filter_ref and sheet.max_row >= 2:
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
                cell.alignment = Alignment(vertical="center")
                if r % 2 == 1:
                    cell.fill = zebra
        for c in range(1, sheet.max_column + 1):
            letter = get_column_letter(c)
            if widths and c in widths:
                sheet.column_dimensions[letter].width = widths[c]
            else:
                values = [str(sheet.cell(r, c).value or "") for r in range(1, min(sheet.max_row, 300) + 1)]
                sheet.column_dimensions[letter].width = min(max(max(map(len, values), default=8) + 2, 10), 28)

    style_sheet(ws, widths={1: 34, 2: 20, 3: 10, 4: 12, 5: 10, 6: 16, 7: 16, 8: 22, 9: 22}, filter_ref=False)
    style_sheet(daily, widths={1: 13, 2: 38, 3: 16, 4: 14})
    style_sheet(notes, widths={1: 34, 2: 110}, filter_ref=False)
    style_sheet(detail, widths={1: 12, 2: 9, 3: 10, 4: 24, 5: 12})
    for name, width in {"原动作": 44, "参数来源": 52, "成交方式": 18,
                        "首笔_全部警报": 16, "首笔_个股ETF": 16,
                        "首笔_买入动作": 16, "首笔_买入个股ETF": 20}.items():
        detail.column_dimensions[col[name]].width = width

    for r in range(2, ws.max_row + 1):
        for c in (6, 7, 8):
            ws.cell(r, c).number_format = money_fmt
        ws.cell(r, 5).number_format = pct_fmt
        ws.cell(r, 9).number_format = pct_fmt
        for c in (6, 7, 8):
            ws.cell(r, c).alignment = Alignment(horizontal="right")
    for ref in summary_cells:
        ws[ref].fill = kpi_fill
        ws[ref].font = Font(name="Microsoft YaHei", size=10, bold=True, color="1F2937")
    for r in range(2, daily.max_row + 1):
        for c in (6, 7, 9, 10):
            daily.cell(r, c).number_format = money_fmt
    for c in range(1, daily.max_column + 1):
        daily.cell(total_r, c).fill = total_fill
        daily.cell(total_r, c).font = Font(name="Microsoft YaHei", size=10, bold=True)
    for name_col in ("毛损益", "净损益", "滑点成本", "费用(未滑点)", "整手净损益(参考)"):
        if name_col in col:
            letter = col[name_col]
            for r in range(2, max_row + 1):
                detail[f"{letter}{r}"].number_format = money_fmt
    if "单笔净收益率(%)" in col:
        letter = col["单笔净收益率(%)"]
        for r in range(2, max_row + 1):
            detail[f"{letter}{r}"].number_format = '0.00'
    for sheet, cols in ((ws, ("F", "G", "H")), (daily, ("F", "G", "I", "J"))):
        for letter in cols:
            rng = f"{letter}2:{letter}{sheet.max_row}"
            sheet.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], font=red_font))
            sheet.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], font=green_font))
    for name in ("毛损益", "净损益"):
        if name in col:
            letter = col[name]
            rng = f"{letter}2:{letter}{max_row}"
            detail.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], font=red_font))
            detail.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], font=green_font))
    for r in range(2, notes.max_row + 1):
        notes.cell(r, 2).alignment = Alignment(wrap_text=True, vertical="top")
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.forceFullCalc = True
    wb.save(path)
    return path


def main():
    args = parse_args()
    start, end = args.start, args.end
    files, unsupported = load_param_files(start, end)
    signals, unsupported2 = build_signals(files)
    unsupported.update(unsupported2)
    print(f"区间 {start} ~ {end}：{len(files)} 份参数，{len(signals)} 条有效价格条件")
    print(f"非价格/无效条件跳过：{dict(unsupported)}")

    trades = []
    coverage = []
    bar_cache = {}
    for i, signal in enumerate(signals, 1):
        symbol = signal["code"]
        cache_key = (symbol, signal["date"], args.refresh)
        if cache_key not in bar_cache:
            bar_cache[cache_key] = get_day_bars(symbol, signal["date"], args.refresh)
            if i % 20 == 0 or i == len(signals):
                print(f"  行情准备 {i}/{len(signals)}")
        df, day_rows, scale = bar_cache[cache_key]
        if day_rows is None or day_rows.empty:
            coverage.append({**signal, "status": "no_minute_data", "direction": "both"})
            continue
        exit_bar = day_rows.iloc[-1]
        exit_raw = float(exit_bar.close)
        for direction in ("positive", "reverse"):
            entry_raw, entry_bar, reason = find_entry(df, day_rows, signal, direction)
            base = {
                **signal,
                "direction": direction,
                "minute_scale": scale,
                "exit_time": exit_bar.datetime.strftime("%Y-%m-%d %H:%M"),
                "exit_raw": exit_raw,
            }
            if entry_raw is None:
                trades.append({**base, "status": "not_triggered"})
                continue
            # 主口径严格按每笔10万元等名义本金（允许小数股，便于横向比较信号）。
            fixed_qty = NOTIONAL / entry_raw
            result = pnl_for_trade(entry_raw, exit_raw, args.slippage_bps, signal["kind"], fixed_qty)
            lot_qty = position_quantity(entry_raw, args.slippage_bps, signal["kind"], symbol)
            lot_result = None
            if lot_qty > 0:
                lot_result = pnl_for_trade(entry_raw, exit_raw, args.slippage_bps, signal["kind"], lot_qty)
            trade = {
                **base,
                "status": "triggered",
                "trigger_type": signal["type"] if direction == "positive" else REVERSE_TYPE[signal["type"]],
                "entry_time": entry_bar.datetime.strftime("%Y-%m-%d %H:%M"),
                "entry_raw": entry_raw,
                "entry_reason": reason,
                **result,
                "round_lot_feasible": lot_qty > 0,
            }
            if lot_result:
                trade.update({f"lot_{k}": v for k, v in lot_result.items()})
            trades.append(trade)

    # 未触发也进入明细；统计只使用已成交记录。
    triggered = [r for r in trades if r["status"] == "triggered"]
    daily_rows = []
    for date, path, _ in files:
        day_trades = [r for r in triggered if r["date"] == date]
        row = {"date": date, "source": str(path.relative_to(BASE_DIR)), "param_file": path.name}
        for direction in ("positive", "reverse"):
            subset = [r for r in day_trades if r["direction"] == direction]
            stats = summarize(subset)
            row[f"{direction}_trades"] = stats["trades"]
            row[f"{direction}_win_rate_pct"] = stats["win_rate_pct"]
            row[f"{direction}_gross_pnl"] = stats["gross_pnl"]
            row[f"{direction}_net_pnl"] = stats["net_pnl"]
        row["valid_price_signals"] = sum(s["date"] == date for s in signals)
        row["no_data_signals"] = sum(c["date"] == date for c in coverage)
        daily_rows.append(row)

    buy_add = [r for r in triggered if r["action_group"] == "buy_add"]
    stocks_etfs = [r for r in triggered if r["kind"] != "index"]
    buy_add_stocks_etfs = [r for r in buy_add if r["kind"] != "index"]

    def view(rows):
        return {
            "independent_signals": {
                direction: summarize([r for r in rows if r["direction"] == direction])
                for direction in ("positive", "reverse")
            },
            "first_per_symbol_day": {
                direction: summarize(first_per_symbol_day([r for r in rows if r["direction"] == direction]))
                for direction in ("positive", "reverse")
            },
        }

    # 以指数分钟线识别真实交易日，区分“未生成参数”和周末/节假日。
    market_dates = set()
    try:
        index_df = load_minute("sh000001", 15)
        if index_df is not None:
            market_dates = set(index_df["datetime"].dt.strftime("%Y-%m-%d"))
    except Exception:
        pass
    session_dates = sorted(d for d in market_dates if start <= d <= end)
    param_dates = {date for date, _, _ in files}
    missing_param_dates = [d for d in session_dates if d not in param_dates]

    summary = {
        "period": {"start": start, "end": end, "generated_at": datetime.now().isoformat(timespec="seconds")},
        "assumptions": {
            "notional_per_trade": NOTIONAL,
            "share_quantity": "main stats use exact notional / raw entry price (fractional shares allowed); round-lot P&L is supplementary lot_* columns",
            "direction": "positive=original condition; reverse=flipped above/below; both long only",
            "exit": "same day last available minute bar close",
            "slippage_bps_each_side": args.slippage_bps,
            "commission_rate_each_side": COMMISSION_RATE,
            "min_commission": MIN_COMMISSION,
            "stamp_duty_sell_rate": STAMP_DUTY_RATE,
            "transfer_fee_rate_each_side": TRANSFER_FEE_RATE,
            "fills": "gap through threshold at bar open; otherwise threshold touch; no liquidity/limit-up-down model",
            "indices": "theoretical notional, not directly tradable index; separate excluding-index stats provided",
            "dedup": "same date/code/window/type/value/action duplicates removed",
        },
        "param_files": len(files),
        "param_dates": sorted(param_dates),
        "missing_param_dates_skipped": missing_param_dates,
        "valid_price_signals": len(signals),
        "unsupported_conditions": dict(unsupported),
        "no_data_signals": len(coverage),
        "below_min_lot_supplementary": sum(r.get("round_lot_feasible") is False for r in triggered),
        "all_price_alerts_view": view(triggered),
        "stocks_etfs_only_view": view(stocks_etfs),
        "buy_add_alerts_view": view(buy_add),
        "buy_add_stocks_etfs_view": view(buy_add_stocks_etfs),
        "by_action_group": {
            direction: summarize(
                [r for r in triggered if r["direction"] == direction], "action_group"
            ) for direction in ("positive", "reverse")
        },
        "by_date": daily_rows,
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    trade_df = pd.DataFrame(trades)
    if not trade_df.empty:
        front = ["date", "direction", "status", "name", "code", "kind", "alert_id",
                  "trigger_type", "value", "entry_time", "entry_raw", "exit_time", "exit_raw",
                  "gross_pnl", "fees", "slippage_cost", "net_pnl", "net_return_pct",
                  "action", "action_group", "window", "minute_scale", "source"]
        cols = [c for c in front if c in trade_df.columns] + [c for c in trade_df.columns if c not in front]
        trade_df = trade_df[cols]
    trade_df.to_csv(OUT_DIR / "monitor_trades.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(daily_rows).to_csv(OUT_DIR / "monitor_daily.csv", index=False, encoding="utf-8-sig")
    with (OUT_DIR / "monitor_summary.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    excel_path = export_excel(summary, trade_df, daily_rows)

    def print_view(title, key):
        print(f"\n=== {title} ===")
        for execution_mode, mode_label in (
            ("independent_signals", "逐信号"), ("first_per_symbol_day", "同标的当日首笔")
        ):
            for direction, label in (("positive", "正买"), ("reverse", "反买")):
                s = summary[key][execution_mode][direction]
                win_rate = f"{s['win_rate_pct']:.1f}%" if s["win_rate_pct"] is not None else "N/A"
                ret = f"{s['net_return_on_deployed_pct']:.3f}%" if s["net_return_on_deployed_pct"] is not None else "N/A"
                print(f"{mode_label} {label}: {s['trades']}笔, 胜率 {win_rate}, "
                      f"实际买入额 {s['capital']:.0f}, 毛损益 {s['gross_pnl']:.2f}, "
                      f"净损益 {s['net_pnl']:.2f}, 净收益率 {ret}")

    print_view("全部价格条件（含指数，每笔预算10万）", "all_price_alerts_view")
    print_view("仅个股/ETF（剔除指数）", "stocks_etfs_only_view")
    print_view("仅原动作=买入/加仓/建仓（含指数）", "buy_add_alerts_view")
    print_view("仅原动作=买入/加仓/建仓，且剔除指数", "buy_add_stocks_etfs_view")
    print("\n=== 按原动作分组：净损益 / 笔数 ===")
    for direction, label in (("positive", "正买"), ("reverse", "反买")):
        groups = summary["by_action_group"][direction]
        print(label + ": " + " | ".join(
            f"{group} {stats['net_pnl']:.0f}/{stats['trades']}" for group, stats in groups.items()
        ))
    print(f"\n无分钟数据的信号-方向记录未成交；缺行情信号 {len(coverage)} 条。")
    print(f"Excel: {excel_path}")
    print(f"明细: {OUT_DIR / 'monitor_trades.csv'}")
    print(f"逐日: {OUT_DIR / 'monitor_daily.csv'}")


if __name__ == "__main__":
    main()
