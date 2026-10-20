"""astock — 云端自包含 shim。

真身与本文件同目录：lib/_astock_impl.py（由 a-stock-data 生成）。
云端不依赖任何 Windows 盘符绝对路径，导入即用。

    import os; os.environ["NO_PROXY"] = "*"
    from astock import *          # 全量导出，真实签名
"""

import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REAL = os.environ.get("ASTOCK_MODULE", os.path.join(_HERE, "_astock_impl.py"))

os.environ.setdefault("NO_PROXY", "*")

if not os.path.exists(_REAL):
    raise ImportError(f"astock: 实现模块不存在: {_REAL}")

_spec = importlib.util.spec_from_file_location("_astock_generated", _REAL)
_impl = importlib.util.module_from_spec(_spec)
sys.modules["_astock_generated"] = _impl
_spec.loader.exec_module(_impl)

__all__ = list(getattr(_impl, "__all__", []))
globals().update({name: getattr(_impl, name) for name in __all__})
