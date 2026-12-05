"""
市场宽度分析模块

提供大盘环境判断所需的市场宽度数据：
1. 涨跌停家数与封板率
2. 北向资金净流入
3. 主要指数均线偏离度（超买超卖）
4. 市场情绪温度计

数据源：akshare（优先）+ yfinance（兜底）
"""

import json
import math
import os
import time
import numpy as np
import pandas as pd
from datetime import datetime, timedelta

from stage_timer import stage
from market_symbols import sina_symbol, yf_symbol

try:
    import akshare as ak
    AKSHARE_AVAILABLE = True
except ImportError:
    AKSHARE_AVAILABLE = False

try:
    import yfinance as yf
    YFINANCE_AVAILABLE = True
except ImportError:
    YFINANCE_AVAILABLE = False


_SPOT_STATS_CACHE = {}  # date -> dict，进程内缓存


def _spot_stats_cache_path(date_str):
    """当日涨跌停统计的文件缓存（放系统临时目录，避免污染仓库）"""
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"kol_spot_stats_{date_str}.json")


def get_limit_up_down_stats():
    """获取涨跌停家数统计
    
    优先使用新浪实时行情统计涨跌停，东财接口作为备用。
    stock_zh_a_spot() 需分页抓全市场 70+ 页，非常慢（1分半+），
    因此结果按交易日缓存（进程内 + 临时文件），当日多次调用直接秒回。
    
    Returns:
        dict: 涨停/跌停家数、封板率等
    """
    if not AKSHARE_AVAILABLE:
        return None

    today = datetime.now().strftime("%Y-%m-%d")
    if today in _SPOT_STATS_CACHE:
        return _SPOT_STATS_CACHE[today]

    cache_path = _spot_stats_cache_path(today)
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            _SPOT_STATS_CACHE[today] = cached
            print(f"涨跌停统计使用当日缓存（避免重复抓取70页行情）")
            return cached
        except Exception:
            pass

    # 方案1：用新浪实时行情统计涨跌停（带重试，应对偶发 Connection aborted）
    df = None
    for attempt in range(2):
        try:
            df = ak.stock_zh_a_spot()
            if df is not None and not df.empty:
                break
        except Exception as e:
            if attempt < 1:
                wait = attempt + 1
                print(f"新浪实时行情获取失败（第{attempt + 1}次），{wait}秒后重试: {e}")
                time.sleep(wait)
            else:
                print(f"新浪实时行情统计涨跌停失败: {e}")

    try:
        if df is not None and not df.empty:
            # 新浪返回列名可能含"涨跌幅"
            change_col = None
            for col in df.columns:
                if "涨跌幅" in str(col) or "change_pct" in str(col).lower():
                    change_col = col
                    break

            if change_col is not None:
                changes = pd.to_numeric(df[change_col], errors='coerce')
                # 涨停：涨幅>=9.8%（考虑科创板20%）
                limit_up_count = int((changes >= 9.8).sum())
                limit_down_count = int((changes <= -9.8).sum())

                # 科创板/创业板20%涨跌停
                if "代码" in df.columns:
                    kcb = df[df["代码"].astype(str).str.startswith("688")]
                    cyb = df[df["代码"].astype(str).str.startswith("30")]
                    if not kcb.empty:
                        kcb_changes = pd.to_numeric(kcb[change_col], errors='coerce')
                        limit_up_count += int((kcb_changes >= 19.8).sum()) - int((kcb_changes >= 9.8).sum())
                        limit_down_count += int((kcb_changes <= -19.8).sum()) - int((kcb_changes <= -9.8).sum())
                    if not cyb.empty:
                        cyb_changes = pd.to_numeric(cyb[change_col], errors='coerce')
                        limit_up_count += int((cyb_changes >= 19.8).sum()) - int((cyb_changes >= 9.8).sum())
                        limit_down_count += int((cyb_changes <= -19.8).sum()) - int((cyb_changes <= -9.8).sum())

                total = limit_up_count + limit_down_count
                limit_up_ratio = limit_up_count / total * 100 if total > 0 else 0

                result = {
                    "limit_up_count": limit_up_count,
                    "limit_down_count": limit_down_count,
                    "limit_up_ratio": round(limit_up_ratio, 1),
                    "consecutive_board_count": 0,  # 新浪无法获取连板数据
                    "max_consecutive_height": 0,
                }
                _SPOT_STATS_CACHE[today] = result
                try:
                    with open(cache_path, "w", encoding="utf-8") as f:
                        json.dump(result, f, ensure_ascii=False)
                except Exception:
                    pass
                return result
    except Exception as e:
        print(f"新浪实时行情统计涨跌停失败: {e}")
    
    # 方案2：尝试东财涨停池接口（可能被封）
    try:
        limit_up_df = ak.stock_zt_pool_em(date=datetime.now().strftime("%Y%m%d"))
        limit_up_count = len(limit_up_df) if limit_up_df is not None else 0
        
        limit_down_df = ak.stock_zt_pool_dtgc_em(date=datetime.now().strftime("%Y%m%d"))
        limit_down_count = len(limit_down_df) if limit_down_df is not None else 0
        
        consecutive_board_df = ak.stock_zt_pool_strong_em(date=datetime.now().strftime("%Y%m%d"))
        consecutive_count = len(consecutive_board_df) if consecutive_board_df is not None else 0
        
        total = limit_up_count + limit_down_count
        limit_up_ratio = limit_up_count / total * 100 if total > 0 else 0
        
        max_consecutive = 0
        if consecutive_board_df is not None and not consecutive_board_df.empty:
            if "连板数" in consecutive_board_df.columns:
                max_consecutive = int(consecutive_board_df["连板数"].max())
        
        return {
            "limit_up_count": limit_up_count,
            "limit_down_count": limit_down_count,
            "limit_up_ratio": round(limit_up_ratio, 1),
            "consecutive_board_count": consecutive_count,
            "max_consecutive_height": max_consecutive,
        }
    except Exception as e:
        print(f"东财涨跌停接口失败: {e}")
        return None


def get_north_flow():
    """获取北向资金净流入

    数据源：东财沪深港通历史数据（ak.stock_hsgt_hist_em）。
    注意：北向资金实时数据自 2024-08-16 起停止公布（交易所规则变更），
    此处取最后一条有效历史数据，并标记 is_stale=True 以便报告提示。

    Returns:
        dict: 净流入金额（亿元）、日期、是否过期
    """
    if not AKSHARE_AVAILABLE:
        return None

    try:
        # 北向资金历史数据（东财接口）
        df = ak.stock_hsgt_hist_em(symbol="北向资金")
        if df is None or df.empty:
            return None

        # 2024-08-16 后 '当日成交净买额' 全为 NaN，过滤掉
        if "当日成交净买额" in df.columns:
            df = df.dropna(subset=["当日成交净买额"])
        if df is None or df.empty:
            return None

        latest = df.iloc[-1]
        date_str = str(latest.get("日期", ""))[:10]
        net_flow = latest.get("当日成交净买额", 0)

        # stock_hsgt_hist_em 返回的净买额单位已是亿元，无需再除 1e8
        try:
            net_flow_yi = float(net_flow) if net_flow is not None else 0
        except (TypeError, ValueError):
            net_flow_yi = 0

        return {
            "date": date_str,
            "net_flow_yi": round(net_flow_yi, 2),
            "direction": "净流入" if net_flow_yi > 0 else "净流出",
            "is_stale": date_str < "2024-08-17",  # 实时数据停止公布日
        }
    except Exception as e:
        print(f"获取北向资金数据失败: {e}")
        return None


def get_index_ma_deviation():
    """获取主要指数均线偏离度
    
    计算上证指数、深证成指、创业板指相对20/60日均线的偏离度，
    用于判断大盘超买超卖状态。
    
    Returns:
        list: 各指数偏离度数据
    """
    indices = [
        ("000001", "上证指数"),
        ("399001", "深证成指"),
        ("399006", "创业板指"),
    ]
    
    results = []
    
    for code, name in indices:
        try:
            if AKSHARE_AVAILABLE:
                df = ak.stock_zh_index_daily(symbol=sina_symbol(code, "index"))
                # 新浪返回英文列名，统一映射为中文
                _col_map = {'date': '日期', 'open': '开盘', 'high': '最高',
                            'low': '最低', 'close': '收盘', 'volume': '成交量'}
                df = df.rename(columns={k: v for k, v in _col_map.items() if k in df.columns})
            elif YFINANCE_AVAILABLE:
                df = yf.download(yf_symbol(code, "index"), period="6mo", progress=False)
                df = df.rename(columns={"Close": "收盘", "Date": "日期"})
            else:
                continue

            if df is None or len(df) < 60 or "收盘" not in df.columns:
                continue

            close = df["收盘"].values.astype(float)
            current = close[-1]
            
            ma20 = np.mean(close[-20:])
            ma60 = np.mean(close[-60:])
            
            dev_ma20 = (current / ma20 - 1) * 100
            dev_ma60 = (current / ma60 - 1) * 100
            
            # 超买超卖判断
            if dev_ma20 > 5:
                status = "超买"
            elif dev_ma20 < -5:
                status = "超卖"
            elif dev_ma20 > 0:
                status = "偏强"
            else:
                status = "偏弱"
            
            results.append({
                "name": name,
                "code": code,
                "current_price": round(current, 2),
                "ma20": round(ma20, 2),
                "ma60": round(ma60, 2),
                "dev_ma20": round(dev_ma20, 2),
                "dev_ma60": round(dev_ma60, 2),
                "status": status,
            })
        except Exception as e:
            print(f"获取{name}均线偏离度失败: {e}")
            continue
    
    return results


def get_dragon_tiger_list():
    """获取龙虎榜数据

    数据源：优先新浪（偶发解析失败，自动重试），东财备用。
    东财不可用时新浪兜底，新浪无数据时返回None，不影响整体分析。

    Returns:
        dict: 龙虎榜个股及买卖席位
    """
    if not AKSHARE_AVAILABLE:
        return None

    today = datetime.now().strftime("%Y%m%d")
    candidates = (today,
                  (datetime.now() - timedelta(days=1)).strftime("%Y%m%d"),
                  (datetime.now() - timedelta(days=2)).strftime("%Y%m%d"))

    # 方案1：新浪龙虎榜（偶发解析失败，重试3次）
    for attempt in range(3):
        try:
            df = None
            for try_date in candidates:
                try:
                    df = ak.stock_lhb_detail_daily_sina(date=try_date)
                    if df is not None and not df.empty:
                        break
                except Exception:
                    continue
            if df is None or df.empty:
                print("龙虎榜数据暂无（当日及最近两日无数据）")
                return None
            top_items = []
            for _, row in df.head(10).iterrows():
                top_items.append({
                    "code": str(row.get("股票代码", "")),
                    "name": str(row.get("股票名称", "")),
                    "reason": str(row.get("指标", "")),
                    "net_buy": None,  # 新浪无净买额字段
                })
            return {
                "date": today,
                "count": len(df),
                "top_items": top_items,
            }
        except Exception as e:
            if attempt < 2:
                wait = (attempt + 1) * 2
                print(f"新浪龙虎榜获取失败（第{attempt+1}次），{wait}秒后重试: {e}")
                time.sleep(wait)
            else:
                print(f"新浪龙虎榜获取失败: {e}")

    # 方案2：东财龙虎榜（备用，可提供净买额）
    try:
        # 龙虎榜个股明细（东财无数据时可能抛 TypeError，需逐日回退）
        df = None
        for try_date in candidates:
            try:
                df = ak.stock_lhb_detail_em(start_date=try_date, end_date=try_date)
                if df is not None and not df.empty:
                    break
            except TypeError:
                # 东财返回 result=None 时 akshare 内部抛 'NoneType' not subscriptable，视为无数据
                continue

        if df is None or df.empty:
            print("龙虎榜数据暂无（当日及最近两日无数据）")
            return None

        # 取前10只
        top_items = []
        for _, row in df.head(10).iterrows():
            item = {
                "code": str(row.get("代码", "")),
                "name": str(row.get("名称", "")),
                "reason": str(row.get("上榜原因", "")),
                "net_buy": row.get("龙虎榜净买额", row.get("净买额", 0)),
            }
            if isinstance(item["net_buy"], (int, float)):
                item["net_buy"] = round(float(item["net_buy"]) / 1e8, 2)  # 转为亿元
            top_items.append(item)

        return {
            "date": today,
            "count": len(df),
            "top_items": top_items,
        }
    except Exception as e:
        print(f"获取龙虎榜数据失败: {e}")
        return None


def get_limit_up_pool_detail():
    """获取涨停板池详情（含连板信息）
    
    注意：涨停池详情仅东财提供，无新浪替代。
    东财不可用时返回None，不影响整体分析。
    
    Returns:
        dict: 涨停股详情
    """
    if not AKSHARE_AVAILABLE:
        return None
    
    try:
        today = datetime.now().strftime("%Y%m%d")
        df = ak.stock_zt_pool_em(date=today)
        if df is None or df.empty:
            return None
        
        # 按连板数排序
        if "连板数" in df.columns:
            df = df.sort_values("连板数", ascending=False)
        
        top_items = []
        for _, row in df.head(15).iterrows():
            item = {
                "code": str(row.get("代码", "")),
                "name": str(row.get("名称", "")),
                "price": row.get("最新价", 0),
                "change_pct": row.get("涨跌幅", 0),
                "consecutive_boards": int(row.get("连板数", 1)),
                "turnover": row.get("成交额", 0),
                "first_limit_time": str(row.get("首次封板时间", "")),
                "final_limit_time": str(row.get("最后封板时间", "")),
                "open_times": row.get("炸板次数", 0),
            }
            top_items.append(item)
        
        return {
            "date": today,
            "total_count": len(df),
            "top_items": top_items,
        }
    except Exception as e:
        print(f"获取涨停板池详情失败: {e}")
        return None


def _north_flow_usable(north_flow, analysis_date=None):
    """北向实时净买额已停更；无当日可信时间戳的数据一律不参与评分。"""
    if not isinstance(north_flow, dict):
        return False, "missing"
    if north_flow.get("is_stale") is not False:
        return False, "stale_or_missing_freshness_flag"
    date_text = str(north_flow.get("date") or "")[:10]
    try:
        flow_date = datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError:
        return False, "missing_or_invalid_date"
    if flow_date <= datetime.strptime("2024-08-16", "%Y-%m-%d").date():
        return False, "publication_discontinued"
    if analysis_date:
        try:
            expected = datetime.strptime(str(analysis_date)[:10], "%Y-%m-%d").date()
        except ValueError:
            expected = datetime.now().date()
    else:
        expected = datetime.now().date()
    if flow_date != expected:
        return False, "not_current_analysis_date"
    try:
        flow_value = float(north_flow.get("net_flow_yi"))
    except (TypeError, ValueError):
        return False, "invalid_flow_value"
    if not math.isfinite(flow_value):
        return False, "non_finite_flow_value"
    return True, "available"


def calculate_market_temperature(limit_stats, north_flow, index_deviations,
                                analysis_date=None):
    """规则温度（0-100），按可用成分的原始最大正/负分值归一化。

    50 为中性；净正贡献除以可用正向满分（limit 30、north/index 各15），
    净负贡献除以可用负向满分（limit 25、north/index 各15）。
    这只是数据完整度归一，不代表阈值经过历史收益校准。
    """
    components = {}
    excluded = []

    if isinstance(limit_stats, dict) and limit_stats:
        positive = negative = 0.0
        ratio = limit_stats.get("limit_up_ratio")
        max_positive = max_negative = 0.0
        try:
            ratio = float(ratio)
            if not math.isfinite(ratio) or not 0 <= ratio <= 100:
                ratio = None
        except (TypeError, ValueError):
            ratio = None
        try:
            raw_height = limit_stats.get("max_consecutive_height")
            raw_up_count = limit_stats.get("limit_up_count")
            height = int(raw_height) if raw_height is not None else None
            up_count = int(raw_up_count) if raw_up_count is not None else None
            if height is not None and height < 0:
                height = None
            if up_count is not None and up_count < 0:
                up_count = None
        except (TypeError, ValueError, OverflowError):
            height, up_count = None, None
        if ratio is not None:
            max_positive += 20
            max_negative += 20
            if ratio > 70:
                positive += 20
            elif ratio > 50:
                positive += 10
            elif ratio < 30:
                negative -= 20
            elif ratio < 50:
                negative -= 10
        if height is not None:
            max_positive += 10
            max_negative += 5
            if height >= 5:
                positive += 10
            elif height >= 3:
                positive += 5
            elif height == 0 and (up_count is None or up_count < 10):
                negative -= 5
        if ratio is not None or height is not None:
            components["limit"] = {
                "positive": positive, "negative": negative,
                "max_positive": max_positive, "max_negative": max_negative,
                "weight": 30,
            }
        else:
            excluded.append({"component": "limit", "reason": "invalid_values"})
    else:
        excluded.append({"component": "limit", "reason": "missing"})

    usable, reason = _north_flow_usable(north_flow, analysis_date)
    if usable:
        flow = float(north_flow["net_flow_yi"])
        positive = 15 if flow > 50 else 8 if flow > 20 else 0
        negative = -15 if flow < -50 else -8 if flow < -20 else 0
        components["north_flow"] = {
            "positive": positive, "negative": negative,
            "max_positive": 15, "max_negative": 15, "weight": 15,
        }
    else:
        excluded.append({"component": "north_flow", "reason": reason})

    if isinstance(index_deviations, list) and index_deviations:
        values = []
        for d in index_deviations:
            if not isinstance(d, dict) or d.get("dev_ma20") is None:
                continue
            try:
                value = float(d["dev_ma20"])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                values.append(value)
        if values:
            avg_dev = float(np.mean(values))
            positive = 15 if avg_dev > 3 else 5 if avg_dev > 0 else 0
            negative = -15 if avg_dev < -3 else -5 if avg_dev < 0 else 0
            components["index_deviation"] = {
                "positive": positive, "negative": negative,
                "max_positive": 15, "max_negative": 15, "weight": 15,
            }
        else:
            excluded.append({"component": "index_deviation", "reason": "invalid_values"})
    else:
        excluded.append({"component": "index_deviation", "reason": "missing"})

    total_weight = sum(c["weight"] for c in components.values())
    total_possible_weight = 60
    coverage = round(total_weight / total_possible_weight, 2)
    base = {
        "available_components": sorted(components),
        "excluded_components": excluded,
        "available_weight": total_weight,
        "total_weight": total_possible_weight,
        "coverage": coverage,
        "is_calibrated": False,
        "calibration_note": "规则阈值未经历史收益校准；温度不构成仓位或买卖依据。",
    }
    if not components:
        return {
            **base,
            "temperature": None,
            "description": "数据不足，不生成温度结论",
            "insufficient_reason": "no_available_components",
        }

    positive = sum(c["positive"] for c in components.values())
    negative = sum(c["negative"] for c in components.values())
    positive_scale = sum(c["max_positive"] for c in components.values())
    negative_scale = sum(c["max_negative"] for c in components.values())
    positive_ratio = positive / positive_scale if positive_scale else 0
    negative_ratio = negative / negative_scale if negative_scale else 0
    score = 50 + 50 * (positive_ratio + negative_ratio)
    score = max(0, min(100, score))

    if score >= 70:
        desc = "高温区间（不代表必然回调）"
    elif score >= 50:
        desc = "偏热区间"
    elif score >= 30:
        desc = "偏冷区间"
    else:
        desc = "低温区间（不代表必然反弹）"
    if coverage < 0.5:
        desc += "；低覆盖，仅作数据参考"

    return {
        **base,
        "temperature": round(score, 1),
        "description": desc,
        "insufficient_reason": None,
    }


def run_market_breadth_analysis(return_snapshot=False):
    """运行市场宽度分析。

    return_snapshot=True 时返回 (report, snapshot)，供信号库保存；
    默认仍只返回报告文本，兼容既有调用。
    """
    print("开始市场宽度分析...")
    
    # 各数据块独立 try：单个接口失败不中断整个分析（否则缓存不设，会被重复调用）
    def _safe(fn, name):
        try:
            return fn()
        except Exception as e:
            print(f"市场宽度-{name} 获取失败（跳过该块）: {e}")
            return None

    with stage("市场宽度-涨跌停统计"):
        limit_stats = _safe(get_limit_up_down_stats, "涨跌停统计")
    with stage("市场宽度-北向资金"):
        north_flow = _safe(get_north_flow, "北向资金")
    with stage("市场宽度-指数均线偏离"):
        index_deviations = _safe(get_index_ma_deviation, "指数均线偏离")
    analysis_date = datetime.now().strftime("%Y-%m-%d")
    temperature = calculate_market_temperature(
        limit_stats, north_flow, index_deviations, analysis_date=analysis_date
    )
    snapshot = {
        **temperature,
        "date": analysis_date,
        "limit_up_count": (limit_stats or {}).get("limit_up_count"),
        "limit_down_count": (limit_stats or {}).get("limit_down_count"),
        "max_consecutive_height": (limit_stats or {}).get("max_consecutive_height"),
        "north_flow_yi": (north_flow or {}).get("net_flow_yi"),
        "north_flow_is_stale": (north_flow or {}).get("is_stale"),
        "index_deviations": index_deviations or [],
    }

    # 龙虎榜和涨停板池详情
    with stage("市场宽度-龙虎榜"):
        dragon_tiger = _safe(get_dragon_tiger_list, "龙虎榜")
    with stage("市场宽度-涨停板池"):
        limit_up_detail = _safe(get_limit_up_pool_detail, "涨停板池")
    
    lines = []
    lines.append("=" * 60)
    lines.append("市场宽度分析报告")
    lines.append(f"分析日期: {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("=" * 60)
    
    # 市场温度
    lines.append(f"\n【市场规则温度（未校准）】")
    if temperature.get("temperature") is None:
        lines.append(f"  温度: 数据不足 - {temperature['description']}")
    else:
        lines.append(f"  温度: {temperature['temperature']}° - {temperature['description']}")
    lines.append(
        f"  成分覆盖: {len(temperature.get('available_components') or [])}/3 "
        f"（权重{temperature.get('available_weight', 0)}/{temperature.get('total_weight', 60)}）；"
        "阈值为人工规则，尚未做历史收益校准，不构成买卖或仓位依据。"
    )
    
    def show(value, suffix=""):
        return "暂无" if value is None or value == "" else f"{value}{suffix}"

    def signed(value):
        try:
            number = float(value)
            if math.isfinite(number):
                return f"{number:+.2f}%"
        except (TypeError, ValueError):
            pass
        return "暂无"

    # 涨跌停
    if limit_stats:
        lines.append(f"\n【涨跌停统计】")
        lines.append(
            f"  涨停: {show(limit_stats.get('limit_up_count'), '家')} | "
            f"跌停: {show(limit_stats.get('limit_down_count'), '家')}"
        )
        lines.append(f"  涨停占比: {show(limit_stats.get('limit_up_ratio'), '%')}")
        lines.append(
            f"  连板股: {show(limit_stats.get('consecutive_board_count'), '家')} | "
            f"最高连板: {show(limit_stats.get('max_consecutive_height'), '板')}"
        )
    else:
        lines.append(f"\n【涨跌停统计】数据获取失败")

    # 涨停板池详情
    if limit_up_detail and limit_up_detail.get("top_items"):
        lines.append(f"\n【涨停板池详情（按连板数排序，前15）】")
        for item in limit_up_detail["top_items"]:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"  {show(item.get('name'))}({show(item.get('code'))}) | "
                f"{show(item.get('consecutive_boards'), '连板')} | "
                f"涨幅{show(item.get('change_pct'), '%')} | "
                f"炸板{show(item.get('open_times'), '次')} | "
                f"首封{show(item.get('first_limit_time'))}"
            )

    # 北向资金
    if north_flow:
        lines.append(f"\n【北向资金】")
        flow_value = north_flow.get("net_flow_yi")
        try:
            flow_abs = abs(float(flow_value))
            flow_text = f"{flow_abs:.2f}亿元" if math.isfinite(flow_abs) else "暂无"
        except (TypeError, ValueError):
            flow_text = "暂无"
        lines.append(
            f"  {show(north_flow.get('date'))} {show(north_flow.get('direction'))} {flow_text}"
        )
        if north_flow.get("is_stale") is not False:
            lines.append("  ⚠ 历史北向数据不参与实时温度评分；实时净买额口径已停止公布，仅作背景参考")
    else:
        lines.append(f"\n【北向资金】数据获取失败")

    # 指数偏离度
    if index_deviations:
        lines.append(f"\n【指数均线偏离度】")
        for idx in index_deviations:
            if not isinstance(idx, dict):
                continue
            lines.append(
                f"  {show(idx.get('name'))}: {show(idx.get('current_price'))} | "
                f"MA20={show(idx.get('ma20'))}({signed(idx.get('dev_ma20'))}) | "
                f"MA60={show(idx.get('ma60'))}({signed(idx.get('dev_ma60'))}) | "
                f"{show(idx.get('status'))}"
            )
    else:
        lines.append(f"\n【指数均线偏离度】数据获取失败")
    
    # 龙虎榜
    if dragon_tiger and dragon_tiger.get("top_items"):
        lines.append(f"\n【龙虎榜（前10）】")
        for item in dragon_tiger["top_items"]:
            if not isinstance(item, dict):
                continue
            net_buy = item.get("net_buy")
            net_buy_str = f"净买{net_buy}亿" if isinstance(net_buy, (int, float)) and math.isfinite(float(net_buy)) else ""
            lines.append(
                f"  {show(item.get('name'))}({show(item.get('code'))}) | "
                f"{show(item.get('reason'))} | {net_buy_str}"
            )
    else:
        lines.append(f"\n【龙虎榜】数据获取失败或无数据")
    
    lines.append("\n" + "=" * 60)
    
    report = "\n".join(lines)
    snapshot["report"] = report
    print("市场宽度分析完成")
    return (report, snapshot) if return_snapshot else report


if __name__ == "__main__":
    report = run_market_breadth_analysis()
    print(report)
