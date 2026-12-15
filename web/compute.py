"""Web 版 ABS 定价计算核心：复用既有 abs/ 引擎与 run_case 的情景逻辑。

这里不重写任何算法——所有现金流、瀑布、触发、守恒校验都调用仓库里那套
已被 101 项测试钉死的实现。Web 层只做三件事：
    1. 把前端 JSON 参数还原成 Pool / Tranche / TriggerTerms
    2. 调 run_scenario 跑三情景 + min_subordination 反解厚度
    3. 把结果压成前端能画的紧凑 JSON

口径与 scripts/run_case.py 完全一致；任何差异都是 Web 层的 bug，不是新口径。
"""

import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, ROOT)
sys.path.insert(0, SCRIPTS)

from abs import Pool, build_schedule, Tranche, run_waterfall, solve_coupons  # noqa: E402
from abs.vintage import from_dict as vintage_from_dict  # noqa: E402
from abs.trigger import TriggerTerms  # noqa: E402
from abs.cashflow import summarize_pool  # noqa: E402
from abs.structure import min_subordination  # noqa: E402
from run_case import run_scenario, check_conservation, pct  # noqa: E402

CASES = {
    "dingyou": os.path.join(ROOT, "cases", "dingyou_2025_3.json"),
    "gouhua": os.path.join(ROOT, "cases", "gouhua_2025_2.json"),
}

BASE_SCENARIOS = [
    {"id": "base", "label": "基准情景", "co_mult": 1.0, "mrr_mult": 1.0,
     "recovery_mult": 1.0, "yield_mult": 1.0, "ramp_months": 0, "coupon_bps": 0.0},
    {"id": "a_plus", "label": "A+sf 压力", "co_mult": 3.3, "mrr_mult": 0.72,
     "recovery_mult": 1.0, "yield_mult": 0.7697, "ramp_months": 6,
     "coupon_bps": 0.005, "reinvest_mult": 0.77},
    {"id": "aaa", "label": "AAAsf 压力", "co_mult": 5.5, "mrr_mult": 0.5,
     "recovery_mult": 1.0, "yield_mult": 0.7445, "ramp_months": 4,
     "coupon_bps": 0.005, "reinvest_mult": 0.55},
]


def load_preset(key):
    with open(CASES[key], encoding="utf-8") as f:
        return json.load(f)


def presets():
    out = []
    for key in CASES:
        c = load_preset(key)
        out.append({
            "key": key,
            "name": c["case_name"],
            "pool": c["pool"],
            "tranches": c["tranches"],
            "structure": c.get("structure", {}),
            "triggers": c.get("triggers", {}),
            "vintage": c.get("vintage", {}),
            "scenarios": c.get("scenarios", BASE_SCENARIOS),
            "disclosed": c.get("disclosed", {}),
        })
    return out


def compute(payload):
    """payload = {"pool": {...}, "tranches": [...], "structure": {...},
                  "triggers": {...}, "vintage": {...}, "scenarios": [...]}
    返回紧凑 JSON；不写文件、不改磁盘。"""
    pool = Pool.from_dict(payload["pool"])
    tranches = [Tranche.from_dict(t) for t in payload["tranches"]]
    structure = payload.get("structure") or {}
    terms = TriggerTerms.from_dict(payload.get("triggers") or {})
    vintage = vintage_from_dict(payload.get("vintage"))
    scenarios = payload.get("scenarios") or BASE_SCENARIOS

    results, summaries = [], []
    for sc in scenarios:
        r = run_scenario(pool, tranches, structure, sc, vintage, terms)
        ok, gap = check_conservation(r[0], r[1])
        results.append(r)
        summaries.append(summarize_pool(r[0], pool))

    # 厚度反解与 run_case.py 一致：每个候选厚度重跑完整压力情景（重算证券利息、
    # 持续购买资金与压力票面），保留原分层占比之和以维持超额抵押。
    # 早期版本只用固定现金流重跑瀑布，反解值代回完整模型后优先档仍会受损。
    from abs.structure import _build as _rebuild_tranches
    sev = results[-1]
    sev_sc = scenarios[-1]
    total_share = sum(t.share for t in tranches)

    def _eval_sub(s):
        tr_s = _rebuild_tranches(tranches, s, total_share)
        return run_scenario(pool, tr_s, structure, sev_sc, vintage, terms)[1]

    min_sub, trace = min_subordination(
        sev[0], pool.balance, tranches,
        structure.get("pay_mode", "sequential"),
        structure.get("trigger_cdr", 0.06), terms=terms,
        evaluator=_eval_sub)
    # 与 run_case.py 一致：对外展示值向上取整到 0.01pp，避免两位小数
    # 向下截断后拿展示值代回仍出现优先档损失。
    if min_sub is not None:
        min_sub = math.ceil(min_sub * 10000) / 10000

    sub_share = tranches[-1].share
    base_loss = summaries[0]["净损失率"]
    sev_loss = summaries[-1]["净损失率"]

    scen_out = []
    for sc, r, s in zip(scenarios, results, summaries):
        metrics = r[2]
        scen_out.append({
            "id": sc.get("id", ""),
            "label": sc.get("label", ""),
            "note": sc.get("note", ""),
            "net_loss_rate": round(s["净损失率"], 6),
            "net_loss_yi": round(s.get("净损失(亿元)", 0.0), 4),
            "recovery_yi": round(s.get("累计回收本金(亿元)", 0.0), 4),
            "purchase_yi": round(s.get("累计持续购买(亿元)", 0.0), 4),
            "leverage": round(s.get("累计放款倍数", 0.0), 4),
            "months": s.get("存续月数", 0),
            "conservation_ok": r[0] and bool(ok),
            "tranches": [
                {"name": m["档位"], "share": round(m["占比"], 6),
                 "coupon": round(m["票面利率"], 6) if m.get("票面利率") is not None else None,
                 # 受损判定优先看本金损失率与欠息金额，不能只看实现收益率：
                 # 次级本金 100% 损失时 IRR 可能落在求解区间之外（None），旧逻辑会把它误判成「未受损」并显示横线。
                 "realized": round(m["实现收益率"], 6) if m.get("实现收益率") is not None else None,
                 "loss_rate": round(m.get("本金损失率", 0.0), 6),
                 "unpaid_interest_wan": round(m.get("未付利息(万元)", 0.0), 2),
                 "impaired": bool(m.get("本金损失率", 0.0) > 1e-9
                                  or m.get("未付利息(万元)", 0.0) > 1e-6),
                 "wal": round(m["加权平均期限(年)"], 4) if m.get("加权平均期限(年)") is not None else None}
                for m in metrics
            ],
            # 现金流曲线：每季取样，前端画两条线
            "curve": [
                {"m": row["month"],
                 "bal": round(row.get("bal_end", 0) / 1e8, 4),
                 "collection": round(row.get("total_collection", 0) / 1e8, 4)}
                for row in r[0][::3]
            ],
        })
    # 守恒状态取最后一个情景的（每个情景都单独校验，见 check_conservation）
    for sc, r in zip(scenarios, results):
        o, g = check_conservation(r[0], r[1])
        for item in scen_out:
            if item["id"] == sc.get("id", ""):
                item["conservation_ok"] = o
                item["conservation_gap"] = round(g, 2)

    return {
        "case": payload.get("case_name", "自定义案例"),
        "min_sub": round(min_sub, 6) if min_sub is not None else None,
        "sub_share": round(sub_share, 6),
        "gap_pp": round((sub_share - min_sub) * 100, 2) if min_sub is not None else None,
        "cover_sev": round(sub_share / sev_loss, 4) if sev_loss else None,
        "cover_base": round(sub_share / base_loss, 4) if base_loss else None,
        "sev_loss": round(sev_loss, 6),
        "base_loss": round(base_loss, 6),
        "search_steps": len(trace),
        "n_scenarios": len(scen_out),
        "scenarios": scen_out,
        "min_sub_txt": pct(min_sub, 2) if min_sub is not None else "超出上限",
    }


if __name__ == "__main__":
    print(json.dumps(presets()[0]["name"], ensure_ascii=False))
    out = compute(presets()[0])
    print(json.dumps({k: out[k] for k in
                      ("min_sub_txt", "sub_share", "cover_base", "cover_sev",
                       "conservation_ok")}, ensure_ascii=False))
