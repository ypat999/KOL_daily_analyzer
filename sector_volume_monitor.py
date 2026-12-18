# -*- coding: utf-8 -*-
"""兼容封装：板块放量监控的实现位于 quant 子模块 quant_lab.market.sector_volume_monitor。"""

import sys
from pathlib import Path

_QUANT_SRC = Path(__file__).resolve().parent / "quant" / "src"
if str(_QUANT_SRC) not in sys.path:
    sys.path.append(str(_QUANT_SRC))

if __name__ == "__main__":
    from quant_lab.market.sector_volume_monitor import run_sector_volume_analysis
    report = run_sector_volume_analysis()
    if report:
        print(report)
else:
    import quant_lab.market.sector_volume_monitor as _impl
    sys.modules[__name__] = _impl
