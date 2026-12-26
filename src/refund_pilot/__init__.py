"""RefundPilot — 基于 LangGraph HITL 与 FastMCP 的售后审批数字员工。"""
from importlib.metadata import PackageNotFoundError, version

__all__ = ["__version__"]

try:
    __version__ = version("refund-pilot")
except PackageNotFoundError:  # 未经 pip install、直接从源码目录导入时的兜底
    __version__ = "0.4.0"
