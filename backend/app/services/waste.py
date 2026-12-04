"""废液处理领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

业务规则（修复偏差丢失）：
- 废液交接单以「登记号」为唯一身份（如 W19、W20），重复提交/断线重提按原单恢复，
  保留原始发起时间，不产生重复登记与重复偏差；
- 产生日期超过 30 天的登记置为异常，并在同一写事务内自动生成**一条**按登记号
  关联的偏差，偏差携带来源产生日期，供早班在偏差列表按登记号核对；
- 「处理确认」是最终完成动作：关联偏差尚未在偏差台账确认时一律阻断，不能提前
  返回完成；同类型不同登记号的单据互不影响；
- 已完成的历史交接单重复确认时幂等返回，当时的处理结果保留不覆盖。
"""
from __future__ import annotations

from datetime import date

from app.services.base import BaseModuleService
from app.services.linkage import (
    DEVIATION_MODULE,
    find_deviations,
    now_text,
    overdue_days,
)
from app.store import store


class WasteService(BaseModuleService):
    MODULE = "waste"
    ENTITY = "废液处理"
    OPERATION_TERM = "处理确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "登记号", "废液类型", "产生日期", "处理方式", "处理结果",
        "负责人", "发起时间", "附注",
    ]
    REQUIRED_FIELDS = ["废液类型", "产生日期", "处理方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"处理确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values):
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        reg_no = str(values.get("登记号") or "").strip()
        rows = store.rows(self.MODULE)

        if reg_no:
            existing = next(
                (row for row in rows if str(row.get("登记号") or "").strip() == reg_no),
                None,
            )
            if existing is not None:
                # 同一交接单的重复提交（含登记回包被切断后的重新提交）：
                # 按原单恢复，返回原记录与原发起时间，不再追加登记/偏差。
                return existing, []

        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        if not str(entry.get("登记号") or "").strip():
            # 兼容不带登记号的旧调用：按主键补发一个交接单号。
            entry["登记号"] = f"W{entry['id']:03d}"
        if not str(entry.get("发起时间") or "").strip():
            entry["发起时间"] = now_text()
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    def after_create(self, entry):
        days = overdue_days(entry.get("产生日期"))
        # 日期缺失或无法核对、以及未超过 30 天的登记，都不自动生成偏差。
        if days is None or days <= 30:
            return

        entry["abnormal"] = True
        reg_no = str(entry.get("登记号") or "").strip()

        # 唯一性兜底：同一登记号已有偏差时只回挂关系，绝不再生成第二条。
        linked = find_deviations(reg_no)
        if linked:
            entry["偏差id"] = linked[0].get("id")
            return

        deviation_id = store.next_id(DEVIATION_MODULE)
        waste_type = entry.get("废液类型", "")
        produced = str(entry.get("产生日期") or "").strip()
        deviation = {
            "id": deviation_id,
            # 登记身份与来源日期：偏差列表按登记号即可定位，日期范围可核对。
            "登记号": reg_no,
            "来源模块": self.MODULE,
            "来源记录id": entry.get("id"),
            "来源产生日期": produced,
            "超期天数": days,
            "偏差描述": (
                f"废液交接单 {reg_no}（废液类型：{waste_type}）产生日期 {produced}，"
                f"已超过30天（{days}天）未处置"
            ),
            "发现时间": str(date.today()),
            "影响评估": "逾期未处置废液存在环境污染与合规风险",
            "纠正措施": "核对实际处置结果，在偏差台账确认后回写废液交接清单",
            "处置结果": str(entry.get("处理结果") or ""),
            "负责人": entry.get("负责人", ""),
            "附注": "废液登记超期自动生成，按登记号与废液交接单唯一关联",
            "status": "草稿",
            "pending": True,
            "abnormal": False,
        }
        # 与废液登记在同一写事务内落库（store 事务缓存会一并提交 deviation 模块）。
        store.insert_row(DEVIATION_MODULE, deviation)
        entry["偏差id"] = deviation_id

    def _confirmation_gate(self, entry) -> str | None:
        """处理确认前置核验：返回阻断消息；None 表示允许办理。"""
        reg_no = str(entry.get("登记号") or "").strip()
        linked = find_deviations(reg_no) if reg_no else []
        if not linked:
            # 历史登记（种子数据/未超期/无关联偏差）保持原有办理路径，兼容旧查询。
            return None

        unconfirmed = [row for row in linked if row.get("status") != "已确认"]
        if unconfirmed:
            dev = unconfirmed[0]
            return (
                f"交接单 {reg_no} 对应的唯一偏差（偏差#{dev.get('id')}，"
                f"当前状态「{dev.get('status')}」）尚未在偏差处置台账确认，"
                f"偏差尚未可办，处理确认不能提前完成；请先在偏差列表按登记号 "
                f"{reg_no} 核对并确认偏差、登记实际处置结果。"
            )
        return None

    def _run_action(self, entry_id, action, remark=None, result=None, values=None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "处理确认":
            blocked = self._confirmation_gate(entry)
            if blocked:
                # 业务阻断：返回 (None, message)，路由层映射为 ok=false，状态不变。
                return None, blocked
            if entry.get("status") == "已确认":
                # 重复点击或回包丢失后的重试：已完成记录按当时结果保留，幂等成功。
                reg_label = f"交接单 {entry.get('登记号')} " if entry.get("登记号") else "该记录 "
                return entry, f"{self.ENTITY}已{action}：{reg_label}此前已完成，历史处置结果保留"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        self.after_action(entry, action, remark=remark, result=result, values=values or {})
        return entry, f"{self.ENTITY}已{action}"

    def after_action(self, entry, action, remark=None, result=None, values=None):
        if action != "处理确认" or entry.get("status") != "已确认":
            return
        # 完成时再与偏差台账对齐一次：台账已有处置结果而清单为空时补写，
        # 保证再次进入处理确认时两边对得上；清单已有结果则以交接记录为准。
        reg_no = str(entry.get("登记号") or "").strip()
        confirmed = [
            row for row in find_deviations(reg_no) if row.get("status") == "已确认"
        ] if reg_no else []
        if not confirmed:
            return
        ledger_result = str(confirmed[0].get("处置结果") or "").strip()
        if ledger_result and not str(entry.get("处理结果") or "").strip():
            entry["处理结果"] = ledger_result
        entry["偏差状态"] = "已确认"
