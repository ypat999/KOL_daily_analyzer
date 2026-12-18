# -*- coding: utf-8 -*-
"""兼容封装：本地K线缓存的实现位于 quant 子模块 quant_lab.market.index_kline。"""

import sys
from pathlib import Path

_QUANT_SRC = Path(__file__).resolve().parent / "quant" / "src"
if str(_QUANT_SRC) not in sys.path:
    sys.path.append(str(_QUANT_SRC))

import quant_lab.market.index_kline as _impl
sys.modules[__name__] = _impl
