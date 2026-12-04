# 废液超期登记 ↔ 偏差台账联动的验收回归测试（S11 修复）
import os
from datetime import date, timedelta

import pytest

from app.store import Store
import app.store as store_mod
import app.services.base as base_mod
import app.services.linkage as linkage_mod
import app.services.waste as waste_mod
from app.services import SERVICES


@pytest.fixture
def wb(monkeypatch, tmp_path):
    """每个用例使用全新的临时 SQLite 仓库，并把各模块持有的 store 引用切过去。"""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "workbench.sqlite3"))
    fresh = Store()
    monkeypatch.setattr(store_mod, "store", fresh)
    monkeypatch.setattr(base_mod, "store", fresh)
    monkeypatch.setattr(linkage_mod, "store", fresh)
    monkeypatch.setattr(waste_mod, "store", fresh)
    yield fresh


@pytest.fixture
def waste():
    return SERVICES["waste"]


@pytest.fixture
def deviation():
    return SERVICES["deviation"]


def old_date(days=40):
    return (date.today() - timedelta(days=days)).isoformat()


def register(waste, reg_no, *, wtype="含卤有机废液", produced=None, result="", owner="交接员"):
    entry, missing = waste.create_entry({
        "登记号": reg_no,
        "废液类型": wtype,
        "产生日期": produced or old_date(),
        "处理方式": "委托资质单位焚烧",
        "处理结果": result,
        "负责人": owner,
    })
    assert entry is not None, missing
    return entry


class TestWasteDeviationLink:
    def test_overdue_registration_creates_unique_linked_deviation(self, wb, waste, deviation):
        w19 = register(waste, "W19")
        assert w19["abnormal"] is True
        assert w19["登记号"] == "W19"
        assert w19["发起时间"]

        items, total = deviation.list_entries(filters={"登记号": "W19"})
        assert total == 1
        d1 = items[0]
        assert d1["登记号"] == "W19"
        assert d1["来源产生日期"] == w19["产生日期"]
        assert d1["来源模块"] == "waste"
        assert d1["来源记录id"] == w19["id"]
        assert d1["status"] == "草稿"

        kw, kw_total = deviation.list_entries(keyword="W19")
        assert kw_total == 1 and kw[0]["id"] == d1["id"]

    def test_same_type_second_registration_has_independent_deviation(self, wb, waste, deviation):
        w19 = register(waste, "W19", wtype="相同废液类型")
        w20 = register(waste, "W20", wtype="相同废液类型")
        d1 = deviation.list_entries(filters={"登记号": "W19"})[0][0]
        d2 = deviation.list_entries(filters={"登记号": "W20"})[0][0]
        assert d1["id"] != d2["id"]
        assert d1["来源记录id"] == w19["id"]
        assert d2["来源记录id"] == w20["id"]
        # 按登记号互查互不串单
        assert deviation.list_entries(filters={"登记号": "W19"})[1] == 1
        assert deviation.list_entries(filters={"登记号": "W20"})[1] == 1

    def test_confirm_other_deviation_cannot_pass_same_type_registration(
        self, wb, waste, deviation
    ):
        w19 = register(waste, "W19", wtype="同类型")
        w20 = register(waste, "W20", wtype="同类型")
        d1 = deviation.list_entries(filters={"登记号": "W19"})[0][0]

        # 偏差尚未确认时，两单的处理确认都必须被阻断
        r, msg = waste.run_action(w19["id"], "处理确认")
        assert r is None and "W19" in msg
        assert waste.get_entry(w19["id"])["status"] == "草稿"
        r, msg = waste.run_action(w20["id"], "处理确认")
        assert r is None and "W20" in msg
        assert waste.get_entry(w20["id"])["status"] == "草稿"

        # 只确认 W19 的偏差（带回执结果）
        outcome_w19 = "W19 焚烧回执 HF-19"
        d1_action, _ = deviation.run_action(d1["id"], "偏差确认", remark=outcome_w19)
        assert d1_action["status"] == "已确认"
        assert waste.get_entry(w19["id"])["处理结果"] == outcome_w19
        assert not waste.get_entry(w20["id"]).get("处理结果")

        # W19 的偏差不能替 W20 通过
        r, msg = waste.run_action(w20["id"], "处理确认")
        assert r is None and "W20" in msg
        assert waste.get_entry(w20["id"])["status"] == "草稿"

    def test_lost_response_resubmit_recovers_original_order_and_time(
        self, wb, waste, deviation
    ):
        w19 = register(waste, "W19")
        original_time = w19["发起时间"]
        original_id = w19["id"]

        # 模拟登记回包切断后重新提交原登记（同登记号同内容）
        retry, missing = waste.create_entry({
            "登记号": "W19",
            "废液类型": "含卤有机废液",
            "产生日期": old_date(),
            "处理方式": "委托资质单位焚烧",
            "负责人": "交接员",
        })
        assert not missing
        assert retry["id"] == original_id
        assert retry["发起时间"] == original_time

        assert len([r for r in wb.rows("waste") if r.get("登记号") == "W19"]) == 1
        assert len([d for d in wb.rows("deviation") if d.get("登记号") == "W19"]) == 1

    def test_full_happy_path_result_writeback_and_completion(self, wb, waste, deviation):
        w19 = register(waste, "W19")
        w20 = register(waste, "W20", wtype="另一类型")
        d1 = deviation.list_entries(filters={"登记号": "W19"})[0][0]
        d2 = deviation.list_entries(filters={"登记号": "W20"})[0][0]

        outcome19 = "W19 实际处置结果-回执A"
        outcome20 = "W20 实际处置结果-回执B"
        deviation.run_action(d1["id"], "偏差确认", remark=outcome19)
        deviation.run_action(d2["id"], "偏差确认", result=outcome20)

        r19, _ = waste.run_action(w19["id"], "处理确认")
        r20, _ = waste.run_action(w20["id"], "处理确认")
        assert r19["status"] == "已确认" and r20["status"] == "已确认"
        assert waste.get_entry(w19["id"])["处理结果"] == outcome19
        assert waste.get_entry(w20["id"])["处理结果"] == outcome20
        # 同类型隔离在完整流程后依然成立（本用例类型不同，再补同类型断言见上）
        assert outcome19 != outcome20
        assert waste.get_entry(w19["id"])["发起时间"] == w19["发起时间"]

        # 重复处理确认幂等，历史结果保留
        again, _ = waste.run_action(w19["id"], "处理确认")
        assert again is not None and again["status"] == "已确认"
        assert waste.get_entry(w19["id"])["处理结果"] == outcome19

    def test_historical_seed_records_remain_compatible(self, wb, waste, deviation):
        # 种子废液 id=3 为历史已确认记录，无登记号、无关联偏差
        seed = waste.get_entry(3)
        assert seed["status"] == "已确认"
        kept = seed["处理结果"]
        r, _ = waste.run_action(3, "处理确认")
        assert r is not None and r["status"] == "已确认"
        assert waste.get_entry(3)["处理结果"] == kept == "废液处理样例3"
        # 种子偏差仍可列表查询
        items, total = deviation.list_entries(page=1, size=200)
        assert total >= 3

    def test_fresh_non_overdue_registration_has_no_deviation_gate(self, wb, waste, deviation):
        fresh = register(waste, "W-FRESH", produced=date.today().isoformat())
        assert fresh["abnormal"] is False
        assert deviation.list_entries(filters={"登记号": "W-FRESH"})[1] == 0
        r, msg = waste.run_action(fresh["id"], "处理确认")
        assert r is not None and r["status"] == "已确认", msg

    def test_duplicate_registration_never_duplicates_deviation_under_replay(
        self, wb, waste, deviation
    ):
        register(waste, "W21")
        for _ in range(3):
            retry, _ = waste.create_entry({
                "登记号": "W21", "废液类型": "t", "产生日期": old_date(), "处理方式": "m",
            })
            assert retry["登记号"] == "W21"
        assert len(deviation.list_entries(filters={"登记号": "W21"})[0]) == 1
        assert len([w for w in wb.rows("waste") if w.get("登记号") == "W21"]) == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
