"""兼容脚本入口：等同于 `refund-pilot` 命令（推荐 `pip install -e .` 后直接运行 refund-pilot）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from refund_pilot.cli import main

if __name__ == "__main__":
    main()
