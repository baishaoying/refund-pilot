"""兼容脚本入口：等同于 `refund-pilot-feishu` 命令。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from refund_pilot.channels.runner import main

if __name__ == "__main__":
    main()
