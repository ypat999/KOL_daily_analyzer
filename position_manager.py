import json
import os
from datetime import datetime
from momentum_analyzer import get_stock_kline, calculate_momentum_factors, get_index_kline
from market_symbols import normalize, strip_prefix
from stage_timer import stage

POSITION_FILE = os.path.join("config", "positions.json")

def load_positions():
    """加载持仓数据

    持仓 code 统一存规范代码（sh/sz 前缀，见 market_symbols）；
    历史裸 6 位旧数据在读取时自动规范化并回写，之后消费端拿到的都是带前缀 code。
    """
    if not os.path.exists(POSITION_FILE):
        return {"stocks": [], "indices": [], "last_update": None}

    try:
        with open(POSITION_FILE, 'r', encoding='utf-8') as f:
            positions = json.load(f)
    except Exception as e:
        print(f"加载持仓数据失败: {e}")
        return {"stocks": [], "indices": [], "last_update": None}

    def _normalize_record(rec, kind):
        raw = str(rec.get("code", "") or "").strip()
        if not raw or raw == "000000":  # 000000 为现金占位码，保持原样作哨兵
            return False
        c = normalize(raw, kind) or raw
        if c != raw:
            rec["code"] = c
            return True
        return False

    changed = False
    for rec in positions.get("stocks", []):
        changed = _normalize_record(rec, "stock") or changed
    for rec in positions.get("indices", []):
        # index 持仓里可能混有 ETF(如 sh512880) 与真指数，用默认推断（5xx→sh、15/16/18→sz、399→sz 等规则一致）
        changed = _normalize_record(rec, None) or changed
    if changed:
        try:
            save_positions(positions)
        except Exception:
            pass
    return positions

def save_positions(positions):
    """保存持仓数据"""
    positions["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(POSITION_FILE, 'w', encoding='utf-8') as f:
            json.dump(positions, f, ensure_ascii=False, indent=2)
        print(f"持仓数据已保存到 {POSITION_FILE}")
        return True
    except Exception as e:
        print(f"保存持仓数据失败: {e}")
        return False

def record_sale_execution(code, shares, price, fee=0.0, account=None,
                          alert_id=None, note=""):
    """登记一笔已确认卖出，并同步持仓和已录入现金。

    这是人工确认实际成交后的账务入口，不是交易接口。
    - shares/price 必须来自券商成交回报，不能由“减仓50%”自动推定；
    - 现金条目存在时，按 shares*price-fee 增加现金；
    - 未录入现金条目时不凭空创建完整现金账，只更新证券数量并提示总资产仍不完整。
    """
    code = normalize(code, None) or str(code or "")
    code6 = strip_prefix(code)
    shares = int(shares)
    price = float(price)
    fee = float(fee or 0)
    if shares <= 0 or price <= 0:
        raise ValueError("成交股数和成交均价必须大于0")
    if fee < 0:
        raise ValueError("费用不能为负")

    positions = load_positions()
    matches = []
    for group in ("stocks", "indices"):
        for rec in positions.get(group, []):
            if strip_prefix(rec.get("code")) != code6:
                continue
            if account and rec.get("account") != account:
                continue
            matches.append((group, rec))
    if not matches:
        raise ValueError(f"未找到持仓 {code}" + (f" / 账户 {account}" if account else ""))
    if len(matches) > 1:
        accounts = sorted({str(rec.get("account")) for _, rec in matches})
        raise ValueError(f"同一代码存在多个账户 {accounts}，请用 --account 指定")

    group, rec = matches[0]
    held = int(float(rec.get("shares", 0) or 0))
    if shares > held:
        raise ValueError(f"卖出 {shares} 股超过当前记录持仓 {held} 股；请先核对并更新持仓")

    proceeds = round(shares * price - fee, 2)
    rec["shares"] = held - shares
    rec["last_execution_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cash_rec = None
    for candidate in positions.get("stocks", []):
        if strip_prefix(candidate.get("code")) == "000000" or "现金" in str(candidate.get("name", "")):
            cash_rec = candidate
            break
    cash_before = None
    if cash_rec is not None:
        cash_before = float(cash_rec.get("shares", 0) or 0)
        cash_rec["shares"] = cash_before + proceeds

    if not save_positions(positions):
        raise RuntimeError("持仓保存失败，成交未登记")

    execution = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "code": rec.get("code"), "name": rec.get("name"), "side": "sell",
        "shares": shares, "price": price, "fee": fee,
        "net_proceeds": proceeds, "account": rec.get("account"),
        "alert_id": alert_id, "note": note,
        "remaining_shares": rec["shares"],
        "cash_updated": cash_rec is not None,
    }
    try:
        log_path = os.path.join("data", "trade_executions.jsonl")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(execution, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[成交登记] 持仓已更新，但成交流水写入失败: {e}")

    return execution


def add_stock_position(code, name, shares, cost_price, account="default"):
    """添加股票持仓
    
    Args:
        code: 股票代码（6位或带 sh/sz 前缀，如 "600519"/"sh600519"）
        name: 股票名称 (如 "贵州茅台")
        shares: 持仓股数
        cost_price: 成本价
        account: 账户名称 (如 "海通证券")
    """
    code = normalize(code, "stock") or str(code or "").strip()
    if strip_prefix(code) == "000000":
        code = "000000"  # 现金占位码保持裸码哨兵，便于各处识别
    positions = load_positions()
    
    new_stock = {
        "code": code,
        "name": name,
        "shares": shares,
        "cost_price": cost_price,
        "account": account,
        "add_date": datetime.now().strftime("%Y-%m-%d")
    }
    
    existing_idx = None
    for i, s in enumerate(positions["stocks"]):
        if strip_prefix(s["code"]) == strip_prefix(code) and s["account"] == account:
            existing_idx = i
            break
    
    if existing_idx is not None:
        positions["stocks"][existing_idx] = new_stock
        print(f"更新持仓: {name}({code}) - {shares}股 @ {cost_price}")
    else:
        positions["stocks"].append(new_stock)
        print(f"添加持仓: {name}({code}) - {shares}股 @ {cost_price}")
    
    return save_positions(positions)

def add_index_position(code, name, shares, cost_price, account="default"):
    """添加指数/ETF持仓"""
    code = normalize(code, None) or str(code or "").strip()
    positions = load_positions()
    
    new_index = {
        "code": code,
        "name": name,
        "shares": shares,
        "cost_price": cost_price,
        "account": account,
        "add_date": datetime.now().strftime("%Y-%m-%d")
    }
    
    existing_idx = None
    for i, s in enumerate(positions["indices"]):
        if strip_prefix(s["code"]) == strip_prefix(code) and s["account"] == account:
            existing_idx = i
            break
    
    if existing_idx is not None:
        positions["indices"][existing_idx] = new_index
        print(f"更新持仓: {name}({code}) - {shares}份 @ {cost_price}")
    else:
        positions["indices"].append(new_index)
        print(f"添加持仓: {name}({code}) - {shares}份 @ {cost_price}")
    
    return save_positions(positions)

def remove_position(code, account="default", is_index=False):
    """删除持仓"""
    positions = load_positions()
    key = "indices" if is_index else "stocks"
    
    for i, p in enumerate(positions[key]):
        if strip_prefix(p["code"]) == strip_prefix(code) and p["account"] == account:
            removed = positions[key].pop(i)
            print(f"已删除: {removed['name']}({code})")
            return save_positions(positions)
    
    print(f"未找到持仓: {code}")
    return False

def list_positions():
    """列出所有持仓"""
    positions = load_positions()
    
    print("\n" + "=" * 60)
    print("当前持仓列表")
    print("=" * 60)
    
    if positions["stocks"]:
        print("\n【股票持仓】")
        print("-" * 40)
        for s in positions["stocks"]:
            print(f"  {s['name']}({s['code']}) - {s['shares']}股 @ {s['cost_price']} - 账户: {s['account']}")
    
    if positions["indices"]:
        print("\n【指数/ETF持仓】")
        print("-" * 40)
        for idx in positions["indices"]:
            print(f"  {idx['name']}({idx['code']}) - {idx['shares']}份 @ {idx['cost_price']} - 账户: {idx['account']}")
    
    if not positions["stocks"] and not positions["indices"]:
        print("\n暂无持仓数据")
    
    print(f"\n最后更新: {positions.get('last_update', 'N/A')}")
    print("=" * 60)
    
    return positions

def analyze_position_momentum():
    """分析持仓的动量因子
    
    Returns:
        dict: 持仓动量分析结果
    """
    positions = load_positions()
    results = {
        "stocks": [],
        "indices": [],
        "analysis_date": datetime.now().strftime("%Y-%m-%d"),
        "total_market_value": 0,
        "total_profit_loss": 0
    }
    
    print("\n" + "=" * 50)
    print("持仓动量分析")
    print("=" * 50)
    
    for stock in positions["stocks"]:
        code = stock["code"]
        name = stock["name"]
        shares = stock["shares"]
        cost_price = stock["cost_price"]
        account = stock.get("account", "default")
        
        print(f"\n分析股票: {name}({code})")
        df = get_stock_kline(code)
        
        if df is not None:
            factors = calculate_momentum_factors(df)
            latest_price = float(df['收盘'].iloc[-1])
            market_value = latest_price * shares
            profit_loss = (latest_price - cost_price) * shares
            profit_pct = (latest_price / cost_price - 1) * 100
            
            if factors:
                stock_result = {
                    "code": code,
                    "name": name,
                    "shares": shares,
                    "cost_price": cost_price,
                    "latest_price": latest_price,
                    "market_value": round(market_value, 2),
                    "profit_loss": round(profit_loss, 2),
                    "profit_pct": round(profit_pct, 2),
                    "account": account,
                    "momentum_factors": factors
                }
                results["stocks"].append(stock_result)
                results["total_market_value"] += market_value
                results["total_profit_loss"] += profit_loss
                
                print(f"  最新价: {latest_price:.2f} | 成本: {cost_price:.2f}")
                print(f"  盈亏: {profit_loss:+.2f} ({profit_pct:+.2f}%)")
                print(f"  20日收益率: {factors['return_20d']}%")
                print(f"  60日收益率: {factors['return_60d']}%")
                if factors['trend_strength']:
                    print(f"  趋势强度: {factors['trend_strength']['trend_level']} ({factors['trend_strength']['overall_strength']})")
                if factors.get('breakout') and factors['breakout'].get('is_new_high'):
                    print(f"  ★★★ 20日新高突破!")
        else:
            print(f"  无法获取数据")
    
    for idx in positions["indices"]:
        code = idx["code"]
        name = idx["name"]
        shares = idx["shares"]
        cost_price = idx["cost_price"]
        account = idx.get("account", "default")
        
        print(f"\n分析指数/ETF: {name}({code})")
        df = get_index_kline(code)
        
        if df is not None:
            factors = calculate_momentum_factors(df)
            latest_price = float(df['收盘'].iloc[-1])
            market_value = latest_price * shares
            profit_loss = (latest_price - cost_price) * shares
            profit_pct = (latest_price / cost_price - 1) * 100
            
            if factors:
                idx_result = {
                    "code": code,
                    "name": name,
                    "shares": shares,
                    "cost_price": cost_price,
                    "latest_price": latest_price,
                    "market_value": round(market_value, 2),
                    "profit_loss": round(profit_loss, 2),
                    "profit_pct": round(profit_pct, 2),
                    "account": account,
                    "momentum_factors": factors
                }
                results["indices"].append(idx_result)
                results["total_market_value"] += market_value
                results["total_profit_loss"] += profit_loss
                
                print(f"  最新价: {latest_price:.2f} | 成本: {cost_price:.2f}")
                print(f"  盈亏: {profit_loss:+.2f} ({profit_pct:+.2f}%)")
                print(f"  20日收益率: {factors['return_20d']}%")
                print(f"  60日收益率: {factors['return_60d']}%")
                if factors['trend_strength']:
                    print(f"  趋势强度: {factors['trend_strength']['trend_level']} ({factors['trend_strength']['overall_strength']})")
        else:
            print(f"  无法获取数据")
    
    return results

def check_position_match_kol(positions, kol_targets):
    """检查持仓与KOL推荐的匹配性
    
    Args:
        positions: 持仓数据
        kol_targets: KOL推荐的标的 (从momentum_analyzer提取)
    
    Returns:
        dict: 匹配分析结果
    """
    match_results = {
        "matched_stocks": [],
        "matched_indices": [],
        "unmatched_positions": [],
        "unmatched_kol_stocks": [],
        "unmatched_kol_indices": [],
        "analysis_date": datetime.now().strftime("%Y-%m-%d")
    }
    
    position_stock_codes = set()
    for s in positions.get("stocks", []):
        position_stock_codes.add(s["code"])
    
    position_index_codes = set()
    for idx in positions.get("indices", []):
        position_index_codes.add(idx["code"])
    
    kol_stock_codes = set()
    for s in kol_targets.get("stocks", []):
        kol_stock_codes.add(s.get("code", ""))
    
    kol_index_codes = set()
    for idx in kol_targets.get("indices", []):
        kol_index_codes.add(idx.get("code", ""))
    
    matched_stock_codes = position_stock_codes & kol_stock_codes
    matched_index_codes = position_index_codes & kol_index_codes
    
    for code in matched_stock_codes:
        pos_info = next((s for s in positions.get("stocks", []) if s["code"] == code), None)
        kol_info = next((s for s in kol_targets.get("stocks", []) if s.get("code") == code), None)
        match_results["matched_stocks"].append({
            "code": code,
            "position": pos_info,
            "kol_info": kol_info,
            "match_type": "持仓与KOL推荐一致"
        })
    
    for code in matched_index_codes:
        pos_info = next((idx for idx in positions.get("indices", []) if idx["code"] == code), None)
        kol_info = next((idx for idx in kol_targets.get("indices", []) if idx.get("code") == code), None)
        match_results["matched_indices"].append({
            "code": code,
            "position": pos_info,
            "kol_info": kol_info,
            "match_type": "持仓与KOL推荐一致"
        })
    
    for s in positions.get("stocks", []):
        if s["code"] not in matched_stock_codes:
            match_results["unmatched_positions"].append({
                "code": s["code"],
                "name": s["name"],
                "type": "股票",
                "status": "持仓但未被KOL推荐"
            })
    
    for idx in positions.get("indices", []):
        if idx["code"] not in matched_index_codes:
            match_results["unmatched_positions"].append({
                "code": idx["code"],
                "name": idx["name"],
                "type": "指数",
                "status": "持仓但未被KOL推荐"
            })
    
    for s in kol_targets.get("stocks", []):
        code = s.get("code", "")
        if code and code not in matched_stock_codes:
            match_results["unmatched_kol_stocks"].append({
                "code": code,
                "name": s.get("name", ""),
                "reasons": s.get("reasons", []),
                "status": "KOL推荐但未持仓"
            })
    
    for idx in kol_targets.get("indices", []):
        code = idx.get("code", "")
        if code and code not in matched_index_codes:
            match_results["unmatched_kol_indices"].append({
                "code": code,
                "name": idx.get("name", ""),
                "reasons": idx.get("reasons", []),
                "status": "KOL推荐但未持仓"
            })
    
    return match_results

def format_match_report(match_results):
    """格式化匹配分析报告"""
    report_lines = []
    report_lines.append("\n" + "=" * 60)
    report_lines.append("持仓与KOL推荐匹配分析")
    report_lines.append(f"分析日期: {match_results['analysis_date']}")
    report_lines.append("=" * 60)
    
    if match_results["matched_stocks"] or match_results["matched_indices"]:
        report_lines.append("\n【持仓与KOL推荐一致】✓")
        report_lines.append("-" * 40)
        for m in match_results["matched_stocks"]:
            pos = m["position"]
            report_lines.append(f"  ★ {pos['name']}({pos['code']}) - 持仓: {pos['shares']}股")
            if m.get("kol_info"):
                reasons = m["kol_info"].get("reasons", [])
                if reasons:
                    report_lines.append(f"    KOL关注原因: {'; '.join(reasons)}")
        for m in match_results["matched_indices"]:
            pos = m["position"]
            report_lines.append(f"  ★ {pos['name']}({pos['code']}) - 持仓: {pos['shares']}份")
            if m.get("kol_info"):
                reasons = m["kol_info"].get("reasons", [])
                if reasons:
                    report_lines.append(f"    KOL关注原因: {'; '.join(reasons)}")
    
    if match_results["unmatched_positions"]:
        report_lines.append("\n【持仓但未被KOL推荐】⚠")
        report_lines.append("-" * 40)
        for u in match_results["unmatched_positions"]:
            report_lines.append(f"  - {u['name']}({u['code']}) [{u['type']}]")
    
    if match_results["unmatched_kol_stocks"] or match_results["unmatched_kol_indices"]:
        report_lines.append("\n【KOL推荐但未持仓】💡")
        report_lines.append("-" * 40)
        for u in match_results["unmatched_kol_stocks"]:
            reasons = u.get("reasons", [])
            reason_str = f" - {'; '.join(reasons)}" if reasons else ""
            report_lines.append(f"  + {u['name']}({u['code']}) [股票]{reason_str}")
        for u in match_results["unmatched_kol_indices"]:
            reasons = u.get("reasons", [])
            reason_str = f" - {'; '.join(reasons)}" if reasons else ""
            report_lines.append(f"  + {u['name']}({u['code']}) [指数]{reason_str}")
    
    total_matched = len(match_results["matched_stocks"]) + len(match_results["matched_indices"])
    total_positions = total_matched + len(match_results["unmatched_positions"])
    total_kol = total_matched + len(match_results["unmatched_kol_stocks"]) + len(match_results["unmatched_kol_indices"])
    
    report_lines.append("\n" + "-" * 40)
    report_lines.append(f"匹配统计: {total_matched}/{total_positions} 持仓被KOL推荐")
    report_lines.append(f"潜在机会: {len(match_results['unmatched_kol_stocks']) + len(match_results['unmatched_kol_indices'])} 个KOL推荐未持仓")
    report_lines.append("=" * 60)
    
    return "\n".join(report_lines)

def calculate_portfolio_risk(positions=None):
    """计算持仓组合风险
    
    包含：
    1. 仓位集中度（单一标的占比）
    2. 板块集中度
    3. 组合最大回撤
    4. 持仓间相关性
    5. 组合Beta（相对大盘）
    
    Args:
        positions: 持仓数据，默认从文件加载
    
    Returns:
        dict: 组合风险分析结果
    """
    import numpy as np
    
    if positions is None:
        positions = load_positions()
    
    raw_stocks = positions.get("stocks", [])
    # 000000/“现金持仓”是资金哨兵，不是股票；ETF 在 indices 中，也必须计入账户仓位。
    stocks = [
        s for s in raw_stocks
        if strip_prefix(s.get("code", "")) != "000000" and "现金" not in str(s.get("name", ""))
    ]
    etfs = positions.get("indices", [])
    cash_value = sum(
        float(s.get("shares", 0) or 0)
        for s in raw_stocks
        if strip_prefix(s.get("code", "")) == "000000" or "现金" in str(s.get("name", ""))
    )
    if not stocks and not etfs:
        return None

    # 1. 仓位集中度：统一以“证券市值 + 已录入现金”的账户总资产为分母。
    # 旧版只统计股票且把现金当股票，导致单一个股权重被显著高估、ETF 仓位被遗漏。
    market_value = 0.0
    stock_value = 0.0
    etf_value = 0.0
    position_values = []
    instruments = [("stock", s) for s in stocks] + [("etf", s) for s in etfs]
    for asset_type, s in instruments:
        df = None
        try:
            if asset_type == "stock":
                df = get_stock_kline(s["code"], days=5)
            else:
                df = get_index_kline(s["code"], days=5)
        except Exception:
            df = None

        price_date = None
        if df is not None and len(df) > 0:
            current_price = float(df['收盘'].iloc[-1])
            if '日期' in df.columns:
                try:
                    price_date = str(df['日期'].iloc[-1])[:10]
                except Exception:
                    price_date = None
            data_status = "ok"
        else:
            current_price = float(s.get("cost_price", 0) or 0)
            data_status = "cost_fallback"
        value = current_price * float(s.get("shares", 0) or 0)
        market_value += value
        if asset_type == "stock":
            stock_value += value
        else:
            etf_value += value
        position_values.append({
            "code": s["code"],
            "name": s["name"],
            "asset_type": asset_type,
            "shares": s.get("shares"),
            "latest_price": round(current_price, 4),
            "price_date": price_date,
            "data_status": data_status,
            "value": round(value, 2),
            "weight": 0,  # 稍后按账户总资产计算
        })

    if market_value == 0:
        return None

    cash_recorded = cash_value > 0 or any(
        strip_prefix(s.get("code", "")) == "000000" or "现金" in str(s.get("name", ""))
        for s in raw_stocks
    )
    total_assets = market_value + cash_value
    for pv in position_values:
        pv["weight"] = round(pv["value"] / total_assets * 100, 2)
        pv["weight_of_securities"] = round(pv["value"] / market_value * 100, 2)

    # 按账户权重排序；证券内部集中度另算，避免现金稀释后忽略权益仓单押。
    position_values.sort(key=lambda x: x["weight"], reverse=True)
    max_weight = position_values[0]["weight"] if position_values else 0
    top3_weight = sum(pv["weight"] for pv in position_values[:3])
    max_security_position = max(position_values, key=lambda x: x["weight_of_securities"], default=None)
    max_security_weight = max_security_position["weight_of_securities"] if max_security_position else 0
    top3_security_weight = sum(
        pv["weight_of_securities"]
        for pv in sorted(position_values, key=lambda x: x["weight_of_securities"], reverse=True)[:3]
    )

    # 2. 行业集中度：代码前三位只是交易代码片段，不能代表行业，停止输出伪行业分布。
    # 真正的行业归属可由 F10/行业强弱模块获得，不能用 000/002/600 分组替代。
    sector_concentration = {}
    sector_concentration_ratio = None
    
    # 3. 组合最大回撤 & 4. 相关性 & 5. Beta
    # 获取每只股票的历史收益率序列
    returns_data = {}
    benchmark_returns = None
    
    # 获取基准（上证指数）收益率
    try:
        bench_df = get_index_kline("000001", days=60)
        if bench_df is not None and len(bench_df) > 20:
            bench_close = bench_df['收盘'].values.astype(float)
            benchmark_returns = np.diff(bench_close) / bench_close[:-1]
    except Exception:
        pass
    
    for s in stocks:
        try:
            df = get_stock_kline(s["code"], days=60)
            if df is not None and len(df) > 20:
                close = df['收盘'].values.astype(float)
                returns = np.diff(close) / close[:-1]
                returns_data[s["code"]] = returns
        except Exception:
            continue
    
    # 组合等权收益率
    portfolio_returns = None
    if returns_data:
        min_len = min(len(r) for r in returns_data.values())
        aligned_returns = np.column_stack([r[-min_len:] for r in returns_data.values()])
        portfolio_returns = np.mean(aligned_returns, axis=1)
    
    # 最大回撤
    max_drawdown = 0
    if portfolio_returns is not None and len(portfolio_returns) > 0:
        cum_returns = np.cumprod(1 + portfolio_returns)
        running_max = np.maximum.accumulate(cum_returns)
        drawdowns = (cum_returns - running_max) / running_max
        max_drawdown = float(np.min(drawdowns)) * 100
    
    # 相关性矩阵
    correlation_matrix = None
    if len(returns_data) >= 2:
        min_len = min(len(r) for r in returns_data.values())
        aligned = np.column_stack([r[-min_len:] for r in returns_data.values()])
        if aligned.shape[1] >= 2:
            corr = np.corrcoef(aligned, rowvar=False)
            codes = list(returns_data.keys())
            correlation_matrix = {
                "codes": codes,
                "matrix": np.round(corr, 2).tolist(),
            }
            # 平均相关性（排除对角线）
            n = corr.shape[0]
            if n > 1:
                off_diag = corr[~np.eye(n, dtype=bool)]
                avg_correlation = float(np.mean(off_diag))
            else:
                avg_correlation = 0
        else:
            avg_correlation = 0
    else:
        avg_correlation = 0
    
    # 组合Beta
    portfolio_beta = None
    if portfolio_returns is not None and benchmark_returns is not None:
        min_len = min(len(portfolio_returns), len(benchmark_returns))
        if min_len > 10:
            port = portfolio_returns[-min_len:]
            bench = benchmark_returns[-min_len:]
            bench_var = np.var(bench)
            if bench_var > 0:
                portfolio_beta = float(np.cov(port, bench)[0, 1] / bench_var)
    
    # 风险评级
    risk_warnings = []
    if max_weight > 30:
        risk_warnings.append(f"单一标的「{position_values[0]['name']}」占比{max_weight}%过高（>30%）")
    if top3_weight > 60:
        risk_warnings.append(f"前三大持仓占账户总资产{top3_weight}%过高（>60%）")
    if max_security_weight > 50 and max_security_position:
        risk_warnings.append(
            f"「{max_security_position['name']}」占证券市值{max_security_weight}%"
            f"（权重分母口径{max_security_position['weight']}%），权益仓内部高度集中"
        )
    # 行业集中度暂不根据代码段伪造；待接入统一行业分类后再启用阈值告警。
    if avg_correlation > 0.7:
        risk_warnings.append(f"持仓间平均相关性{avg_correlation:.2f}过高（>0.7），分散度不足")
    if max_drawdown < -15:
        risk_warnings.append(f"组合近期最大回撤{max_drawdown:.1f}%较大")
    if portfolio_beta is not None and portfolio_beta > 1.3:
        risk_warnings.append(f"组合Beta={portfolio_beta:.2f}偏高，波动大于大盘")
    
    if not risk_warnings:
        risk_level = "未见显性预警，不等于低风险"
    elif len(risk_warnings) <= 2:
        risk_level = "存在需关注项"
    else:
        risk_level = "多项风险预警"
    
    return {
        # 保留 total_value 旧字段，语义明确为“证券总市值”，避免下游误当总资产。
        "total_value": round(market_value, 2),
        "market_value": round(market_value, 2),
        "stock_value": round(stock_value, 2),
        "etf_value": round(etf_value, 2),
        "cash_value": round(cash_value, 2),
        # 未录入现金时，账户总资产未知；不得把证券市值伪装成总资产。
        "total_assets": round(total_assets, 2) if cash_recorded else None,
        "weight_denominator": round(total_assets, 2),
        "weight_basis": "account_total_assets" if cash_recorded else "securities_market_value",
        "cash_recorded": cash_recorded,
        "stock_position_pct": round(stock_value / total_assets * 100, 2),
        "equity_position_pct": round(market_value / total_assets * 100, 2),
        "cash_weight_pct": round(cash_value / total_assets * 100, 2),
        "position_count": len(stocks) + len(etfs),
        "position_weights": position_values,
        "max_single_weight": max_weight,
        "top3_weight": round(top3_weight, 2),
        "max_security_weight": round(max_security_weight, 2),
        "top3_security_weight": round(top3_security_weight, 2),
        "sector_concentration": sector_concentration,
        "sector_concentration_ratio": sector_concentration_ratio,
        "history_scope": "仅股票等权，不含ETF；不代表账户真实收益、回撤或Beta",
        "max_drawdown": round(max_drawdown, 2),
        "avg_correlation": round(avg_correlation, 2),
        "correlation_matrix": correlation_matrix,
        "portfolio_beta": round(portfolio_beta, 2) if portfolio_beta else None,
        "risk_level": risk_level,
        "risk_warnings": risk_warnings,
    }


def format_portfolio_risk_report(risk_data):
    """格式化组合风险报告
    
    Args:
        risk_data: calculate_portfolio_risk() 返回的结果
    
    Returns:
        str: 格式化的风险报告文本
    """
    if not risk_data:
        return ""
    
    lines = []
    lines.append("=" * 60)
    lines.append("持仓组合风险分析报告")
    lines.append("=" * 60)
    
    total_value = risk_data.get("total_value", risk_data.get("market_value", 0))
    basis = risk_data.get("weight_basis", "account_total_assets" if risk_data.get("cash_recorded") else "securities_market_value")
    denominator = risk_data.get("weight_denominator", total_value)
    basis_label = "账户总资产（含已录入现金）" if basis == "account_total_assets" else "证券市值（现金未录入，非账户总资产）"
    lines.append(f"\n【组合概览｜权重分母={basis_label}】")
    if risk_data.get("total_assets") is not None:
        lines.append(f"  账户总资产: ¥{risk_data['total_assets']:,.2f}")
    else:
        lines.append("  账户总资产: 未知（positions.json 未录入现金）")
    lines.append(f"  证券总市值: ¥{total_value:,.2f}"
                 f"（股票 ¥{risk_data.get('stock_value', 0):,.2f} / "
                 f"ETF ¥{risk_data.get('etf_value', 0):,.2f}）")
    if risk_data.get("cash_recorded"):
        lines.append(f"  已录入现金: ¥{risk_data.get('cash_value', 0):,.2f}"
                     f"（{risk_data.get('cash_weight_pct', 0):.2f}%）")
    else:
        lines.append("  现金: 未在 positions.json 录入；下列权重仅以证券市值为分母，"
                     "不得表述为占账户总资产比例")
    lines.append(f"  股票市值/权重分母: {risk_data.get('stock_position_pct', 0):.2f}% | "
                 f"证券市值/权重分母: {risk_data.get('equity_position_pct', 0):.2f}%"
                 + ("" if basis == "account_total_assets" else "（不是账户总仓位）"))
    lines.append(f"  持仓数量: {risk_data['position_count']}只（含ETF）")
    lines.append(f"  风险等级: {risk_data['risk_level']}（仅集中度/历史股票风险代理指标）")

    lines.append(f"\n【标的集中度｜以下权重分母：{basis_label}】")
    lines.append(f"  最大单一标的权重: {risk_data['max_single_weight']}%")
    lines.append(f"  前三大标的权重: {risk_data['top3_weight']}%")
    if risk_data.get("max_security_weight") is not None:
        lines.append(f"  最大单一标的占证券市值: {risk_data['max_security_weight']}%"
                     f"（权益仓内部集中度）")
    lines.append(f"  各持仓权重与行情日期:")
    for pv in risk_data['position_weights']:
        date_note = pv.get("price_date") or "日期未知"
        if pv.get("data_status") == "cost_fallback":
            date_note = "行情缺失，以成本价兜底"
        security_weight = pv.get("weight_of_securities")
        security_note = f" / 证券内{security_weight}%" if security_weight is not None else ""
        weight_label = "总资产口径" if basis == "account_total_assets" else "证券市值口径"
        lines.append(
            f"    {pv['name']}({pv['code']})[{pv.get('asset_type', 'stock')}]: "
            f"{weight_label}{pv['weight']}%{security_note} (¥{pv['value']:,.2f}) | "
            f"计价 {pv.get('latest_price')}，数据日 {date_note}"
        )

    lines.append(f"\n【行业集中度】未计算：现有代码前三位不是行业分类，禁止将其解释为板块集中度。")

    lines.append(f"\n【历史波动风险｜非账户真实口径】")
    lines.append(f"  计算范围: {risk_data.get('history_scope', '仅股票等权')}")
    lines.append(f"  股票等权组合近期最大回撤: {risk_data['max_drawdown']}%")
    lines.append(f"  股票持仓间平均相关性: {risk_data['avg_correlation']}")
    if risk_data.get('portfolio_beta'):
        lines.append(f"  股票等权组合Beta: {risk_data['portfolio_beta']}（相对上证指数）")
    
    if risk_data['risk_warnings']:
        lines.append(f"\n【⚠️ 风险预警】")
        for w in risk_data['risk_warnings']:
            lines.append(f"  ⚠️ {w}")
    else:
        lines.append(f"\n【风险预警】无显著风险")
    
    lines.append("=" * 60)
    
    return "\n".join(lines)


# ==================== F10 基本面与新闻公告抓取 ====================

def _safe_float(v):
    """安全转 float，nan/inf/None 返回 None（akshare 偶发 nan）"""
    if v is None:
        return None
    try:
        import math
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


def fetch_stock_f10(code):
    """抓取个股F10基本面信息
    
    整合公司概况 + 主要股东 + 财务摘要（最近4期）
    
    Args:
        code: 股票代码（6位或带 sh/sz 前缀，如 "600519"/"sh600519"）
    
    Returns:
        dict 或 None: 包含 profile、shareholders、financials 三个子项
    """
    import akshare as ak
    code = strip_prefix(code) or str(code or "").strip()
    
    result = {"profile": None, "shareholders": None, "financials": None}
    
    # 1. 公司概况（巨潮资讯）
    try:
        df = ak.stock_profile_cninfo(symbol=code)
        if df is not None and len(df) > 0:
            row = df.iloc[0]
            result["profile"] = {
                "name": str(row.get("公司名称", "")),
                "industry": str(row.get("所属行业", "")),
                "market": str(row.get("所属市场", "")),
                "list_date": str(row.get("上市日期", "")),
                "registered_capital": str(row.get("注册资金", "")),
                "main_business": str(row.get("主营业务", ""))[:200],
            }
    except Exception as e:
        print(f"  获取{code}公司概况失败: {e}")
    
    # 2. 主要股东（巨潮资讯）
    try:
        df = ak.stock_main_stock_holder(stock=code)
        if df is not None and len(df) > 0:
            # 按截至日期取最新一期
            latest_date = df["截至日期"].iloc[0] if "截至日期" in df.columns else None
            latest_df = df[df["截至日期"] == latest_date] if latest_date else df.head(10)
            
            top5 = []
            for _, row in latest_df.head(5).iterrows():
                top5.append({
                    "name": str(row.get("股东名称", "")),
                    "shares": _safe_float(row.get("持股数量")),
                    "ratio": _safe_float(row.get("持股比例")),
                    "type": str(row.get("股本性质", "")),
                })
            
            total_holders = None
            if "股东总数" in latest_df.columns:
                vals = latest_df["股东总数"].dropna()
                total_holders = float(vals.iloc[0]) if len(vals) > 0 else None
            
            result["shareholders"] = {
                "as_of_date": str(latest_date),
                "top5": top5,
                "total_holders": total_holders,
            }
    except Exception as e:
        print(f"  获取{code}主要股东失败: {e}")
    
    # 3. 财务摘要（新浪，取最近4期）
    try:
        df = ak.stock_financial_abstract(symbol=code)
        if df is not None and len(df) > 0:
            # 日期列从第3列开始
            date_cols = [c for c in df.columns if c not in ("选项", "指标")]
            recent_dates = date_cols[:4] if len(date_cols) >= 4 else date_cols
            
            financials = []
            # 关键指标行
            key_metrics = ["归母净利润", "营业总收入", "营业成本", "净利润", "基本每股收益"]
            for metric in key_metrics:
                row = df[df["指标"] == metric]
                if len(row) > 0:
                    values = {}
                    for d in recent_dates:
                        val = row[d].iloc[0]
                        values[d] = _safe_float(val)
                    financials.append({"metric": metric, "values": values})
            
            result["financials"] = {
                "report_dates": recent_dates,
                "metrics": financials,
            }
    except Exception as e:
        print(f"  获取{code}财务摘要失败: {e}")
    
    # 至少有一个数据源成功才返回
    if not any(result.values()):
        return None
    
    return result


def fetch_stock_news(code, limit=5):
    """抓取个股近期新闻（yfinance优先，东财备用）

    注意：yfinance 新闻为英文、主要覆盖大盘股；东财恢复后自动补充中文新闻。

    Args:
        code: 股票代码（6位或带 sh/sz 前缀）
        limit: 返回条数上限

    Returns:
        list: 新闻列表，每条含 title/time/source/summary/link
    """
    code = strip_prefix(code) or str(code or "").strip()
    # 方案1：yfinance 新闻（非东财源，东财接口不可用）
    try:
        import yfinance as yf
        symbol = f"{code}.SS" if code.startswith(("6", "9")) else f"{code}.SZ"
        news = yf.Ticker(symbol).news
        news_list = []
        for item in news[:limit]:
            c = item.get("content") or {}
            title = str(c.get("title", ""))
            if not title:
                continue
            provider = c.get("provider") or {}
            if isinstance(provider, dict):
                source = str(provider.get("displayName", ""))
            else:
                source = str(provider)
            news_list.append({
                "title": title,
                "time": str(c.get("pubDate", "")),
                "source": source,
                "summary": str(c.get("summary", ""))[:100],
                "link": str(c.get("canonicalUrl", "")),
            })
        if news_list:
            return news_list
    except Exception as e:
        print(f"  yfinance获取{code}新闻失败: {e}")

    # 方案2：东财新闻接口（备用）
    try:
        import akshare as ak
        df = ak.stock_news_em(symbol=code)
        if df is None or len(df) == 0:
            return []
        news_list = []
        for _, row in df.head(limit).iterrows():
            content = str(row.get("新闻内容", ""))
            news_list.append({
                "title": str(row.get("新闻标题", "")),
                "time": str(row.get("发布时间", "")),
                "source": str(row.get("文章来源", "")),
                "summary": content[:100],
                "link": "",
            })
        return news_list
    except Exception as e:
        print(f"  获取{code}新闻失败: {e}")
        return []


def fetch_stock_announcements(code, days=3):
    """抓取个股近期公告（巨潮资讯全市场公告按代码过滤）
    
    Args:
        code: 股票代码（6位或带 sh/sz 前缀）
        days: 查询最近几天
    
    Returns:
        list: 公告列表，每条含 title/date/type
    """
    import akshare as ak
    from datetime import datetime, timedelta
    code = strip_prefix(code) or str(code or "").strip()
    
    announcements = []
    today = datetime.now()
    
    for i in range(days):
        check_date = today - timedelta(days=i)
        date_str = check_date.strftime("%Y%m%d")
        
        try:
            df = ak.stock_notice_report(symbol="全部", date=date_str)
            if df is None or len(df) == 0:
                continue
            
            # 按代码过滤
            matched = df[df["代码"] == code]
            if len(matched) == 0:
                continue
            
            for _, row in matched.head(3).iterrows():
                announcements.append({
                    "title": str(row.get("公告标题", "")),
                    "date": str(row.get("公告日期", "")),
                    "type": str(row.get("公告类型", "")),
                })
            
            if len(announcements) >= 3:
                break
        except Exception as e:
            print(f"  获取{code}公告失败({date_str}): {e}")
            continue
    
    return announcements[:3]


def fetch_position_restricted_release(days=30):
    """获取未来N天持仓股限售解禁明细（新浪按股查询优先，东财备用）

    方案1：逐持仓股调用新浪解禁队列（偶发解析失败自动重试）；
    方案2：一次调用东财全市场解禁数据再按持仓过滤。

    Args:
        days: 查询未来N天内的解禁

    Returns:
        dict: {code(规范代码): [{date, type, shares, actual_shares, market_value, ratio}, ...]}
    """
    from datetime import datetime, timedelta

    stocks = load_positions().get("stocks", [])
    # 现金/无效持仓直接过滤；解禁数据键用存储的规范代码，查询接口用裸6位
    canon_by_bare = {}
    for s in stocks:
        raw = str(s.get("code", "") or "")
        name = str(s.get("name", "") or "")
        if not raw or "现金" in name:
            continue
        c6 = strip_prefix(raw) or raw
        if not (c6.isdigit() and len(c6) == 6):
            continue
        canon_by_bare[c6] = normalize(raw, "stock") or raw
    if not canon_by_bare:
        return {}
    bare_codes = list(canon_by_bare)

    today = datetime.now()
    end = today + timedelta(days=days)

    def _in_range(date_str):
        try:
            d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
            return today.date() <= d.date() <= end.date()
        except (ValueError, TypeError):
            return False

    # 方案1：新浪解禁队列（按股查询；接口偶发解析失败，重试3次）
    restricted_map = {}
    try:
        import akshare as ak
        for c6 in bare_codes:
            df = None
            for attempt in range(3):
                try:
                    df = ak.stock_restricted_release_queue_sina(symbol=c6)
                    if df is not None and not df.empty:
                        break
                except Exception:
                    df = None
                    if attempt < 2:
                        time.sleep(1 + attempt)
            if df is None or df.empty:
                continue
            canon = canon_by_bare[c6]
            for _, row in df.iterrows():
                date_str = str(row.get("解禁日期", ""))
                if not _in_range(date_str):
                    continue
                # 新浪单位：解禁数量(万股)、市值(亿元)，统一转成 股/元 与报告一致
                restricted_map.setdefault(canon, []).append({
                    "date": date_str[:10],
                    "type": f"上市批次{row.get('上市批次', '')}",
                    "shares": (_safe_float(row.get("解禁数量")) or 0) * 1e4,
                    "actual_shares": None,
                    "market_value": (_safe_float(row.get("解禁股流通市值")) or 0) * 1e8,
                    "ratio": None,
                })
        if restricted_map:
            return restricted_map
    except Exception as e:
        print(f"新浪解禁数据获取失败: {e}")

    # 方案2：东财全市场解禁（备用）
    try:
        import akshare as ak
        start_date = today.strftime("%Y%m%d")
        end_date = end.strftime("%Y%m%d")
        df = ak.stock_restricted_release_detail_em(
            start_date=start_date, end_date=end_date
        )
        if df is None or df.empty:
            return {}

        # 按"股票代码"列分组，仅保留持仓股
        code_col = "股票代码" if "股票代码" in df.columns else df.columns[1]
        for _, row in df.iterrows():
            c6 = str(row.get(code_col, "")).strip()
            canon = canon_by_bare.get(c6)
            if not canon:
                continue
            restricted_map.setdefault(canon, []).append({
                "date": str(row.get("解禁时间", ""))[:10],
                "type": str(row.get("限售股类型", "")),
                "shares": _safe_float(row.get("解禁数量")),
                "actual_shares": _safe_float(row.get("实际解禁数量")),
                "market_value": _safe_float(row.get("实际解禁市值")),
                "ratio": _safe_float(row.get("占解禁前流通市值比例")),
            })
        return restricted_map
    except Exception as e:
        print(f"获取全市场限售解禁失败: {e}")
        return {}


def fetch_position_f10_and_news():
    """遍历所有持仓股，抓取F10基本面和新闻公告

    Returns:
        list: 每个元素为 {code, name, f10, news, announcements, restricted_release}
    """
    import time

    positions = load_positions()
    stocks = positions.get("stocks", [])

    if not stocks:
        print("暂无持仓，跳过F10抓取")
        return None

    print(f"\n开始抓取 {len(stocks)} 只持仓股的F10与新闻公告...")

    # 一次性获取全市场未来30天解禁，按持仓股过滤
    print("获取全市场限售解禁数据（一次性）...")
    with stage("持仓F10-限售解禁(一次性全市场)", group="持仓F10-数据抓取明细"):
        restricted_map = fetch_position_restricted_release(days=30)
    if restricted_map:
        print(f"  全市场解禁数据获取成功，共 {len(restricted_map)} 只股票有待解禁")

    results = []

    import re as _re
    for i, stock in enumerate(stocks):
        code = stock["code"]
        name = stock["name"]

        # 跳过无效代码（如现金持仓 000000、空代码），避免对无效标的反复抓取失败
        code6 = strip_prefix(code) or str(code)
        if not _re.fullmatch(r"\d{6}", code6) or code6 == "000000" or "现金" in str(name):
            print(f"[{i+1}/{len(stocks)}] 跳过无效代码 {name}({code})")
            continue

        entry = {
            "code": code,
            "name": name,
            "f10": None,
            "news": [],
            "announcements": [],
            "restricted_release": restricted_map.get(code, []),
        }

        try:
            with stage(f"持仓F10-{name}({code})", group="持仓F10-数据抓取明细"):
                entry["f10"] = fetch_stock_f10(code)
                entry["news"] = fetch_stock_news(code, limit=5)
                entry["announcements"] = fetch_stock_announcements(code, days=3)
        except Exception as e:
            print(f"  F10/新闻/公告抓取异常: {e}")

        results.append(entry)

        # 限流：非最后一只股票时等待
        if i < len(stocks) - 1:
            with stage(f"持仓F10-限流等待 {name}", group="持仓F10-限流等待"):
                time.sleep(1.5)

    print(f"F10与新闻公告抓取完成，共 {len(results)} 只")
    return results


def format_position_f10_report(f10_data):
    """格式化持仓F10+新闻公告报告
    
    Args:
        f10_data: fetch_position_f10_and_news() 返回的列表
    
    Returns:
        str: 格式化的报告文本
    """
    if not f10_data:
        return ""
    
    lines = []
    lines.append("=" * 60)
    lines.append("持仓股F10基本面与新闻公告报告")
    lines.append(f"分析日期: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append("=" * 60)
    
    for entry in f10_data:
        code = entry["code"]
        name = entry["name"]
        f10 = entry.get("f10")
        news = entry.get("news", [])
        anns = entry.get("announcements", [])
        restricted = entry.get("restricted_release", [])
        
        lines.append(f"\n{'─' * 40}")
        lines.append(f"  {name}({code})")
        lines.append(f"{'─' * 40}")
        
        # F10 基本面
        if f10:
            profile = f10.get("profile")
            if profile:
                lines.append(f"\n  【公司概况】")
                lines.append(f"    所属行业: {profile.get('industry', 'N/A')}")
                lines.append(f"    所属市场: {profile.get('market', 'N/A')}")
                lines.append(f"    上市日期: {profile.get('list_date', 'N/A')}")
                lines.append(f"    注册资金: {profile.get('registered_capital', 'N/A')}")
                biz = profile.get('main_business', '')
                if biz:
                    lines.append(f"    主营业务: {biz}")
            
            shareholders = f10.get("shareholders")
            if shareholders:
                lines.append(f"\n  【主要股东】截至 {shareholders.get('as_of_date', 'N/A')}")
                if shareholders.get('total_holders'):
                    th = shareholders['total_holders']
                    lines.append(f"    股东总数: {int(th):,}")
                for j, sh in enumerate(shareholders.get("top5", []), 1):
                    ratio = sh.get("ratio")
                    ratio_str = f"{ratio:.2f}%" if ratio is not None else "N/A"
                    lines.append(f"    {j}. {sh['name']} - {ratio_str} ({sh['type']})")
            
            financials = f10.get("financials")
            if financials and financials.get("metrics"):
                lines.append(f"\n  【财务摘要】")
                dates = financials.get("report_dates", [])
                # 表头
                header = "    指标"
                for d in dates:
                    header += f" | {d}"
                lines.append(header)
                lines.append("    " + "-" * (len(header) - 4))
                for m in financials["metrics"]:
                    row_str = f"    {m['metric']}"
                    for d in dates:
                        val = m["values"].get(d)
                        if val is not None:
                            if abs(val) >= 1e8:
                                row_str += f" | {val/1e8:.2f}亿"
                            elif abs(val) >= 1e4:
                                row_str += f" | {val/1e4:.2f}万"
                            else:
                                row_str += f" | {val:.2f}"
                        else:
                            row_str += " | N/A"
                    lines.append(row_str)
        else:
            lines.append(f"\n  【F10基本面】数据获取失败")
        
        # 近期新闻
        if news:
            lines.append(f"\n  【近期新闻】{len(news)}条")
            for n in news:
                lines.append(f"    • [{n['time']}] {n['title']} ({n['source']})")
        else:
            lines.append(f"\n  【近期新闻】无")
        
        # 近期公告
        if anns:
            lines.append(f"\n  【近期公告】{len(anns)}条")
            for a in anns:
                lines.append(f"    • [{a['date']}] {a['title']} [{a['type']}]")
        else:
            lines.append(f"\n  【近期公告】无")

        # 限售解禁（未来30天）
        if restricted:
            lines.append(f"\n  【限售解禁（未来30天）】{len(restricted)}笔")
            total_value = sum(r.get("market_value", 0) or 0 for r in restricted)
            for r in restricted:
                mv = r.get("market_value") or 0
                mv_yi = mv / 1e8 if mv else 0
                ratio = r.get("ratio") or 0
                shares = r.get("shares") or 0
                shares_wan = shares / 1e4 if shares else 0
                lines.append(
                    f"    • [{r.get('date', 'N/A')}] {r.get('type', '')} | "
                    f"解禁{shares_wan:.2f}万股 | 市值{mv_yi:.2f}亿 | "
                    f"占流通{ratio:.2f}%"
                )
            if total_value:
                lines.append(f"    合计解禁市值: {total_value/1e8:.2f}亿")
        else:
            lines.append(f"\n  【限售解禁】未来30天无解禁 ✓")

    lines.append("\n" + "=" * 60)
    return "\n".join(lines)


def run_position_analysis(bili_advice=None, wechat_advice=None, weibo_advice=None):
    """运行完整的持仓分析流程
    
    Args:
        bili_advice: B站投资建议
        wechat_advice: 微信投资建议
        weibo_advice: 微博投资建议
    
    Returns:
        tuple: (持仓动量结果, 匹配分析结果, 匹配报告)
    """
    from momentum_analyzer import extract_key_targets, merge_targets
    
    positions = load_positions()
    
    if not positions["stocks"] and not positions["indices"]:
        print("暂无持仓数据，请先添加持仓")
        print("使用 add_stock_position() 或 add_index_position() 添加持仓")
        return None, None, None
    
    position_momentum = analyze_position_momentum()
    
    all_targets = []
    if bili_advice:
        targets = extract_key_targets(bili_advice, "B站")
        all_targets.append(targets)
    if wechat_advice:
        targets = extract_key_targets(wechat_advice, "微信")
        all_targets.append(targets)
    if weibo_advice:
        targets = extract_key_targets(weibo_advice, "微博")
        all_targets.append(targets)
    
    if all_targets:
        kol_targets = merge_targets(all_targets)
        match_results = check_position_match_kol(positions, kol_targets)
        match_report = format_match_report(match_results)
        print(match_report)
    else:
        match_results = None
        match_report = None
    
    return position_momentum, match_results, match_report

def interactive_add_position():
    """交互式添加持仓"""
    print("\n" + "=" * 50)
    print("添加持仓")
    print("=" * 50)
    
    pos_type = input("类型 (1=股票, 2=指数/ETF): ").strip()
    is_index = pos_type == "2"
    
    code = input("代码 (如 600519): ").strip()
    name = input("名称 (如 贵州茅台): ").strip()
    shares = float(input("数量: ").strip())
    cost_price = float(input("成本价: ").strip())
    account = input("账户 (默认: 海通证券): ").strip() or "海通证券"
    
    if is_index:
        add_index_position(code, name, shares, cost_price, account)
    else:
        add_stock_position(code, name, shares, cost_price, account)

if __name__ == "__main__":
    import sys
    
    if len(sys.argv) > 1:
        cmd = sys.argv[1]
        
        if cmd == "list":
            list_positions()
        elif cmd == "add":
            interactive_add_position()
        elif cmd == "analyze":
            analyze_position_momentum()
        elif cmd == "sell":
            import argparse
            parser = argparse.ArgumentParser(
                prog="position_manager.py sell",
                description="登记已确认的卖出成交（不是自动下单），并更新剩余持仓和现金",
            )
            parser.add_argument("code")
            parser.add_argument("--shares", type=int, required=True, help="实际成交股数")
            parser.add_argument("--price", type=float, required=True, help="实际成交均价")
            parser.add_argument("--fee", type=float, default=0.0, help="费用合计，默认0")
            parser.add_argument("--account", default=None)
            parser.add_argument("--alert-id", default=None)
            parser.add_argument("--note", default="")
            args = parser.parse_args(sys.argv[2:])
            execution = record_sale_execution(
                args.code, args.shares, args.price, fee=args.fee,
                account=args.account, alert_id=args.alert_id, note=args.note,
            )
            print(f"已登记卖出：{execution['name']} {execution['shares']}股 @ {execution['price']}，"
                  f"剩余{execution['remaining_shares']}股，净回款¥{execution['net_proceeds']:,.2f}")
            if not execution["cash_updated"]:
                print("提示：未找到现金持仓条目，本次只更新证券数量；账户总资产/现金比例仍不完整。")
        elif cmd == "remove":
            if len(sys.argv) >= 3:
                code = sys.argv[2]
                account = sys.argv[3] if len(sys.argv) > 3 else "海通证券"
                remove_position(code, account)
            else:
                print("用法: python position_manager.py remove <代码> [账户]")
        else:
            print("用法: python position_manager.py [list|add|analyze|sell|remove]")
    else:
        list_positions()
        print("\n命令: list|add|analyze|sell|remove")
        print("卖出成交登记: python position_manager.py sell <代码> --shares <实际股数> --price <实际均价> [--fee 费用]")
