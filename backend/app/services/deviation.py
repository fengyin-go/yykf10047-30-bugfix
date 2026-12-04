"""偏差记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

与废液交接单的联动：
- 自动生成的废液超期偏差带有「登记号」，偏差列表可按登记号精确查到唯一一条；
- 执行「偏差确认」时，把偏差台账中核对到的实际处置结果回写对应登记号的
  废液交接清单「处理结果」，两笔同类型废液按登记号各自独立，绝不共用结果；
- 已完成的历史废液交接单保留当时结果，回写不再覆盖。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.linkage import find_waste, now_text


class DeviationService(BaseModuleService):
    MODULE = "deviation"
    ENTITY = "偏差记录"
    OPERATION_TERM = "偏差确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "登记号", "偏差描述", "发现时间", "来源产生日期", "影响评估",
        "纠正措施", "处置结果", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["偏差描述", "发现时间", "影响评估"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"偏差确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _resolve_outcome(entry: dict, remark: str | None, result: str | None,
                         values: dict | None) -> str:
        """处置结果取值：显式 result → 动作 remark 回执 → 偏差行已填值 → 载荷 values。"""
        for candidate in (
            result,
            remark if remark is not None else None,
            entry.get("处置结果"),
            (values or {}).get("处置结果") or (values or {}).get("处理结果"),
        ):
            text = str(candidate or "").strip()
            if text:
                return text
        return ""

    def after_action(self, entry, action, remark=None, result=None, values=None):
        if action != "偏差确认" or entry.get("status") != "已确认":
            return

        outcome = self._resolve_outcome(entry, remark, result, values)
        if outcome:
            entry["处置结果"] = outcome

        reg_no = str(entry.get("登记号") or "").strip()
        if not reg_no:
            # 手工登记或历史种子偏差没有登记号，不参与废液回写。
            return

        waste = find_waste(reg_no)
        if waste is None:
            # 登记号在废液清单中找不到对应交接单：不猜测、不跨单写入。
            return

        # 回写废液交接清单；历史已完成记录按当时结果保留，不被台账后续改动覆盖。
        if waste.get("status") != "已确认" and outcome:
            waste["处理结果"] = outcome
        waste["偏差状态"] = "已确认"
        waste["处置回写时间"] = now_text()
