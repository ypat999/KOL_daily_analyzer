# -*- coding: utf-8 -*-
"""兼容封装：资金面分析的实现位于 quant 子模块 quant_lab.market.fund_flow_analysis。"""

import sys
from pathlib import Path

_QUANT_SRC = Path(__file__).resolve().parent / "quant" / "src"
if str(_QUANT_SRC) not in sys.path:
    sys.path.append(str(_QUANT_SRC))

if __name__ == "__main__":
    from position_manager import load_positions
    from quant_lab.market.fund_flow_analysis import run_fund_flow_analysis
    print(run_fund_flow_analysis(load_positions()))
else:
    import quant_lab.market.fund_flow_analysis as _impl
    sys.modules[__name__] = _impl
