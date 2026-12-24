"""批量生成模拟订单数据（默认 200 条），并可选择同步到飞书多维表格。

用法：
    python scripts/seed_orders.py --count 200 --reset
    python scripts/seed_orders.py --count 200 --sync-bitable
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from refund_pilot.config import get_settings
from refund_pilot.models import Order, OrderStatus
from refund_pilot.repository.feishu_bitable import BitableMirror
from refund_pilot.repository.sqlite_repo import (
    SQLiteRepository,
    seed_builtin_demo_orders,
)


def generate_random_orders(n: int, start_id: int = 200001, seed: int = 42) -> list[Order]:
    rng = random.Random(seed)
    catalog = [
        ("digital", "SoundPods 蓝牙耳机", (99, 299)),
        ("digital", "StudioPro 降噪耳机", (499, 1599)),
        ("digital", "机械键盘", (199, 699)),
        ("digital", "智能手表", (599, 1999)),
        ("appliance", "便携榨汁机", (129, 399)),
        ("appliance", "桌面加湿器", (99, 299)),
        ("general", "纯棉T恤", (59, 199)),
        ("general", "保温杯", (49, 199)),
        ("general", "北欧台灯", (129, 299)),
        ("general", "不粘锅", (159, 499)),
    ]
    surnames = "林王张李赵刘陈杨黄周吴徐孙马朱胡郭何"
    orders: list[Order] = []
    for i in range(n):
        cat, title, price_range = rng.choice(catalog)
        unit_price = float(rng.randint(price_range[0], price_range[1]))
        status = rng.choices(
            [OrderStatus.COMPLETED, OrderStatus.SHIPPED, OrderStatus.PAID, OrderStatus.REFUNDED],
            weights=[80, 10, 6, 4],
        )[0]
        signed_days = rng.randint(0, 40) if status in (OrderStatus.COMPLETED, OrderStatus.REFUNDED) else -1
        activated = cat == "digital" and rng.random() < 0.7 and signed_days >= 0
        has_ins = rng.random() < 0.45
        ship_fee = 0.0 if rng.random() < 0.7 else float(rng.choice([6, 8, 10]))
        refund_amt = unit_price if status == OrderStatus.REFUNDED else 0.0
        orders.append(Order(
            order_id=f"ORD{start_id + i}",
            customer_id=f"U{rng.randint(1, 60):03d}",
            customer_name=rng.choice(surnames) + rng.choice(["伟", "芳", "娜", "敏", "静", "强", "磊", "洋", "艳", "杰"]),
            item_title=title, category=cat, unit_price=unit_price, paid_amount=unit_price,
            shipping_fee_paid=ship_fee, shipping_insurance=has_ins, status=status,
            signed_days_ago=signed_days, activated=activated,
            logistics_status="售后退款已完成" if status == OrderStatus.REFUNDED else ("已签收" if signed_days >= 0 else "运输中"),
            refund_amount=refund_amt,
        ))
    return orders


def main() -> None:
    parser = argparse.ArgumentParser(description="生成售后演示订单")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--reset", action="store_true", help="清空并重建数据库，重新生成基础 12 笔 + 随机订单")
    parser.add_argument("--sync-bitable", action="store_true", help="同步写入飞书多维表格")
    args = parser.parse_args()

    s = get_settings()
    s.ensure_dirs()
    db_file = Path(s.sqlite_path)
    if args.reset:
        for f in (db_file, Path(str(db_file) + "-wal"), Path(str(db_file) + "-shm")):
            if f.exists():
                f.unlink()
    repo = SQLiteRepository(db_file)
    base = seed_builtin_demo_orders(repo)
    extra = generate_random_orders(max(0, args.count - len(base)))
    for o in extra:
        repo.upsert_order(o)
    all_orders = base + extra
    print(f"已生成 {len(all_orders)} 笔订单至 SQLite：{db_file}")

    if args.sync_bitable:
        mirror = BitableMirror(s)
        if not mirror.enabled:
            print("未配齐飞书多维表格参数（FEISHU_BITABLE_APP_TOKEN / FEISHU_TABLE_ORDERS / FEISHU_TABLE_TICKETS），跳过同步。")
            return
        ok = sum(1 for o in all_orders if mirror.sync_order(o))
        print(f"成功同步 {ok}/{len(all_orders)} 笔订单到飞书多维表格。")


if __name__ == "__main__":
    main()
