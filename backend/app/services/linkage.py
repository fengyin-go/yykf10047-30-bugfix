"""废液交接单（waste）与偏差台账（deviation）的身份关联。

两条记录一律以「登记号」（交接单号，如 W19）作为唯一关联键；
废液类型相同也不允许共用处置结果——所有回写与核验都按登记号精确定位。
"""
from __future__ import annotations

from datetime import date, datetime

from app.store import store

WASTE_MODULE = "waste"
DEVIATION_MODULE = "deviation"
REG_FIELD = "登记号"


def norm_reg(value: object) -> str:
    return str(value or "").strip()


def now_text() -> str:
    """本地发起/回写时间，字符串形式便于列表展示与跨请求回查。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_source_date(raw: object) -> date | None:
    """解析登记产生日期；支持 YYYY-MM-DD、YYYY/MM/DD、YYYY.MM.DD 及带时间的 ISO 串。"""
    text = norm_reg(raw)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def overdue_days(produced_raw: object) -> int | None:
    """返回产生日期距今天的天数；日期无法解析时返回 None（不臆断逾期）。"""
    produced = parse_source_date(produced_raw)
    if produced is None:
        return None
    return (date.today() - produced).days


def find_waste(reg_no: object) -> dict | None:
    reg = norm_reg(reg_no)
    if not reg:
        return None
    return next(
        (row for row in store.rows(WASTE_MODULE) if norm_reg(row.get(REG_FIELD)) == reg),
        None,
    )


def find_deviations(reg_no: object) -> list[dict]:
    reg = norm_reg(reg_no)
    if not reg:
        return []
    return [
        row for row in store.rows(DEVIATION_MODULE)
        if norm_reg(row.get(REG_FIELD)) == reg
    ]


def unique_deviation(reg_no: object) -> dict | None:
    """与登记号对应的唯一偏差；数据异常出现多条时取最早一条供核验。"""
    linked = find_deviations(reg_no)
    if not linked:
        return None
    return min(linked, key=lambda row: int(row.get("id", 0)))
