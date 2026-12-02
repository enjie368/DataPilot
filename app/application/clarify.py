'''意图澄清：问题缺关键槽位时先反问一句，不要硬编一条 SQL。'''

from __future__ import annotations

from typing import Any

METRIC_WORDS = (
    "成交额", "销售额", "gmv", "订单", "单量", "销量", "件数", "客单价", "单价",
    "退款", "退货", "买家", "用户", "人数", "新客", "老客", "转化", "毛利", "利润",
    "收入", "成本", "优惠", "折扣", "占比", "多少", "几","营业额", "流水"
)
FOLLOW_UP_WORDS = ("再", "继续", "接着", "刚才", "上面", "换个", "拆","呢")

ASK_METRIC = "你想看哪个指标？例如成交额、订单数、销量、退款率。"
ASK_CONTEXT = "你想接着哪个问题往下拆？我这边没有上一轮的记录。"


def missing_slots(question: str, has_history: bool = False) -> tuple[str, ...]:
    '''抽出缺的槽位：没上下文却像追问，或通篇没有可度量的指标。'''

    text = (question or "").strip().lower()
    follow_up = any(word in text for word in FOLLOW_UP_WORDS)
    if follow_up and not has_history:
        return ("context",)
    if follow_up:
        return ()
    if not any(word in text for word in METRIC_WORDS):
        return ("metric",)
    return ()


def ask_for(slots: tuple[str, ...]) -> dict[str, Any]:
    '''把缺的槽位翻成一句反问，缺上下文优先。'''

    question = ASK_CONTEXT if "context" in slots else ASK_METRIC
    return {"slots": list(slots), "question": question}
