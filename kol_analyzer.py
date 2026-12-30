import os
import re
import json
from datetime import datetime, timedelta
from date_utils import get_current_analysis_date, ensure_archive_folder, print_date_info, get_friday_date_for_weekend, get_next_trading_day
from bili_summary import run_bili_task
from wechat_weread import run_wechat_task, WECHAT_ENABLED
from weibo_get import run_weibo_task
from deepseek_summary import deepseek_summary
from momentum_analyzer import run_momentum_analysis
from prediction_recorder import record_predictions_from_advice, generate_yesterday_review
from position_manager import run_position_analysis, list_positions, load_positions, calculate_portfolio_risk, format_portfolio_risk_report, fetch_position_f10_and_news, format_position_f10_report
from wechat_push import push_to_wechat
from cookie_validator import perform_unified_login
from backtest_analyzer import load_latest_backtest_stats, format_backtest_summary_for_prompt
from market_breadth import run_market_breadth_analysis
from fund_flow_analysis import run_fund_flow_analysis, format_stock_fund_flow_summary
from sector_volume_monitor import run_sector_volume_analysis
from momentum_analyzer import run_position_relative_strength, format_relative_strength_report
from signal_knowledge_base import format_kb_summary_for_prompt, record_signals_from_analysis, update_signal_outcomes
from advice_history import format_history_for_prompt, record_advice
from deepseek_summary import deepseek_chat
from stage_timer import stage, timed, timer, fmt_secs

class KOLAnalyzer:
    """KOL分析器主类，用于执行各平台任务并合并投资建议"""
    
    def __init__(self):
        self.current_date, date_reason, self.archive_folder = get_current_analysis_date()
        print_date_info()
        
        ensure_archive_folder(self.archive_folder)
    
    def run_bili_task(self):
        """运行B站视频分析任务"""
        print("\n" + "="*50)
        print("开始执行B站视频分析任务")
        print("="*50)
        
        bili_advice_path = os.path.join(self.archive_folder, f"bili_投资建议_{self.current_date}.txt")
        if os.path.exists(bili_advice_path):
            try:
                with open(bili_advice_path, "r", encoding="utf-8") as f:
                    bili_advice = f.read()
            except Exception as e:
                print(f"读取现有B站投资建议失败: {str(e)}")
                bili_advice = ""
            if bili_advice.strip():
                print(f"B站投资建议文件已存在: {bili_advice_path}")
                print("跳过B站任务执行")
                print(f"已读取现有B站投资建议，长度: {len(bili_advice)}字符")
                return bili_advice
            print(f"现有B站投资建议为空，重新生成: {bili_advice_path}")
        
        try:
            bili_advice = run_bili_task()
            print(f"B站任务完成，返回投资建议: {bili_advice is not None}")
            return bili_advice
        except Exception as e:
            print(f"B站任务执行失败: {str(e)}")
            return None
    
    def run_wechat_task(self):
        """运行微信公众号文章分析任务"""
        print("\n" + "="*50)
        print("开始执行微信公众号文章分析任务")
        print("="*50)

        if not WECHAT_ENABLED:
            print("微信任务已禁用（WECHAT_ENABLED=False），跳过执行")
            return None

        wechat_advice_path = os.path.join(self.archive_folder, f"wechat_投资建议_{self.current_date}.txt")
        if os.path.exists(wechat_advice_path):
            print(f"微信投资建议文件已存在: {wechat_advice_path}")
            print("跳过微信任务执行")
            try:
                with open(wechat_advice_path, "r", encoding="utf-8") as f:
                    wechat_advice = f.read()
                print(f"已读取现有微信投资建议，长度: {len(wechat_advice)}字符")
                return wechat_advice
            except Exception as e:
                print(f"读取现有微信投资建议失败: {str(e)}")
                return None
        
        try:
            wechat_advice = run_wechat_task()
            print(f"微信任务完成，返回投资建议: {wechat_advice is not None}")
            return wechat_advice
        except Exception as e:
            print(f"微信任务执行失败: {str(e)}")
            return None
    
    def run_weibo_task(self):
        """运行微博分析任务"""
        print("\n" + "="*50)
        print("开始执行微博分析任务")
        print("="*50)
        
        weibo_advice_path = os.path.join(self.archive_folder, f"weibo_投资建议_{self.current_date}.txt")
        if os.path.exists(weibo_advice_path):
            print(f"微博投资建议文件已存在: {weibo_advice_path}")
            print("跳过微博任务执行")
            try:
                with open(weibo_advice_path, "r", encoding="utf-8") as f:
                    weibo_advice = f.read()
                print(f"已读取现有微博投资建议，长度: {len(weibo_advice)}字符")
                return weibo_advice
            except Exception as e:
                print(f"读取现有微博投资建议失败: {str(e)}")
                return None
        
        try:
            weibo_advice = run_weibo_task()
            print(f"微博任务完成，返回投资建议: {weibo_advice is not None}")
            return weibo_advice
        except Exception as e:
            print(f"微博任务执行失败: {str(e)}")
            return None
    
    def merge_investment_advice(self, bili_advice, wechat_advice, weibo_advice):
        """使用DeepSeek合并B站、微信和微博的投资建议"""
        print("\n" + "="*50)
        print("开始合并投资建议")
        print("="*50)
        
        merged_advice_path = os.path.join(self.archive_folder, f"综合投资建议_{self.current_date}.txt")
        if os.path.exists(merged_advice_path):
            print(f"综合投资建议文件已存在: {merged_advice_path}")
            print("跳过投资建议合并")
            try:
                with open(merged_advice_path, "r", encoding="utf-8") as f:
                    merged_advice = f.read()
                print(f"已读取现有综合投资建议，长度: {len(merged_advice)}字符")
                return merged_advice
            except Exception as e:
                print(f"读取现有综合投资建议失败: {str(e)}")
                return None
        
        if not bili_advice and not wechat_advice and not weibo_advice:
            print("没有可用的投资建议，跳过合并")
            return None
        
        momentum_report, momentum_results = timed(
            "动量因子分析", run_momentum_analysis,
            bili_advice=bili_advice,
            wechat_advice=wechat_advice,
            weibo_advice=weibo_advice
        )
        
        if momentum_report:
            momentum_report_path = os.path.join(self.archive_folder, f"动量分析报告_{self.current_date}.txt")
            try:
                with open(momentum_report_path, "w", encoding="utf-8") as f:
                    f.write(momentum_report)
                print(f"动量分析报告已保存到: {momentum_report_path}")
            except Exception as e:
                print(f"保存动量分析报告失败: {str(e)}")
        
        combined_content = ""
        if bili_advice:
            combined_content += f"=== B站视频分析投资建议 ===\n{bili_advice}\n\n"
        if wechat_advice:
            combined_content += f"=== 微信公众号文章分析投资建议 ===\n{wechat_advice}\n\n"
        if weibo_advice:
            combined_content += f"=== 微博分析投资建议 ===\n{weibo_advice}\n\n"
        
        if momentum_report:
            combined_content += f"=== 重点关注标的动量分析 ===\n{momentum_report}\n\n"
        
        # 加载回测命中率统计，动态调整博主权重
        backtest_stats = timed("博主回测命中率加载", load_latest_backtest_stats)
        backtest_summary = format_backtest_summary_for_prompt(backtest_stats)
        if backtest_summary:
            combined_content += f"=== 博主历史预测命中率 ===\n{backtest_summary}\n\n"
            print("已注入博主回测命中率到合并prompt")
        
        # 生成昨日预测复盘；行情/统计属于附属信息，失败不得阻断主建议。
        try:
            yesterday_review = timed("昨日预测复盘", generate_yesterday_review, self.current_date)
            if yesterday_review:
                combined_content += f"=== 昨日预测复盘 ===\n{yesterday_review}\n\n"
                print("已注入昨日预测复盘到合并prompt")
        except Exception as e:
            print(f"昨日预测复盘失败（不影响主流程）: {e}")
        
        # 市场宽度分析
        try:
            market_breadth_report, market_snapshot = timed(
                "市场宽度分析", run_market_breadth_analysis, return_snapshot=True
            )
            if market_breadth_report:
                combined_content += f"=== 市场宽度分析 ===\n{market_breadth_report}\n\n"
                print("已注入市场宽度分析到合并prompt")
                # 缓存供 build_chat_context 复用，避免推送后重复计算
                self._market_breadth_report = market_breadth_report
                self._market_breadth_snapshot = market_snapshot
        except Exception as e:
            print(f"市场宽度分析失败（不影响主流程）: {e}")
        
        # 持仓组合风险分析
        try:
            risk_data = timed("持仓组合风险分析", calculate_portfolio_risk)
            if risk_data:
                self._portfolio_risk_data = risk_data
                risk_report = format_portfolio_risk_report(risk_data)
                combined_content += f"=== 持仓组合风险分析 ===\n{risk_report}\n\n"
                print("已注入持仓组合风险分析到合并prompt")
        except Exception as e:
            print(f"持仓组合风险分析失败（不影响主流程）: {e}")

        # 资金面分析（行业/概念资金流、个股资金流、持仓股资金流、两融余额）
        try:
            positions_for_fund = load_positions()
            fund_flow_report = timed("资金面分析", run_fund_flow_analysis, positions_for_fund)
            if fund_flow_report:
                self._fund_flow_report = fund_flow_report
                combined_content += f"=== 资金面分析（行业/概念/个股资金流+两融） ===\n{fund_flow_report}\n\n"
                fund_report_path = os.path.join(
                    self.archive_folder, f"资金面分析报告_{self.current_date}.txt"
                )
                try:
                    with open(fund_report_path, "w", encoding="utf-8") as f:
                        f.write(fund_flow_report)
                except Exception as save_err:
                    print(f"保存资金面报告失败（不影响主流程）: {save_err}")
                print("已注入资金面分析到合并prompt")
        except Exception as e:
            print(f"资金面分析失败（不影响主流程）: {e}")

        # 板块放量监控（底部放量=机会，顶部放量=风险）
        try:
            sector_report = timed("板块放量监控", run_sector_volume_analysis)
            if sector_report:
                combined_content += f"=== 板块放量监控（底部放量机会 / 顶部放量风险） ===\n{sector_report}\n\n"
                print("已注入板块放量监控到合并prompt")
                sector_report_path = os.path.join(self.archive_folder, f"板块放量监控报告_{self.current_date}.txt")
                with open(sector_report_path, "w", encoding="utf-8") as f:
                    f.write(sector_report)
                print(f"板块放量监控报告已保存到: {sector_report_path}")
        except Exception as e:
            print(f"板块放量监控失败（不影响主流程）: {e}")

        # 持仓股相对所属行业强弱（RS = 个股涨幅 - 行业涨幅）
        try:
            # 注意：与 run_all_tasks 里的 F10 抓取重复，是主要可优化点之一
            f10_data_for_rs = timed("持仓F10/新闻公告抓取", fetch_position_f10_and_news)
            if f10_data_for_rs:
                rs_data = timed("持仓股相对行业强弱", run_position_relative_strength, f10_data_for_rs)
                if rs_data and rs_data.get("results"):
                    rs_report = format_relative_strength_report(rs_data)
                    combined_content += f"=== 持仓股相对所属行业强弱 ===\n{rs_report}\n\n"
                    print("已注入持仓股相对强弱到合并prompt")
        except Exception as e:
            print(f"持仓股相对强弱分析失败（不影响主流程）: {e}")
        
        # 信号-胜率知识库：先更新历史信号收益，再注入摘要
        try:
            with stage("知识库-回填历史信号收益"):
                update_signal_outcomes()
            kb_summary = format_kb_summary_for_prompt()
            if kb_summary:
                combined_content += f"=== 信号-胜率知识库 ===\n{kb_summary}\n\n"
                print("已注入信号-胜率知识库到合并prompt")
        except Exception as e:
            print(f"信号知识库更新失败（不影响主流程）: {e}")
        
        # 建议历史：注入过去N天观点，避免反复
        try:
            history_text = timed("建议历史加载(7天)", format_history_for_prompt, days=7)
            if history_text:
                combined_content += f"=== 过去7天建议历史 ===\n{history_text}\n\n"
                print("已注入建议历史到合并prompt")
        except Exception as e:
            print(f"建议历史加载失败（不影响主流程）: {e}")
        
        print(f"准备合并的投资建议内容长度: {len(combined_content)}字符")
        
        try:
            # 目标交易日 = 数据日（current_date）的下一交易日，由程序确定而非 LLM 推算
            target_date = get_next_trading_day(self.current_date)
            
            # 平台固定权重尚未经样本外验证，不按来源机械分配权重。
            weight_guidance = (
                "证据使用原则：\n"
                "- 不预设B站/微信/微博的固定权重，也不以提及人数机械判定观点优劣；"
                "优先采用有数据、有逻辑、可验证且能被量能/价格/广度印证的信息\n"
            )
            if backtest_stats:
                weight_guidance += (
                    "- 「博主历史预测命中率」仅作参考：低命中率博主的观点需更谨慎，"
                    "高命中率博主也不能替代当前证据；不得仅凭命中率给出交易结论\n"
                )
            else:
                weight_guidance += "- 当前没有足够的历史命中率样本，不使用固定平台百分比权重\n"
            weight_guidance += "\n"
            
            merged_advice = timed(
                "DeepSeek 合并生成（含思考链）", deepseek_summary,
                combined_content,
                sysprompt=(
                    "你是首席投资策略官。你的任务不是复述素材，而是去重、裁决并压缩成一份"
                    "能在一分钟内读完重点、可供明日执行的交易计划。\n\n"
                    + weight_guidance +
                    "写作与决策规则：\n"
                    "1. 不按平台分章节，不做三源交叉验证矩阵；把相同议题合并，只写最终结论和改变结论的关键证据。\n"
                    "2. 不复述长篇逻辑链，不逐一点评博主；只有具体数据、新增催化、可验证事实或真正的分歧值得保留。"
                    "需要署名时用“某博主/某文章”或人名括注即可，每个议题最多保留一个最有力证据。\n"
                    "3. 昨日复盘只保留影响今日决策的偏差和教训，最多3条；不要逐条列出预测对错。\n"
                    "4. 仓位、方向、回踩/突破条件、失效条件若在多处出现，只在最合适的位置写一次。"
                    "情景预案不单独展开，合并为最多2条“如果…则…”的风险应对。\n"
                    "5. 不使用“核心50%+卫星25%+现金25%”等互相冲突的多套仓位表述；只给一套总仓位区间、"
                    "上限和各方向占组合仓位。无可靠依据时降低仓位或写不参与，不强行推荐标的。\n"
                    "6. 除价格监控表外，正文不得重复具体价格、目标价或止损价；这些由自动盯盘表承载。\n"
                    "7. 明确区分事实、推断和条件。数据缺失就写缺失，不把失效的北向资金、"
                    "获取失败的个股资金流或KOL对主力的猜测当作有效依据；"
                    "关键行情/资金证据必须核对数据日期，报告生成时间不等于行情日期。\n"
                    "8. 开头必须先给明确的基准 Go/No-Go，不要写“若…则Go、否则No-Go”式条件句；"
                    "适用条件与失效边界放到“执行边界”。不得使用占位符或模棱两可。\n"
                    "9. 持仓裁决分四层：账户集中度与风险预算、中期基本面、当日量价/资金、原计划触发状态。"
                    "不得因单日上涨就断言基本面反转，也不得无视新增放量和资金证据重复旧结论；"
                    "减仓若仅为降低集中度，应明确这是风险管理而非预测下跌。\n"
                    "10. 制定新价格警报前必须对照最新收盘价/报价、均线、支撑阻力和ATR。"
                    "若上方减仓价已低于或等于最新价，或下方止损价已高于或等于最新价，"
                    "不得再写成等待触及的反弹阻力/跌破支撑；应明确“原阈值已越过，需按当前结构重估”，"
                    "不得为了维持原计划编造新价位。组合权重必须使用风险报告注明的分母。"
                ),
                userprompt=(
                    f"以下是来自三大平台的投资分析与动量数据，请汇编成【明日作战计划】（而非分析报告）：\n\n"
                    f"当前数据日期：{self.current_date}；本作战计划服务目标：{target_date}（下一交易日）。\n"
                    f"标题务必写作战计划（{target_date}），正文中涉及日期一律使用 {target_date}，严禁自行推算日期。\n\n"
                    "请输出【短版作战计划】。正文目标 1800-2800 个汉字，最多不超过 3500 字"
                    "（均不含价格表和 IF...THEN 条件）；信息不足时可以更短，不得为凑字数扩写。\n"
                    "相同结论只出现一次，结尾不要再总结或复述开头裁决。按以下四部分输出：\n\n"
                    "# 作战计划（" + target_date + "）\n"
                    "**一句话裁决：** 用不超过180字写清 Go/No-Go（或条件式Go）、总仓位区间与上限、"
                    "第一优先方向、最大风险。这是全篇唯一的总决策。\n\n"
                    "## 1. 做什么\n"
                    "- 仓位：只给一套目标仓位、上限和当前持仓调整动作；没有持仓就直接写空仓/既有持仓状态。\n"
                    "- 优先方向：最多3条，每条按“方向/标的范围｜动作与仓位｜一句核心理由”书写。\n"
                    "- 回避：最多3条，只写方向和最关键原因。\n"
                    "- 与昨日相比：仅在方向、仓位或标的发生实质变化时写最多2条；无变化则省略。\n\n"
                    "## 2. 为什么\n"
                    "把三源观点、动量、市场宽度、量能、资金、持仓风险和昨日复盘合并后，"
                    "按重要性保留最多5条“关键证据/分歧”，每条不超过100字。\n"
                    "格式：【主题】结论｜关键数据或事实（可括注来源人名）。\n"
                    "不要按平台分节，不要逐条复述博主观点，不要交叉验证矩阵，不要重复第1部分的操作建议。"
                    "昨日复盘仅在纠正今日决策时保留；环境只写会改变仓位或方向的量能、宽度、资金、趋势与外部事件。\n\n"
                    "## 3. 执行边界\n"
                    "最多3条，写清入场节奏、不追高条件、逻辑失效后的处理；"
                    "只写会改变动作的风险，不展开 Plan A/B/C、黑天鹅长文或一般性免责声明。"
                    "具体价格不得在本部分出现，统一引用“见价格警报清单”。\n\n"
                    "## 4. 价格警报清单（机器盯盘）\n"
                    "只保留明日真正需要弹窗的关键价格：现有持仓的止损/减仓警报必须保留；"
                    "候选标的每个最多保留买入与失效两条；删除非核心、重复和依据不足的价位，全表最多15行。"
                    "这是全篇唯一允许出现具体价格的地方。\n"
                    "表格四列必须满足以下硬性要求：\n"
                    "- 触发动作：写成“人工复核后的预案”，不是自动交易指令。区分首批、跟进和失效保护，"
                    "每批只写本批比例或目标仓位，禁止把未拆分的“减仓50%”作为一次性立即动作。\n"
                    "  持仓减仓优先写成“首批减仓原持仓15%”“确认后再减原持仓15%”“跌破失效位则清仓剩余”；"
                    "若使用“减仓至X%/加仓至X%”，明确这是目标组合权重，不是股数比例。"
                    "比例必须来自风险预算、持仓集中度和流动性，不得机械套用固定数字。\n"
                    "  只有支撑/趋势失效时才使用“清仓剩余/止损离场”；单纯触及阻力或浮盈回撤不得直接等同基本面清仓。\n"
                    "  动作词限 买入/加仓/减仓/清仓/止损/止盈/持有，并带批次、比例或目标仓位。\n"
                    "- 监控原因：必须明确方向——上方用\"阻力/高点/高位\"，下方用\"支撑/下沿/低点/低位\"，如\"跌破波段低点支撑\"\"触及20日高点阻力\"。\n"
                    "- 标的列：个股/ETF必须在名称后附6位代码（程序据此定位行情），指数写名称即可。\n"
                    "  标的 | 警报价 | 触发动作 | 监控原因\n"
                    "  XXX(600519)  | 15.2   | 止损离场 | 跌破波段低点下方支撑\n"
                    "  上证指数     | 18.5   | 止盈减半 | 触及上方整数阻力\n"
                    "紧接表格后补一小节【复合触发条件】：只用 IF...THEN... 一行一条，"
                    "写**价格以外**的可监控判据（成交额、量比、涨跌幅、高开低开、均线、连板数、炸板家数），"
                    "价格判据不得在此重复。示例：\n"
                    "  IF 开盘30分钟两市成交额>4000亿 THEN 突破确认，科技仓可加至30%\n"
                    "  IF 科创50高开>0.5% AND 量比<1.1 THEN 不追高\n"
                    "复合条件最多4条，只保留会改变总仓位或核心方向的条件，不得与正文或价格表重复。\n\n"
                    "=== 以下为分析素材 ===\n\n"
                ),
                temperature=0.15,
                # 不覆盖 max_tokens：思考链(reasoning_tokens)与正文共用同一预算，
                # 继承 MODEL_CONFIG 的 32768 给正文留足空间（20480 时曾被思考挤掉后半篇）
            )
            
            merged_advice_path = os.path.join(self.archive_folder, f"综合投资建议_{self.current_date}.txt")
            with open(merged_advice_path, "w", encoding="utf-8") as f:
                f.write(f"综合投资建议 - {self.current_date}\n")
                f.write(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("="*50 + "\n\n")
                f.write(merged_advice)
            
            print(f"综合投资建议已保存到: {merged_advice_path}")
            
            # 生成盯盘参数文件（供 market_monitor.py 读取，盘中条件触发时弹窗提醒）
            # 参数服务于"下一交易日"：目标日期由程序计算（target_date），不依赖建议文本推算；
            # generated_from 指向真实的建议文件（按数据日命名）
            self._monitor_params_path = None
            try:
                from generate_monitor_params import generate_monitor_params
                monitor_file = timed(
                    "盯盘参数生成", generate_monitor_params,
                    merged_advice, target_date, self.archive_folder, use_llm=False,
                    meta_extra={"generated_from": f"综合投资建议_{self.current_date}.txt"},
                )
                if monitor_file:
                    # 解析不到任何条件时不推送空参数（此前建议正文被截断曾导致 0 条 alerts 仍照推）
                    monitor_payload = None
                    try:
                        with open(monitor_file, "r", encoding="utf-8") as mf:
                            monitor_payload = json.load(mf)
                            n_alerts = len(monitor_payload.get("alerts") or [])
                    except Exception:
                        n_alerts = -1
                    if n_alerts == 0:
                        print(f"⚠️ 盯盘参数解析到 0 条监控条件，跳过推送（请检查建议正文是否完整、价格警报清单是否存在）")
                    else:
                        self._monitor_params_path = monitor_file
                        print(f"盯盘参数已生成: {monitor_file}（{n_alerts} 条条件）")

                    # 将程序复核结果同步到保存/推送的正文，避免正文仍催促执行已停用的旧动作。
                    warnings = ((monitor_payload or {}).get("meta", {})
                                .get("price_validation", {}).get("warnings") or [])
                    if warnings:
                        review_note = (
                            "\n\n## 程序价格复核（优先于上方旧阈值）\n"
                            "以下警报价已被最近收盘价越过，对应普通价格条件会立即成立，"
                            "盯盘文件已停用；原动作必须结合最新量价和风险预算重新评估，"
                            "不得按“反弹触及阻力/跌破支撑”机械执行：\n- "
                            + "\n- ".join(warnings)
                        )
                        merged_advice += review_note
                        self._merged_advice = merged_advice
                        with open(merged_advice_path, "w", encoding="utf-8") as f:
                            f.write(f"综合投资建议 - {self.current_date}\n")
                            f.write(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                            f.write("=" * 50 + "\n\n")
                            f.write(merged_advice)
            except Exception as e:
                print(f"生成盯盘参数失败（不影响主流程）: {e}")
            
            # 提取并保存综合投资建议的预测观点
            timed("预测观点入库", record_predictions_from_advice,
                  merged_advice, "merged", "综合分析", self.current_date, self.archive_folder)
            
            # 记录信号事件到知识库（用于长期胜率统计）
            try:
                from prediction_recorder import load_predictions
                from signal_knowledge_base import parse_market_advice_direction

                market_direction = parse_market_advice_direction(merged_advice)
                kol_preds = load_predictions(self.archive_folder)
                market_snapshot = getattr(self, "_market_breadth_snapshot", None)

                with stage("知识库-记录信号事件"):
                    record_signals_from_analysis(
                        momentum_results, kol_preds, market_snapshot,
                        market_advice_direction=market_direction,
                    )
            except Exception as e:
                print(f"记录信号事件到知识库失败（不影响主流程）: {e}")
            
            # 记录当日建议到历史（用于多日连续性追踪）
            try:
                timed("建议历史写入", record_advice, self.current_date, merged_advice)
            except Exception as e:
                print(f"记录建议历史失败（不影响主流程）: {e}")
            
            print("投资建议合并完成")
            return merged_advice
            
        except Exception as e:
            print(f"合并投资建议失败: {str(e)}")
            return None
    
    def _resolve_monitor_params_path(self):
        """定位盯盘参数 JSON 文件

        优先本次生成路径；否则在归档目录/根目录按文件名日期取最新的
        monitor_params_*.json（文件名日期为下一交易日，与 current_date 不一致，
        不能用 current_date 直接拼）。

        Returns:
            str 或 None: 存在的文件路径
        """
        import glob

        candidates = []
        p = getattr(self, "_monitor_params_path", None)
        if p:
            candidates.append(p)
        if self.archive_folder:
            candidates += sorted(glob.glob(
                os.path.join(self.archive_folder, "monitor_params_*.json")))
        for c in candidates:
            if os.path.exists(c):
                return c
        return None

    def run_all_tasks(self, skip_login: bool = False, include_position: bool = True):
        """顺序运行所有任务并合并投资建议
        
        Args:
            skip_login: 是否跳过统一登录流程
            include_position: 是否包含持仓分析
        """
        print("\n" + "="*60)
        print(f"开始执行KOL分析任务 - {self.current_date}")
        print("="*60)
        timer.reset()
        
        if not skip_login:
            login_results = timed("统一登录/凭据检查", perform_unified_login)
            print("\n>>> 登录状态检查完成，开始执行任务...")
        else:
            print("\n>>> 跳过统一登录流程，直接执行任务...")
        
        print("\n>>> 任务执行顺序: 微博 → 微信 → B站")
        
        try:
            weibo_advice = timed("微博任务", self.run_weibo_task)
        except Exception as e:
            print(f"微博任务异常: {e}")
            weibo_advice = None
        
        try:
            wechat_advice = timed("微信任务", self.run_wechat_task)
        except Exception as e:
            print(f"微信任务异常: {e}")
            wechat_advice = None
        
        try:
            bili_advice = timed("B站任务", self.run_bili_task)
        except Exception as e:
            print(f"B站任务异常: {e}")
            bili_advice = None
        
        try:
            merged_advice = timed("合并投资建议", self.merge_investment_advice,
                                  bili_advice, wechat_advice, weibo_advice)
        except Exception as e:
            print(f"合并投资建议异常: {e}")
            merged_advice = None
        
        position_result = None
        match_result = None
        match_report = None
        
        if include_position:
            print("\n" + "="*60)
            print("持仓分析")
            print("="*60)
            
            positions = load_positions()
            if positions["stocks"] or positions["indices"]:
                try:
                    position_result, match_result, match_report = timed(
                        "持仓分析与KOL匹配", run_position_analysis,
                        bili_advice=bili_advice,
                        wechat_advice=wechat_advice,
                        weibo_advice=weibo_advice
                    )
                except Exception as e:
                    print(f"持仓分析异常: {e}")
                    position_result, match_result, match_report = None, None, None
                
                if match_report:
                    match_report_path = os.path.join(self.archive_folder, f"持仓匹配分析_{self.current_date}.txt")
                    try:
                        with open(match_report_path, "w", encoding="utf-8") as f:
                            f.write(match_report)
                        print(f"持仓匹配分析已保存到: {match_report_path}")
                    except Exception as e:
                        print(f"保存持仓匹配分析失败: {str(e)}")
                
                if position_result:
                    position_report_path = os.path.join(self.archive_folder, f"持仓动量分析_{self.current_date}.txt")
                    try:
                        report_lines = []
                        report_lines.append("=" * 60)
                        report_lines.append("持仓动量分析报告")
                        report_lines.append(f"分析日期: {position_result['analysis_date']}")
                        report_lines.append("=" * 60)
                        
                        if position_result["stocks"]:
                            report_lines.append("\n【股票持仓】")
                            report_lines.append("-" * 40)
                            for s in position_result["stocks"]:
                                report_lines.append(f"\n{s['name']}({s['code']})")
                                report_lines.append(f"  持仓: {s['shares']}股 @ {s['cost_price']}")
                                report_lines.append(f"  最新价: {s['latest_price']:.2f}")
                                report_lines.append(f"  市值: {s['market_value']:.2f}")
                                report_lines.append(f"  盈亏: {s['profit_loss']:+.2f} ({s['profit_pct']:+.2f}%)")
                                factors = s['momentum_factors']
                                report_lines.append(f"  20日收益率: {factors['return_20d']}%")
                                report_lines.append(f"  60日收益率: {factors['return_60d']}%")
                                if factors['trend_strength']:
                                    ts = factors['trend_strength']
                                    report_lines.append(f"  趋势: {ts['trend_direction']} | 强度: {ts['trend_level']} ({ts['overall_strength']})")
                        
                        if position_result["indices"]:
                            report_lines.append("\n【指数/ETF持仓】")
                            report_lines.append("-" * 40)
                            for idx in position_result["indices"]:
                                report_lines.append(f"\n{idx['name']}({idx['code']})")
                                report_lines.append(f"  持仓: {idx['shares']}份 @ {idx['cost_price']}")
                                report_lines.append(f"  最新价: {idx['latest_price']:.2f}")
                                report_lines.append(f"  市值: {idx['market_value']:.2f}")
                                report_lines.append(f"  盈亏: {idx['profit_loss']:+.2f} ({idx['profit_pct']:+.2f}%)")
                                factors = idx['momentum_factors']
                                report_lines.append(f"  20日收益率: {factors['return_20d']}%")
                                report_lines.append(f"  60日收益率: {factors['return_60d']}%")
                                if factors['trend_strength']:
                                    ts = factors['trend_strength']
                                    report_lines.append(f"  趋势: {ts['trend_direction']} | 强度: {ts['trend_level']} ({ts['overall_strength']})")
                        
                        report_lines.append("\n" + "-" * 40)
                        report_lines.append(f"总市值: {position_result['total_market_value']:.2f}")
                        report_lines.append(f"总盈亏: {position_result['total_profit_loss']:+.2f}")
                        report_lines.append("=" * 60)
                        
                        with open(position_report_path, "w", encoding="utf-8") as f:
                            f.write("\n".join(report_lines))
                        print(f"持仓动量分析已保存到: {position_report_path}")
                    except Exception as e:
                        print(f"保存持仓动量分析失败: {str(e)}")

                    # F10基本面与新闻公告
                    try:
                        f10_data = timed("持仓F10/新闻公告抓取", fetch_position_f10_and_news)
                        if f10_data:
                            f10_report = format_position_f10_report(f10_data)
                            f10_report_path = os.path.join(self.archive_folder, f"持仓F10新闻公告_{self.current_date}.txt")
                            with open(f10_report_path, "w", encoding="utf-8") as f:
                                f.write(f10_report)
                            print(f"持仓F10新闻公告已保存到: {f10_report_path}")
                    except Exception as e:
                        print(f"持仓F10新闻公告抓取失败（不影响主流程）: {str(e)}")
            else:
                print("暂无持仓数据，跳过持仓分析")
                print("提示: 使用 position_manager.py 添加持仓信息")
        
        print("\n" + "="*60)
        print("所有KOL分析任务完成")
        print("="*60)

        # 推送综合投资建议到微信（PushPlus）
        try:
            if merged_advice:
                ok, msg = timed("微信推送-综合建议", push_to_wechat,
                                f"KOL分析报告 {self.current_date}",
                                merged_advice
                                )
                if ok:
                    print(f"✓ 综合投资建议推送请求已受理: {msg}")
                else:
                    print(f"微信推送未成功（不影响主流程）: {msg}")

                # 盯盘参数完整 JSON 单独推送：不受建议正文长度/超长截断影响，
                # 保证整个 json 都能复制使用（纯文本模板，避免 markdown 渲染干扰）
                monitor_path = self._resolve_monitor_params_path()
                if monitor_path:
                    try:
                        with open(monitor_path, "r", encoding="utf-8") as f:
                            raw_json = f.read().strip()
                        ok2, msg2 = timed("微信推送-盯盘参数", push_to_wechat,
                                          f"盯盘参数 {self.current_date}（完整JSON）",
                                          raw_json,
                                          template="txt",
                                          )
                        if ok2:
                            print(f"✓ 盯盘参数已推送到微信: {msg2}")
                        else:
                            print(f"盯盘参数推送未成功: {msg2}")
                    except Exception as e:
                        print(f"附加盯盘参数失败（不影响推送）: {e}")
                else:
                    print("未找到盯盘参数文件，跳过盯盘参数推送")
            else:
                print("无综合投资建议，跳过微信推送")
        except Exception as e:
            print(f"微信推送异常（不影响主流程）: {e}")

        # 各阶段耗时汇总（按自身耗时排序，用于定位需要优化的慢阶段）
        timer.report(f"各阶段耗时统计 - {self.current_date}")

        return {
            "bili_advice": bili_advice,
            "wechat_advice": wechat_advice,
            "weibo_advice": weibo_advice,
            "merged_advice": merged_advice,
            "position_result": position_result,
            "match_result": match_result,
            "date": self.current_date
        }

    def build_chat_context(self, result):
        """构建交互式对话的上下文消息列表
        
        将所有分析报告作为系统上下文注入，让后续对话可以引用。
        
        Args:
            result: run_all_tasks 的返回结果
        
        Returns:
            list: messages 列表
        """
        context_parts = [
            f"【时钟与数据基准】当前对话时间：{datetime.now():%Y-%m-%d %H:%M:%S}；"
            f"本次归档分析数据日：{self.current_date}。"
            "归档中的价格、资金、新闻均可能早于当前对话，必须查看各自日期，不得称为“今日实时”。"
        ]

        # 各平台原始建议
        if result.get("bili_advice"):
            context_parts.append(f"【B站投资建议】\n{result['bili_advice']}")
        if result.get("wechat_advice"):
            context_parts.append(f"【微信投资建议】\n{result['wechat_advice']}")
        if result.get("weibo_advice"):
            context_parts.append(f"【微博投资建议】\n{result['weibo_advice']}")
        
        # 动量分析报告
        momentum_path = os.path.join(self.archive_folder, f"动量分析报告_{self.current_date}.txt")
        if os.path.exists(momentum_path):
            try:
                with open(momentum_path, "r", encoding="utf-8") as f:
                    context_parts.append(f"【动量分析报告】\n{f.read()}")
            except Exception:
                pass
        
        # 市场宽度分析（复用合并阶段缓存，避免重复计算）
        market_report = getattr(self, "_market_breadth_report", None)
        if not market_report:
            try:
                market_report = run_market_breadth_analysis()
            except Exception:
                market_report = None
        if market_report:
            context_parts.append(f"【市场宽度分析】\n{market_report}")
        
        # 持仓组合风险（复用合并阶段缓存；旧结果若缺少总资产字段则重算）
        risk_data = getattr(self, "_portfolio_risk_data", None)
        if not risk_data or "total_assets" not in risk_data:
            try:
                risk_data = calculate_portfolio_risk()
                self._portfolio_risk_data = risk_data
            except Exception as e:
                print(f"对话加载组合风险失败: {e}")
                risk_data = None
        if risk_data:
            context_parts.append(
                "【持仓组合风险分析】\n" + format_portfolio_risk_report(risk_data)
            )

        # 资金面报告：此前只进入每日合并建议，对话上下文遗漏，导致被追问时无数据可依。
        fund_report = getattr(self, "_fund_flow_report", None)
        if not fund_report:
            fund_path = os.path.join(self.archive_folder, f"资金面分析报告_{self.current_date}.txt")
            if os.path.exists(fund_path):
                try:
                    with open(fund_path, "r", encoding="utf-8") as f:
                        fund_report = f.read()
                except Exception:
                    fund_report = None
        if fund_report:
            context_parts.append(f"【资金面分析｜注意各项真实日期与口径】\n{fund_report}")
        else:
            context_parts.append(
                "【资金面分析】本次对话未加载到完整资金报告。"
                "个股资金流只能使用每轮按需查询结果；未查询或查询失败均属于未验证，不得猜测。"
            )

        # 持仓匹配分析
        match_path = os.path.join(self.archive_folder, f"持仓匹配分析_{self.current_date}.txt")
        if os.path.exists(match_path):
            try:
                with open(match_path, "r", encoding="utf-8") as f:
                    context_parts.append(f"【持仓匹配分析】\n{f.read()}")
            except Exception:
                pass

        # 板块放量监控（底部放量机会 / 顶部放量风险）
        sector_path = os.path.join(self.archive_folder, f"板块放量监控报告_{self.current_date}.txt")
        if os.path.exists(sector_path):
            try:
                with open(sector_path, "r", encoding="utf-8") as f:
                    context_parts.append(f"【板块放量监控】\n{f.read()}")
            except Exception:
                pass

        # 持仓F10基本面与新闻公告
        f10_path = os.path.join(self.archive_folder, f"持仓F10新闻公告_{self.current_date}.txt")
        if os.path.exists(f10_path):
            try:
                with open(f10_path, "r", encoding="utf-8") as f:
                    context_parts.append(f"【持仓股F10基本面与新闻公告】\n{f.read()}")
            except Exception:
                pass
        
        # 信号知识库
        try:
            kb_summary = format_kb_summary_for_prompt()
            if kb_summary:
                context_parts.append(f"【信号-胜率知识库】\n{kb_summary}")
        except Exception:
            pass
        
        # 建议历史
        try:
            history_text = format_history_for_prompt(days=7)
            if history_text:
                context_parts.append(f"【过去7天建议历史】\n{history_text}")
        except Exception:
            pass
        
        # 综合投资建议（作为助手首条回复）
        merged = result.get("merged_advice", "")
        
        context_text = "\n\n---\n\n".join(context_parts) if context_parts else "暂无分析数据"
        
        system_msg = (
            "你是首席投资策略官，负责基于证据维护持仓与交易计划，而不是为既有观点辩护。\n"
            "【证据与时间】\n"
            "1. 每条数据先看日期、时间、来源和口径。背景中的作战计划是历史预案，"
            "不是当前事实；新闻、KOL观点和昨日资金流不能证明今日盘中仍在流入或上涨。\n"
            "2. 每轮用户消息可能附带【本轮实时证据】。涉及现价、涨跌、量能、资金、"
            "是否突破/跌破时，只能优先使用本轮证据；没有对应数据就明确写“未获取/未验证”，"
            "不得凭用户一句“持续拉涨”或旧报告推断主力行为。\n"
            "3. 资金面必须区分东财主力、新浪netamount、成交额和量价承接，不得混称。"
            "单日净流入、板块上涨、新闻提及均不等于持续建仓或基本面反转。\n"
            "【决策逻辑】\n"
            "4. 把“账户集中度/风险预算”“中期基本面”“当日价格与资金”“原交易计划”分开裁决。"
            "减仓可以是风险管理，不必证明股价必跌；上涨也不自动证明反转。"
            "不得仅为了执行旧计划，把已被现价越过的价位称为“反弹目标/阻力”。\n"
            "5. 若用户指出踏空或判断错误，先核对事实和原计划触发条件，再说明哪条证据改变、"
            "哪条仍未改变；不得机械重复原结论，也不得因情绪从清仓直接翻为追涨。\n"
            "6. 给出动作时写清：当前事实、不变的风险、触发/失效条件、分批数量或比例。"
            "信息不足时允许只给观察清单和需要补取的数据，不编造目标价、支撑位、仓位或确定性。\n"
            "7. 权重必须区分“占账户总资产”和“占证券市值/权益仓内部”；现金未录入时明确分母限制。"
            "低总仓位不等于持仓分散：若某标的占证券市值很高，仍须提示权益仓内部集中风险。"
            "历史股票等权回撤/Beta不得称为真实账户表现。\n"
            "8. 不承诺收益，不把风险管理建议表述为自动交易指令；最后用简短的“结论/证据缺口/动作边界”回答。\n"
            "9. 用户表示已成交时，先核对实际成交股数、均价和持仓是否已更新。口头“减仓50%”"
            "不足以计算精确剩余权重、现金比例或盈亏；未取得成交回报前，不得断言“组合更健康”"
            "“风险已解除”或“现金约多少”，也不得把原计划比例再次套用到剩余仓位。"
            "应提示用 position_manager.py sell 登记真实成交，再按新持仓制定后续保护方案。"
        )
        
        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": f"以下是今日的全部分析报告：\n\n{context_text}"},
        ]
        
        if merged:
            messages.append({"role": "assistant", "content": merged})
        
        return messages

    def _extract_chat_targets(self, user_input, positions, conversation_context=None):
        """从持仓与用户提问中识别本轮需要核验行情的标的。

        只做名称/代码匹配，不猜测“机器人”等行业主题对应哪只股票；
        主题级数据由已有板块报告回答，缺失时明确说明。
        """
        targets = []
        seen = set()
        # 允许“它/这只票/资金面呢”等省略主语的追问继承最近用户问题中的标的；
        # 不扫描助手长回答，避免多标的回答错误继承；历史价格也不会作为当前证据。
        query_text = "\n".join((conversation_context or [])[-2:] + [user_input or ""])

        def add(code, name, kind, focus=False):
            code = str(code or "").strip()
            key = code.lower()
            if not code or code == "000000" or "现金" in str(name):
                return None
            if key in seen:
                target = next(t for t in targets if t["code"].lower() == key)
                target["focus"] = target.get("focus", False) or focus
                return target
            seen.add(key)
            target = {"code": code, "name": name or code, "kind": kind, "focus": focus}
            targets.append(target)
            return target

        for group, kind in (("stocks", "stock"), ("indices", "etf")):
            for p in positions.get(group, []) or []:
                add(p.get("code"), p.get("name"), kind)

        # 用户明确给出的6位代码；已知指数名称优先消除 000688/000300 等歧义。
        from market_symbols import normalize, is_etf_code
        from generate_monitor_params import find_target
        known_code, known_kind, known_name = find_target(query_text)
        if known_code:
            add(normalize(known_code, known_kind), known_name or known_code,
                known_kind or "stock", focus=True)
        for code6 in re.findall(r"(?<!\d)(\d{6})(?!\d)", user_input or ""):
            if known_code == code6 and known_kind:
                kind = known_kind
            else:
                kind = "etf" if is_etf_code(code6) else "stock"
            add(normalize(code6, kind), code6, kind, focus=True)

        # 从当前归档报告动态补充“名称(代码)”别名，支持询问计划中的候选股；
        # 不把任何具体股票名称或案例写死到识别规则中。
        alias_texts = []
        for filename in (f"综合投资建议_{self.current_date}.txt",
                         f"动量分析报告_{self.current_date}.txt"):
            path = os.path.join(self.archive_folder, filename)
            try:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        alias_texts.append(f.read())
            except Exception:
                pass
        for text in alias_texts:
            for match in re.finditer(
                r"([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9]{1,15})\s*"
                r"[（(]\s*((?:sh|sz|bj)?\d{6})\s*[)）]", text
            ):
                alias_name, raw_code = match.group(1), match.group(2)
                if alias_name not in query_text:
                    continue
                code6 = re.search(r"\d{6}", raw_code).group(0)
                _, alias_kind, _ = find_target(alias_name)
                if not alias_kind:
                    if is_etf_code(code6) or "ETF" in alias_name.upper():
                        alias_kind = "etf"
                    elif code6.startswith("399") or "指数" in alias_name:
                        alias_kind = "index"
                    else:
                        alias_kind = "stock"
                add(normalize(raw_code, alias_kind), alias_name, alias_kind, focus=True)

        # 对话中提到的持仓名称（如“牧原还能拿吗”）。
        for group, kind in (("stocks", "stock"), ("indices", "etf")):
            for p in positions.get(group, []) or []:
                name = str(p.get("name") or "")
                short_name = re.sub(r"(股份|集团|黄金|科技|实业|etf|ETF)$", "", name)
                if name and name in query_text:
                    add(p.get("code"), name, kind, focus=True)
                elif len(short_name) >= 2 and short_name in query_text:
                    add(p.get("code"), name, kind, focus=True)
        return targets

    def _build_live_evidence(self, user_input, positions, force_fund=False,
                             conversation_context=None):
        """每轮问答前刷新行情；资金问题按需查询真实交易日资金流。

        任何数据源失败都转化为模型可见的“未验证”，不能静默省略。
        """
        targets = self._extract_chat_targets(user_input, positions, conversation_context)
        if not targets:
            return "【本轮实时证据】未识别到具体个股/ETF；不提供标的级实时结论。"

        from market_monitor import fetch_quotes
        from momentum_analyzer import get_stock_kline, get_index_kline

        quotes = {}
        try:
            quotes = fetch_quotes([t["code"] for t in targets]) or {}
        except Exception as e:
            print(f"对话实时行情刷新失败: {e}")

        lines = [f"抓取时间：{datetime.now():%Y-%m-%d %H:%M:%S}（以每条行情自带日期时间为准）"]
        today = datetime.now().strftime("%Y-%m-%d")
        focused = [t for t in targets if t.get("focus")]
        # 未点名具体标的时才对全部持仓补日K；点名时只深入分析所问标的。
        detail_targets = focused or targets
        detail_codes = {t["code"].lower() for t in detail_targets}
        for t in targets:
            code, name = t["code"], t["name"]
            q = quotes.get(code)
            if not q or not q.get("price"):
                lines.append(f"- {name}({code})：本轮实时行情未获取；不得沿用旧价分析盘中是否触发。")
                continue
            price = float(q["price"])
            prev_close = float(q.get("prev_close") or 0)
            pct = (price / prev_close - 1) * 100 if prev_close > 0 else None
            quote_time = f"{q.get('date') or '日期未知'} {q.get('time') or '时间未知'}"
            stale_note = "" if q.get("date") == today else "（非今日报价，可能为最近收盘）"
            amount_yi = float(q.get("amount") or 0) / 1e8
            line = (
                f"- {q.get('name') or name}({code})：{price:.3f}元，"
                f"涨跌幅{pct:+.2f}%，开{q.get('open')} / 高{q.get('high')} / 低{q.get('low')}，"
                f"成交额{amount_yi:.2f}亿元；报价时间{quote_time}{stale_note}"
            )

            # 用最近日K补充20日量能参照。盘中最后一根日K可能包含当日累计量，
            # 因此只作为粗略参照，不把它等同于实时量比。
            if code.lower() not in detail_codes:
                lines.append(line)
                continue
            try:
                df = get_stock_kline(code, days=45) if t["kind"] == "stock" else get_index_kline(code, days=45)
                if df is not None and len(df) >= 21 and "成交量" in df.columns:
                    volumes = df["成交量"].astype(float).tolist()
                    avg20 = sum(volumes[-21:-1]) / 20
                    last_date = str(df["日期"].iloc[-1])[:10] if "日期" in df.columns else "未知"
                    if avg20 > 0:
                        line += f"；日K最新日期{last_date}，最新成交量/此前20日均量={volumes[-1] / avg20:.2f}倍（非实时量比）"
            except Exception:
                pass
            lines.append(line)

        need_fund = force_fund or any(k in (user_input or "") for k in (
            "资金", "主力", "流入", "流出", "吸筹", "出逃", "量能", "放量", "缩量"
        ))
        if need_fund:
            lines.append("【个股资金流按需核验｜不同口径不可混用】")
            for t in detail_targets:
                if t["kind"] != "stock":
                    continue
                try:
                    lines.append(format_stock_fund_flow_summary(t["code"], t["name"], days=5))
                except Exception as e:
                    lines.append(f"- {t['name']}({t['code']})：资金流未验证（{e}）")
        else:
            lines.append("本轮未查询个股资金净流入（问题未涉及或无需据此判断）；不得声称主力持续流入/流出。")
        return "\n".join(lines)

    def interactive_chat(self, result):
        """交互式对话模式
        
        获取投资建议后进入对话模式，可以继续提问。
        对话上下文包含所有分析报告。
        
        Args:
            result: run_all_tasks 的返回结果
        """
        messages = self.build_chat_context(result)
        
        print("\n" + "=" * 60)
        print("进入交互式对话模式")
        print("输入问题继续探讨，输入 q/quit/exit 退出")
        print("=" * 60)
        
        if result.get("merged_advice"):
            print("\n今日综合投资建议已生成，你可以基于上述建议继续提问。")

        chat_user_inputs = []
        while True:
            try:
                user_input = input("\n你: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n退出对话模式")
                break
            
            if not user_input:
                continue
            if user_input.lower() in ("q", "quit", "exit", "退出"):
                print("退出对话模式")
                break
            
            latest_risk_text = ""
            try:
                positions = load_positions()
                # 成交登记可能发生在对话期间；最新快照只随本轮发送并覆盖旧权重。
                try:
                    fresh_risk = calculate_portfolio_risk(positions)
                    if fresh_risk:
                        self._portfolio_risk_data = fresh_risk
                        latest_risk_text = (
                            "\n\n【最新持仓组合风险｜优先于归档旧权重】\n"
                            + format_portfolio_risk_report(fresh_risk)
                        )
                except Exception as risk_err:
                    print(f"刷新持仓风险失败: {risk_err}")
                live_evidence = self._build_live_evidence(
                    user_input, positions, conversation_context=chat_user_inputs[-2:]
                )
            except Exception as e:
                live_evidence = f"【本轮实时证据】刷新失败：{e}；涉及当前盘中状态时必须声明未验证。"

            # 原始问题保留在历史；证据只随本轮发送，避免旧快照在后续轮次被反复引用。
            outgoing_messages = messages + [{
                "role": "user",
                "content": f"{user_input}\n\n{live_evidence}{latest_risk_text}",
            }]

            print("\n策略官: ", end="", flush=True)
            try:
                reply = deepseek_chat(outgoing_messages, temperature=0.2, max_tokens=4096, stream=True)
                messages.append({"role": "user", "content": user_input})
                messages.append({"role": "assistant", "content": reply})
                chat_user_inputs.append(user_input)
            except Exception as e:
                print(f"\n对话出错: {e}")


if __name__ == "__main__":
    analyzer = KOLAnalyzer()
    
    try:
        result = analyzer.run_all_tasks()
    except KeyboardInterrupt:
        print("\n\n程序被用户中断")
        result = {
            "bili_advice": None,
            "wechat_advice": None,
            "weibo_advice": None,
            "merged_advice": None,
            "position_result": None,
            "match_result": None,
            "date": analyzer.current_date
        }
    except BaseException as e:
        print(f"\n任务执行异常: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        result = {
            "bili_advice": None,
            "wechat_advice": None,
            "weibo_advice": None,
            "merged_advice": None,
            "position_result": None,
            "match_result": None,
            "date": analyzer.current_date
        }
    
    if result:
        print("\n任务执行结果:")
        print(f"- B站投资建议: {'有' if result.get('bili_advice') else '无'}")
        print(f"- 微信投资建议: {'有' if result.get('wechat_advice') else '无'}")
        print(f"- 微博投资建议: {'有' if result.get('weibo_advice') else '无'}")
        print(f"- 综合投资建议: {'有' if result.get('merged_advice') else '无'}")
        print(f"- 持仓分析: {'有' if result.get('position_result') else '无'}")
        print(f"- 持仓匹配: {'有' if result.get('match_result') else '无'}")
        print(f"- 执行日期: {result.get('date', 'N/A')}")
        
        # 进入交互式对话模式
        analyzer.interactive_chat(result)
