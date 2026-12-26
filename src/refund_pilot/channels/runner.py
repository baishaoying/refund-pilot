"""飞书机器人启动入口（对应 `refund-pilot-feishu` 命令）。"""
from __future__ import annotations

import argparse
import asyncio
import logging
import threading

from refund_pilot.agent.service import AgentService
from refund_pilot.channels.feishu import FeishuChannel
from refund_pilot.config import get_settings


async def _serve(mock_llm: bool) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("jieba").setLevel(logging.WARNING)

    settings = get_settings()
    print("=" * 64)
    print("RefundPilot 飞书售后机器人启动中...")
    print("重要提示：如果飞书后台还没保存“长连接接收事件/回调”，请保持本程序运行，")
    print("等到下方打印出 connected to wss://... 后，再去飞书开发者后台保存订阅方式！")
    print("提示：顾客首次对话可发送「绑定 U001」绑定演示顾客身份（未绑定账号无法退款）。")
    print("=" * 64)

    svc = AgentService(settings=settings, use_mock_llm=mock_llm)
    await svc.start()
    channel = FeishuChannel(settings, svc)
    try:
        # lark ws 客户端内部绑定模块级独立 loop，放在专属守护线程运行，与主 loop 互不干扰；
        # Agent 业务调用统一在 channel 专属的后台 loop 中执行（单一 loop，避免跨 loop 锁竞争）。
        t = threading.Thread(target=channel.start, name="feishu-ws", daemon=True)
        t.start()
        while True:
            await asyncio.sleep(3600)
    finally:
        # 先停飞书后台业务 loop，再关闭 MCP 与 Checkpointer，确保停机顺序干净
        channel.close()
        await svc.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="RefundPilot 飞书售后审批机器人")
    parser.add_argument("--mock-llm", action="store_true", help="使用离线脚本模型（无需模型 Key 即可测试飞书收发与审批卡片）")
    args = parser.parse_args()
    try:
        asyncio.run(_serve(args.mock_llm))
    except KeyboardInterrupt:
        print("\n飞书服务已停止。")


if __name__ == "__main__":
    main()
