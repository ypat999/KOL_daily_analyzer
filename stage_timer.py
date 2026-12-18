# -*- coding: utf-8 -*-
"""兼容封装：阶段耗时统计的实现位于 quant 子模块 quant_lab.market.stage_timer。"""

import sys
from pathlib import Path

_QUANT_SRC = Path(__file__).resolve().parent / "quant" / "src"
if str(_QUANT_SRC) not in sys.path:
    sys.path.append(str(_QUANT_SRC))

import quant_lab.market.stage_timer as _impl
sys.modules[__name__] = _impl
