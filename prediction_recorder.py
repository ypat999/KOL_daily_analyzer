import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from deepseek_summary import deepseek_summary, FLASH_MODEL
from market_symbols import normalize


PREDICTION_FILENAME = "predictions_{channel}_{date}.json"
VALID_INTENTS = {"recommend", "warn", "watch", "recap", "mention", "other"}
VALID_HORIZONS = {"intraday", "short", "swing", "medium", "long", "unknown"}
VALID_DIRECTIONS = {"bullish", "bearish", "neutral"}


def normalize_intent(value):
    value = str(value or "other").strip().lower()
    return value if value in VALID_INTENTS else "other"


def normalize_horizon(value):
    value = str(value or "unknown").strip().lower()
    return value if value in VALID_HORIZONS else "unknown"


def normalize_direction(value):
    # 缺失/非法方向是 unknown，不能伪造成 neutral 参与正确率统计。
    value = str(value or "").strip().lower()
    return value if value in VALID_DIRECTIONS else "unknown"


def normalized_target(pred):
    """生成跨归档匹配用的标的键；不改变原始 target 展示文本。"""
    target_type = pred.get("target_type")
    raw_code = pred.get("code")
    code = normalize(raw_code, target_type if target_type in ("index", "stock") else None) if raw_code else None
    return {
        "code": code or (str(raw_code).strip() if raw_code else ""),
        "target": re.sub(r"\s+", "", str(pred.get("target") or "")),
        "target_type": target_type or "other",
    }


def prediction_identity(pred):
    """同一日期/来源/标的/方向/语义/理由的稳定身份，忽略 record_time。"""
    target = normalized_target(pred)
    reason = re.sub(r"\s+", "", str(pred.get("reason") or pred.get("evidence") or ""))
    parts = [
        str(pred.get("date") or ""),
        str(pred.get("channel") or ""),
        str(pred.get("blogger") or ""),
        target["target_type"], target["code"], target["target"],
        normalize_direction(pred.get("direction")),
        normalize_intent(pred.get("intent")),
        normalize_horizon(pred.get("horizon")),
        reason,
    ]
    raw = "|".join(parts)
    return "pred_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def normalize_prediction(pred):
    """返回带兼容默认值的副本；旧文件本身不在这里改写。"""
    if not isinstance(pred, dict):
        return {}
    item = dict(pred)
    item["direction"] = normalize_direction(item.get("direction"))
    item["intent"] = normalize_intent(item.get("intent"))
    item["horizon"] = normalize_horizon(item.get("horizon"))
    item.setdefault("evidence", "")
    item.setdefault("source_time", "")
    return item


def _atomic_write_json(filepath, data):
    """同目录临时文件 + replace，避免写入中断破坏正式 JSON。"""
    directory = os.path.dirname(os.path.abspath(filepath)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".predictions_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise

CHANNEL_LABELS = {
    "bili": "B站UP主",
    "weibo": "微博大V",
    "wechat": "微信公众号",
    "merged": "综合分析",
}


def find_previous_archive_folder(current_date_str, base_dir="."):
    """查找上一个有预测记录的归档目录
    
    Args:
        current_date_str: 当前分析日期 'YYYY-MM-DD'
        base_dir: 基础目录
    
    Returns:
        tuple: (archive_folder, date_str) 或 None
    """
    try:
        current_date = datetime.strptime(current_date_str, "%Y-%m-%d")
    except ValueError:
        return None
    
    # 向前查找最多14天
    for i in range(1, 15):
        check_date = current_date - timedelta(days=i)
        date_str = check_date.strftime("%Y-%m-%d")
        folder = os.path.join(base_dir, "archive", date_str)
        if os.path.isdir(folder):
            # 检查是否有预测文件
            has_preds = any(f.startswith("predictions_") and f.endswith(".json") 
                          for f in os.listdir(folder))
            if has_preds:
                return folder, date_str
    
    return None


def generate_yesterday_review(current_date_str, base_dir="."):
    """生成昨日预测复盘报告
    
    加载上一个交易日的预测记录，获取实际行情数据，对照复盘。
    
    Args:
        current_date_str: 当前分析日期 'YYYY-MM-DD'
        base_dir: 基础目录
    
    Returns:
        str: 复盘报告文本，无数据时返回空字符串
    """
    prev = find_previous_archive_folder(current_date_str, base_dir)
    if not prev:
        print("未找到上一个有预测记录的归档目录，跳过昨日复盘")
        return ""
    
    prev_folder, prev_date = prev
    print(f"加载昨日预测记录: {prev_date}")
    
    preds = load_predictions(prev_folder)
    if not preds:
        print("昨日无预测记录，跳过复盘")
        return ""
    
    # 延迟导入避免循环依赖
    from backtest_analyzer import get_actual_performance, score_prediction

    # 先并行批量抓取行情（去重 + 多线程），避免逐条串行导致复盘长达几十分钟。
    # get_actual_performance 内部有当日缓存，这里传入 bypass_rate_limit 跳过全局
    # 1s 限速锁，让并发真正生效。
    from concurrent.futures import ThreadPoolExecutor

    unique_preds = [
        p for p in preds
        if p.get("target") and p.get("target_type") in ("index", "stock")
        and p.get("channel") != "merged"
        and p.get("direction") in ("bullish", "bearish", "neutral")
        and p.get("intent") not in ("recap", "mention")
    ]
    seen = set()
    tasks = []
    for p in unique_preds:
        key = (p.get("target_type"), p.get("target"))
        if key in seen:
            continue
        seen.add(key)
        tasks.append(p)

    perf_map = {}
    if tasks:
        print(f"  并行抓取 {len(tasks)} 个唯一标的的实际行情（去重后）...")
        def _fetch(p):
            t = p.get("target")
            tt = p.get("target_type")
            return (tt, t), get_actual_performance(t, tt, prev_date, horizon=1,
                                                   bypass_rate_limit=True,
                                                   code=p.get("code"))
        with ThreadPoolExecutor(max_workers=6) as ex:
            futures = {ex.submit(_fetch, t): t for t in tasks}
            done = 0
            from concurrent.futures import as_completed
            for fut in as_completed(futures):
                done += 1
                task = futures[fut]
                key = (task.get("target_type"), task.get("target"))
                try:
                    key, val = fut.result()
                except Exception as e:
                    print(f"  行情抓取异常，按无数据处理: {task.get('target')}: {e}")
                    # 记录已尝试，串行循环不再对同一标的重复发起请求。
                    perf_map[key] = None
                    continue
                perf_map[key] = val
                _, t_ = key
                ret_ = val["return_pct"] if val else None
                print(f"  [行情 {done}/{len(tasks)}] {t_} → "
                      f"{f'{ret_:+.2f}%' if ret_ is not None else '无数据'}")

    channel_label = {"bili": "B站", "weibo": "微博", "wechat": "微信", "merged": "综合"}
    
    review_lines = []
    review_lines.append("=" * 60)
    review_lines.append(f"昨日预测复盘（{prev_date}）")
    review_lines.append("=" * 60)
    
    correct_count = 0
    wrong_count = 0
    no_data_count = 0
    reviewed = 0
    
    for pred in preds:
        target = pred.get("target", "")
        target_type = pred.get("target_type", "")
        direction = pred.get("direction", "")
        channel = pred.get("channel", "")
        blogger = pred.get("blogger", "")
        reason = pred.get("reason", "")
        
        if not target or target_type not in ("index", "stock"):
            continue
        if channel == "merged" or direction not in ("bullish", "bearish", "neutral"):
            continue
        if pred.get("intent") in ("recap", "mention"):
            continue

        # 计算实际表现；已抓取（包括失败/无数据）的不重复请求。
        perf_key = (target_type, target)
        if perf_key in perf_map:
            actual = perf_map[perf_key]
        else:
            try:
                actual = get_actual_performance(
                    target, target_type, prev_date, horizon=1, code=pred.get("code")
                )
            except Exception as e:
                print(f"  单条行情抓取失败，按无数据处理 {target}: {e}")
                actual = None
            perf_map[perf_key] = actual
        
        if actual is None:
            no_data_count += 1
            continue
        
        reviewed += 1
        score = score_prediction(pred, actual)
        ret = actual["return_pct"]
        
        dir_label = {"bullish": "看多", "bearish": "看空", "neutral": "中性"}.get(direction, direction)
        ch_label = channel_label.get(channel, channel)
        
        # 只有明确方向才进入对错分母；unknown/mixed 已在抓取前跳过。
        if direction == "bullish":
            is_correct = ret > 0
        elif direction == "bearish":
            is_correct = ret < 0
        else:
            is_correct = abs(ret) < 1

        if is_correct:
            correct_count += 1
            mark = "✓ 正确"
        else:
            wrong_count += 1
            mark = "✗ 错误"
        
        review_lines.append(
            f"  {mark} | {ch_label}「{blogger}」{dir_label} {target} | "
            f"预测理由: {reason[:30]} | 实际: {ret:+.2f}%"
        )
    
    if reviewed == 0:
        review_lines.append("  无可复盘的预测（均为板块类或无数据）")
    else:
        total = correct_count + wrong_count
        hit_rate = correct_count / total * 100 if total > 0 else 0
        review_lines.append("-" * 60)
        review_lines.append(
            f"  复盘统计: {reviewed}条已验证 | 正确{correct_count} | 错误{wrong_count} | "
            f"无数据{no_data_count} | 命中率{hit_rate:.0f}%"
        )
        review_lines.append("  提示：请根据昨日预测对错情况，修正今日判断方向。")
    
    review_lines.append("=" * 60)

    print(f"昨日预测复盘完成: 已验证 {reviewed} 条 | 无数据 {no_data_count} 条")

    return "\n".join(review_lines)


def extract_predictions(content, channel, blogger, date_str):
    channel_label = CHANNEL_LABELS.get(channel, "博主")

    result_text = deepseek_summary(
        content,
        sysprompt=(
            f"你是一个金融信息结构化提取引擎。你的任务是从{channel_label}的内容中，"
            "提取出所有可验证的投资预测观点。\n\n"
            "提取规则：\n"
            "1. 提取明确的当前观点、操作建议和风险警告；历史复盘只能标为recap，不能误作当前推荐\n"
            "2. 纯数据引用、新闻陈述、与投资无关的内容不提取；仅举例提到且没有明确观点的标为mention\n"
            "3. 每个观点必须包含：方向、标的、理由摘要、观点意图、预计持有周期\n"
            "4. 如果内容中确实没有可提取观点，返回空列表\n"
            "5. direction只能是: bullish / bearish / neutral / unknown；看空、回避、禁止买入均为bearish；无法判断方向时填unknown\n"
            "6. target_type只能是: index / sector / stock 之一\n"
            "7. 对于股票标的，尽可能同时提供6位数字代码（code字段）\n"
            "8. 对于指数标的，使用标准代码（上证000001/深证成指399001/创业板399006/科创50-000688/沪深300-000300）\n"
            "9. intent只能是: recommend(明确推荐/做多) / warn(风险警告/减仓离场) / "
            "watch(观察等待/条件触发) / recap(历史复盘) / mention(仅提及) / other\n"
            "10. horizon只能是: intraday(日内) / short(数日到两周) / swing(数周到数月) / "
            "medium(数月到一年) / long(一年以上) / unknown；原文未说明时填unknown\n"
            "11. evidence保留支持该观点的一句原文证据（不超过120字），source_time填原文明确时间，否则留空\n\n"
            "输出严格JSON格式：\n"
            '{{"predictions":[{{"direction":"bullish","target":"创业板指","target_type":"index",'
            '"code":"399006","reason":"技术面回踩企稳后有望反弹","confidence":"high",'
            '"intent":"watch","horizon":"short","evidence":"回踩企稳后再考虑加仓",'
            '"source_time":""}}]}}'
        ),
        userprompt=f"请从以下{channel_label}「{blogger}」的内容中提取所有可验证的投资预测观点：\n\n",
        thinking={"type": "disabled"},
        response_format={"type": "json_object"},
        temperature=0.05,
        max_tokens=4096,
        model=FLASH_MODEL,  # 结构化提取为轻量任务，用 flash 降本提速
    )

    try:
        json_match = re.search(r'\{[\s\S]*\}', result_text)
        if json_match:
            data = json.loads(json_match.group())
            predictions = data.get("predictions", [])
            normalized = []
            for pred in predictions:
                if not isinstance(pred, dict):
                    continue
                pred = normalize_prediction(pred)
                pred["channel"] = channel
                pred["blogger"] = blogger
                pred["date"] = date_str
                pred["record_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                # LLM 通常只给裸6位代码，统一规范化为带前缀存储（sh600519/sz399006…）
                raw_code = pred.get("code", "")
                if raw_code:
                    tt = pred.get("target_type")
                    pred["code"] = normalize(raw_code, tt if tt in ("index", "stock") else None) or raw_code
                pred["prediction_id"] = prediction_identity(pred)
                normalized.append(pred)
            return normalized
    except (json.JSONDecodeError, Exception) as e:
        print(f"  解析预测失败 [{blogger}]: {e}")

    return []


def save_predictions(predictions, channel, date_str, archive_folder):
    if not predictions:
        print(f"  无预测记录可保存 [{channel}]")
        return

    filename = PREDICTION_FILENAME.format(channel=channel, date=date_str)
    filepath = os.path.join(archive_folder, filename)

    existing = []
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, list):
                raise ValueError("预测文件顶层不是列表")
        except Exception as e:
            # 不解析就覆盖可能永久损坏历史归档；交由上层记录失败。
            print(f"  读取已有预测失败，停止写入以免覆盖: {filepath}: {e}")
            return

    known_ids = set()
    for p in existing:
        if not isinstance(p, dict):
            continue
        known_ids.add(p.get("prediction_id") or prediction_identity(normalize_prediction(p)))
    added = 0
    for pred in predictions:
        if not isinstance(pred, dict):
            continue
        item = normalize_prediction(pred)
        item.setdefault("date", date_str)
        item.setdefault("channel", channel)
        if not item.get("prediction_id"):
            item["prediction_id"] = prediction_identity(item)
        if item["prediction_id"] in known_ids:
            continue
        known_ids.add(item["prediction_id"])
        existing.append(item)
        added += 1

    if added == 0:
        print(f"  预测记录无新增（跳过重复）: {filepath}")
        return

    _atomic_write_json(filepath, existing)

    print(f"  预测记录已保存: {filepath} (新增{added}条，共{len(existing)}条)")


def load_predictions(archive_folder, channel=None, date_str=None):
    all_preds = []

    if not os.path.exists(archive_folder):
        return all_preds

    for fname in os.listdir(archive_folder):
        if not fname.startswith("predictions_") or not fname.endswith(".json"):
            continue

        if channel and not fname.startswith(f"predictions_{channel}_"):
            continue

        if date_str and date_str not in fname:
            continue

        filepath = os.path.join(archive_folder, fname)
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                preds = json.load(f)
            if isinstance(preds, list):
                all_preds.extend(normalize_prediction(p) for p in preds if isinstance(p, dict))
        except Exception as e:
            print(f"  读取预测文件失败 {fname}: {e}")

    return all_preds


def record_predictions_from_advice(advice_text, channel, blogger, date_str, archive_folder):
    if not advice_text or len(advice_text.strip()) < 50:
        print(f"  内容过短，跳过预测提取 [{channel}/{blogger}]")
        return []

    print(f"  提取预测观点: [{channel}] {blogger}")
    try:
        predictions = extract_predictions(advice_text, channel, blogger, date_str)
    except Exception as e:
        # 预测提取是附属步骤，失败不应中断主流程（投资建议已生成）
        print(f"  预测提取失败，跳过 [{channel}/{blogger}]: {e}")
        return []

    if predictions:
        print(f"  提取到 {len(predictions)} 条预测观点")
        try:
            save_predictions(predictions, channel, date_str, archive_folder)
        except Exception as e:
            # 预测是附属统计，落盘失败不得阻断已生成的投资建议和推送。
            print(f"  预测保存失败，跳过本次入库 [{channel}/{blogger}]: {e}")
            return []
    else:
        print(f"  未提取到预测观点 [{channel}/{blogger}]")

    return predictions
