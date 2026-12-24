"""飞书多维表格（Bitable）展示后台同步投影。

架构说明（面试可讲）：
资金与订单状态的主存储（Source of Truth）保留在本地/服务端 SQLite，依靠数据库事务与乐观锁保证强一致。
飞书多维表格作为“运营/客服后台展示层”，接收异步投影同步（CQRS 读写分离的轻量实践）。
这样即便飞书远端 API 限流或抖动，也不会阻塞核心退款事务或造成双写不一致。
"""
from __future__ import annotations

import logging
from typing import Any

import lark_oapi as lark
from lark_oapi.api.bitable.v1 import (
    AppTableRecord,
    Condition,
    CreateAppTableRecordRequest,
    FilterInfo,
    SearchAppTableRecordRequest,
    SearchAppTableRecordRequestBody,
    UpdateAppTableRecordRequest,
)

from refund_pilot.config import Settings
from refund_pilot.models import Order, Ticket

logger = logging.getLogger(__name__)


class BitableMirror:
    def __init__(self, settings: Settings):
        self.s = settings
        self.enabled = bool(
            settings.feishu_app_id
            and settings.feishu_app_secret
            and settings.feishu_bitable_app_token
            and settings.feishu_table_orders
            and settings.feishu_table_tickets
        )
        self.client: lark.Client | None = None
        self._record_cache: dict[str, str] = {}
        if self.enabled:
            self.client = (
                lark.Client.builder()
                .app_id(settings.feishu_app_id)
                .app_secret(settings.feishu_app_secret)
                .build()
            )
        elif settings.storage_backend == "bitable":
            logger.warning("STORAGE_BACKEND=bitable 但多维表格参数未配齐，仅使用本地 SQLite，不执行飞书表格同步。")

    @staticmethod
    def _extract_items(resp: Any) -> list[dict[str, Any]]:
        data = getattr(resp, "data", None)
        items = getattr(data, "items", None) if data else None
        return [i for i in (items or []) if getattr(i, "record_id", None)]

    def _find_record_id(self, table_id: str, field_name: str, value: str) -> str | None:
        cache_key = f"{table_id}:{field_name}:{value}"
        if cache_key in self._record_cache:
            return self._record_cache[cache_key]
        assert self.client is not None
        req = (
            SearchAppTableRecordRequest.builder()
            .app_token(self.s.feishu_bitable_app_token)
            .table_id(table_id)
            .page_size(20)
            .request_body(
                SearchAppTableRecordRequestBody.builder()
                .filter(
                    FilterInfo.builder()
                    .conjunction("and")
                    .conditions([
                        Condition.builder().field_name(field_name).operator("is").value([value]).build()
                    ])
                    .build()
                )
                .build()
            )
            .build()
        )
        resp = self.client.bitable.v1.app_table_record.search(req)
        if not resp.success():
            logger.warning("Bitable search failed: %s %s", resp.code, resp.msg)
            return None
        items = self._extract_items(resp)
        if items:
            rid = items[0].record_id
            self._record_cache[cache_key] = rid
            return rid
        return None

    def _upsert_record(self, table_id: str, key_field: str, key_value: str, fields: dict[str, Any]) -> bool:
        if not self.enabled or self.client is None:
            return False
        try:
            rid = self._find_record_id(table_id, key_field, key_value)
            token = self.s.feishu_bitable_app_token
            if rid:
                req = (
                    UpdateAppTableRecordRequest.builder()
                    .app_token(token).table_id(table_id).record_id(rid)
                    .request_body(AppTableRecord.builder().fields(fields).build())
                    .build()
                )
                resp = self.client.bitable.v1.app_table_record.update(req)
            else:
                req = (
                    CreateAppTableRecordRequest.builder()
                    .app_token(token).table_id(table_id)
                    .request_body(AppTableRecord.builder().fields(fields).build())
                    .build()
                )
                resp = self.client.bitable.v1.app_table_record.create(req)
                if resp.success() and resp.data and resp.data.record:
                    self._record_cache[f"{table_id}:{key_field}:{key_value}"] = resp.data.record.record_id
            if not resp.success():
                logger.warning("Bitable upsert failed: %s %s", resp.code, resp.msg)
                return False
            return True
        except Exception as e:  # 远端展示层异常绝不影响本地核心事务
            logger.warning("Bitable sync exception (ignored for core flow): %s", e)
            return False

    def sync_order(self, o: Order) -> bool:
        fields = {
            "订单号": o.order_id,
            "顾客姓名": o.customer_name,
            "商品名称": o.item_title,
            "实付金额": float(o.paid_amount),
            "订单状态": o.status.value,
            "已退金额": float(o.refund_amount),
            "含运费险": o.shipping_insurance,
        }
        return self._upsert_record(self.s.feishu_table_orders, "订单号", o.order_id, fields)

    def sync_ticket(self, t: Ticket) -> bool:
        status_map = {
            "PENDING_APPROVAL": "待审批",
            "APPROVED": "已批准待执行",
            "REJECTED": "已拒绝",
            "COMPLETED": "已退款",
            "AUTO_COMPLETED": "已自动退款",
            "FAILED": "失败",
        }
        fields = {
            "工单号": t.ticket_id,
            "订单号": t.order_id,
            "发起人": t.user_id,
            "退款金额": float(t.quote_amount),
            "工单状态": status_map.get(t.status, t.status),
            "审批人": t.approver_id or "系统自动",
            "处理结果": t.result_message,
        }
        return self._upsert_record(self.s.feishu_table_tickets, "工单号", t.ticket_id, fields)
