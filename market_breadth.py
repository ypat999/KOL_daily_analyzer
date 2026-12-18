# -*- coding: utf-8 -*-
"""兼容封装：市场宽度分析的实现位于 quant 子模块 quant_lab.market.market_breadth。"""

import sys
from pathlib import Path

_QUANT_SRC = Path(__file__).resolve().parent / "quant" / "src"
if str(_QUANT_SRC) not in sys.path:
    sys.path.append(str(_QUANT_SRC))

if __name__ == "__main__":
    from quant_lab.market.market_breadth import run_market_breadth_analysis
    print(run_market_breadth_analysis())
else:
    import quant_lab.market.market_breadth as _impl
    sys.modules[__name__] = _impl
