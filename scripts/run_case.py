"""跑案例：反解票面 → 三情景 → 守恒校验 → 厚度反解 → 输出 CSV 与 Markdown 报告。

用法：
    python scripts/run_case.py                      # 跑单个案例
    python scripts/run_case.py --case cases/gouhua_2025_2.json
    python scripts/run_case.py --all                # 跑 cases/ 下全部案例并输出横向对比
"""

import argparse
import csv
import glob
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from abs import Pool, build_schedule, Tranche, run_waterfall, solve_coupons, tranche_metrics, irr
from abs.vintage import VintageCurve, from_dict as vintage_from_dict
from abs.trigger import TriggerTerms
from abs.cashflow import summarize_pool
from abs.structure import min_subordination

PARAM_LABELS = [
    ("balance", "资产池本金余额", "亿元", 1e8),
    ("annual_yield", "收益率（加权平均贷款利率）", "%", 0.01),
    ("monthly_repayment_rate", "月还款率", "%", 0.01),
    ("charge_off_rate", "核销率（累计终身口径）", "%", 0.01),
    ("reinvest_rate", "购买率", "%", 0.01),
    ("recovery_rate", "核销后回收率", "%", 0.01),
    ("recovery_lag_months", "回收滞后", "月", 1),
    ("recovery_distribution", "回收时间分布", "—", 1),
    ("servicing_fee_rate", "综合费率（含受托/保管等）", "%", 0.01),
    ("revolving_months", "循环购买期", "月", 1),
    ("amort_months", "摊还期上限", "月", 1),
]


def pct(x, nd=2):
    return "—" if x is None else f"{x * 100:.{nd}f}%"


def thickness_gap_sentence(min_sub, share, sev_metrics=None, tranches=None):
    """按「实际厚度 − 反解下限」的正负自动选择结论文案。

    数字会随口径修正而变化，文案如果写死就会在反超后变成事实错误，
    因此把方向判断集中到这里，并用 tests/test_report_consistency.py 钉死。
    """
    if min_sub is None:
        return ""
    gap_pp = (share - min_sub) * 100
    # 损失描述从情景指标动态生成，不写死"次级损失 0%"这类会被模型推翻的文案。
    loss_note = ""
    if sev_metrics is not None and tranches is not None:
        parts = []
        for i, t in enumerate(tranches):
            loss = sev_metrics[i]["本金损失率"]
            if loss > 1e-9:
                parts.append("{}{:.2f}%".format(t.name, loss * 100))
        if parts:
            loss_note = ("在本模型设定的极端压力情景下，各档本金损失为 {}，"
                         "说明超额利差的信用支持存在边界。").format("、".join(parts))
        else:
            loss_note = "在本模型设定的极端压力情景下，各档本金均足额偿付。"

    if gap_pp >= 0:
        return ("反解下限 {} 与实际厚度 {} 的差额为 +{:.1f} 个百分点，"
                "说明市场厚度比「不违约下限」更保守，多出的部分用于抵御模型误差与参数漂移。"
                "{}上述结果属模型压力试算，不据此判断真实证券是否违约。").format(
                    pct(min_sub), pct(share, 1), gap_pp, loss_note)
    return ("反解下限 {} 高于实际厚度 {}，差额为 {:.1f} 个百分点。"
            "**实际厚度低于不违约下限，说明结构不足以只靠次级厚度覆盖极端损失，"
            "超额利差是第二道防线**。{}这是量化出的核心 GAP，不能解读为「市场更保守」；"
            "上述结果属模型压力试算，不据此判断真实证券是否违约。").format(
                pct(min_sub), pct(share, 1), gap_pp, loss_note)


def run_scenario(pool, tranches, structure, sc, vintage=None, terms=None,
                 stop_revolving=True):
    """跑一个情景，返回 (月度明细, 瀑布结果, 各档指标)。

    加速清偿在循环购买结构里的实质后果是「停止持续购买、提前进入摊还期」
    （鼎柚说明书「持续购买终止日」定义第 (b) 项即"加速清偿事件发生之日"）。
    因此做法是两遍：

      第一遍 全额循环，判定触发时点 m。这是**唯一有效**的触发记录——加速清偿
             一旦发生不可逆，不能因为截断循环期后损失轨迹变慢、阈值暂时不破，
             就把发生日改判到更晚的月份。
      第二遍 循环期截断到 m−1 个月重跑（触发当月即不再持续购买），并把 m 时点
             的触发事件原样带入结果。

    第二遍里同一个条件不再重复记录（pre_fired），但优先档欠付利息、本金逾期这类
    条件仍会在新轨迹上独立判定，因为它们可能是加速清偿之后新出现的后果。
    """
    pay_mode = structure.get("pay_mode", "sequential")
    trigger_cdr = structure.get("trigger_cdr", 0.06)

    kw = dict(co_mult=sc.get("co_mult", 1.0), mrr_mult=sc.get("mrr_mult", 1.0),
              recovery_mult=sc.get("recovery_mult", 1.0),
              yield_mult=sc.get("yield_mult", 1.0), vintage=vintage,
              ramp_months=int(sc.get("ramp_months", 0)))

    # 购买率加压：评级机构对购买率施加折损率（立即生效，无过渡）
    pool_s = pool
    if sc.get("reinvest_mult") is not None:
        from dataclasses import replace as _replace
        pool_s = _replace(pool, reinvest_rate=pool.reinvest_rate * float(sc["reinvest_mult"]))

    # 发行利率加压：压力情景下优先档票面 +bps（联合资信图表19：+50bps）
    tr_s = tranches
    bps = float(sc.get("coupon_bps", 0.0))
    if bps:
        from dataclasses import replace as _replace
        tr_s = [_replace(t, coupon=t.coupon + bps) if t.mode != "residual" else t
                for t in tranches]

    # 证券利息成本：算「收入分账户剩余」时要先扣掉它。
    # face_i = share_i × 资产池余额，故 Σ(coupon_i × share_i) 就是按资产池计的
    # 年化证券利息率，与资产池规模无关，可以直接作为池参数传下去。
    # 现金流引擎按**初始**资产池余额计提（循环期证券未偿本金不分摊、恒等于初始
    # 发行规模），与瀑布按「各档未偿本金 × 票面」算出的应付利息精确相等；
    # 按当期资产池余额 live 近似会在队列摊还后误报优先档利息欠付（第 7 周 P0-D）。
    from dataclasses import replace as _replace2
    sec_cost = sum(t.coupon * t.share for t in tr_s if t.mode != "residual")
    # 次级期间收益（第 8 周 P1-4）：占比与收益率从 residual 分层注入；不足额是否
    # 顺延是交易条款，由 structure.sub_income_carry 配置（鼎柚 True、够花 False）。
    residual = [t for t in tr_s if t.mode == "residual"]
    pool_s = _replace2(
        pool_s, security_cost_rate=sec_cost,
        sub_share=residual[-1].share if residual else 0.0,
        sub_income_rate=residual[-1].income_rate if residual else 0.0,
        sub_income_carry=bool(structure.get("sub_income_carry", False)))

    rows = build_schedule(pool_s, **kw)
    result = run_waterfall(rows, pool_s.balance, tr_s, pay_mode, trigger_cdr, terms)
    cap = None

    if stop_revolving and terms is not None:
        auto = [e for e in result.trigger_events if e.kind == "accel"]
        if auto:
            m = min(e.month for e in auto)
            cap = max(m - 1, 0)
            if cap < pool_s.revolving_months:
                rows2 = build_schedule(pool_s, revolving_cap=cap, **kw)
                # pre_fired 只抑制事件重复记录；加速清偿的「执行状态」必须单独
                # 传进去，否则第二遍 accel_month 全程为 0，触发后仍向次级支付
                # 期间收益（发行说明书要求加速后剩余资金转入本金账户）。
                # pre_fired 只取「时点不超过触发月」的条件：第一遍未截断轨迹上
                # 触发月之后才出现的加速清偿事件（如第 14 月优先档本金逾期）在
                # 第二遍已属另一条轨迹，若一并屏蔽，既不会被 first_keep 保留，
                # 也不会在第二遍重新判定，事件表就会漏记。
                res2 = run_waterfall(rows2, pool_s.balance, tr_s, pay_mode,
                                     trigger_cdr, terms,
                                     pre_fired={e.code for e in auto if e.month <= m},
                                     accel_from_month=m)
                # 第一遍是「未截断循环期」的反事实轨迹，其上的欠息/本金逾期事件
                # 在截断重算后不再成立。早期版本把两遍事件全部合并，导致出现
                # 「模型第 19 月结束却记录第 21 月欠息」这类矛盾。
                # 这里只保留第一遍中真正引发提前终止、且时点不超过触发月的 accel
                # 事件作为触发原因，其余一律以第二遍（实际轨迹）的判定为准；
                # 并统一裁掉超出最终存续期的事件。
                first_keep = [e for e in result.trigger_events
                              if e.kind == "accel" and e.month <= m]
                merged = first_keep + list(res2.trigger_events)
                final_month = max((r["month"] for r in rows2), default=m)
                merged = [e for e in merged if e.month <= final_month]
                seen = set()
                dedup = []
                for e in sorted(merged, key=lambda x: (x.month, x.code)):
                    key = (e.month, e.code)
                    if key not in seen:
                        seen.add(key)
                        dedup.append(e)
                res2.trigger_events = dedup
                res2.accel_month = m
                rows, result = rows2, res2
            else:
                cap = None   # 触发发生在摊还期，循环期无需截断

    result.revolving_cap = cap
    result.tranches_used = tr_s
    return rows, result, [tranche_metrics(result, t) for t in tr_s]


def check_conservation(rows, result):
    """三条守恒恒等式 + 1 元绝对容差（第 9 周 P2-1）。

    三条逐月恒等式（principal / available、循环期 / 摊还期都成立）：
        本金账户：P[t-1] + G[t] + R[t] + T[t] = U[t] + B[t] + D[t] + P[t]
        收入账户：C[t] = I[t] + U[t] - T[t] + D[t]      （等价于 waterfall_cash + D）
        全期瀑布：ΣC = Σfee + Σtax + Σ各档实付 + excess_servicing + 期末未分配现金

    其中 P=prin_acct（月末）、G=gross_principal、R=recovery、T=income_transfer、
    U=prin_topup、B=purchase、D=principal（分配给证券的本金，不是 distribute_principal
    那个布尔开关）、C=total_collection、I=interest。

    注意：旧实现只检查最后一式，且用 1e-4 的相对容差。相对容差在 16 亿量级上
    允许 16 万残差，足以掩盖 P0-D 那类「等式两边同时漏记」的错误——两条子账
    恒等式必须单独查，且容差收紧到 1 元绝对。

    返回 (ok, gap)，gap 为主式（全期瀑布）残差，供现有调用点显示。
    """
    TOL = 1.0  # 元，绝对容差

    # 1) 本金账户恒等式（逐月）
    prev = 0.0
    acct_gap = 0.0
    for r in rows:
        lhs = (prev + r["gross_principal"] + r["recovery"]
               + r["income_transfer"])
        rhs = (r["prin_topup"] + r["purchase"] + r["principal"]
               + r["prin_acct"])
        acct_gap = max(acct_gap, abs(lhs - rhs))
        prev = r["prin_acct"]

    # 2) 收入账户恒等式（逐月）
    income_gap = 0.0
    for r in rows:
        lhs = r["total_collection"]
        rhs = (r["interest"] + r["prin_topup"]
               - r["income_transfer"] + r["principal"])
        income_gap = max(income_gap, abs(lhs - rhs))

    # 3) 全期瀑布恒等式
    inflow = sum(r["total_collection"] for r in rows)
    fee = sum(r["servicing_fee"] for r in rows)
    tax = sum(r.get("tax", 0.0) for r in rows)
    paid = sum(sum(cfs) for cfs in result.cashflow.values())
    excess = getattr(result, "excess_servicing", 0.0)
    # 期末未分配现金：本金账户月末余额。
    # 注意 reserve 不能加在这里——run_waterfall 在构造 WaterfallResult 之前
    # 已经把 reserve 全额计入 cf[residual][-1]，再加一次会重复计入。
    unallocated = rows[-1]["prin_acct"] if rows else 0.0
    gap = inflow - (fee + tax + paid + excess + unallocated)

    ok = (abs(gap) <= TOL and acct_gap <= TOL and income_gap <= TOL)
    return ok, gap


def write_schedule_csv(path, rows):
    cols = ["month", "phase", "bal_begin", "interest", "principal", "gross_principal",
            "recovery", "purchase", "charge_off", "servicing_fee", "tax",
            "total_collection", "bal_end", "distribute_principal",
            "cum_charge_off_rate", "cum_purchased", "cum_default_rate"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([round(r[c], 6) if isinstance(r[c], float) else r[c] for c in cols])


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def wan(x):
    return x / 1e4


def benchmark_section(case, pool, tranches, results, summaries):
    """与评级机构披露的 AAAsf 压力测试结果逐项对表。

    对表分两层，因为两层的可信度完全不同：
      流入端  回收款利息 / 回收款本金 / 持续购买支出 —— 由资产模型算出，
              公开参数未必能复现，偏差是**模型 GAP**。
      分配端  各档实付本金 —— 只要有流入端合计，就能用瀑布算出来。
              披露表的内部勾稽可以验证这一层是否精确成立。
    """
    bm = case.get("rating_benchmark") or {}
    disc = bm.get("aaa_inflow_wan")
    if not disc:
        return []

    idx = next((i for i, s in enumerate(case["scenarios"]) if s["id"] == "aaa"), -1)
    if idx < 0:
        return []
    sc = case["scenarios"][idx]
    # 关键口径：为使流入端与披露汇总可比，本表统一取「未截断循环期」计算。
    # 若把加速清偿反馈进现金流（截断循环期），购买额会被砍掉一半以上；
    # 两单接近方向并不一致（鼎柚更接近未截断，够花更接近截断），公开文件
    # 也没披露评级机构的触发判定时点与重跑顺序，因此不据此认定评级机构
    # 是否叠加了触发反馈，也不把对表差异整体归因于资产模型。
    rows, result, metrics = run_scenario(pool, tranches, case.get("structure", {}),
                                         sc, vintage_from_dict(case.get("vintage")),
                                         TriggerTerms.from_dict(case.get("triggers")),
                                         stop_revolving=False)

    interest = wan(sum(r["interest"] for r in rows))
    principal = wan(sum(r["gross_principal"] + r["recovery"] for r in rows))
    purchased = wan(sum(r["purchase"] for r in rows))
    netloss = wan(sum(r["charge_off"] - r["recovery"] for r in rows))
    tax = wan(sum(r.get("tax", 0.0) for r in rows))

    L = ["\n## 二之二、与评级机构 AAAsf 披露结果对表\n"]
    L.append("> 数据源：{}\n".format(bm.get("source", "")))

    def cmp_row(label, mine, theirs, unit="万元"):
        if theirs is None:
            return [label, f"{mine:,.2f}", "—", "—"]
        gap = (mine - theirs) / theirs * 100 if theirs else 0.0
        return [label, f"{mine:,.2f}", f"{theirs:,.2f}", f"{gap:+.1f}%"]

    # 披露的「净损失」没有单列，但可以严格推出来：
    #   净损失 = 累计投放本金（初始池 + 持续购买）− 回收款本金
    # 两单都能还原到图表21 的内部勾稽上（鼎柚 351,992.59 − 299,285.89 = 52,706.70；
    # 够花 172,743.88 − 131,640.92 = 41,102.96），因此可以作为对表基准。
    disc_netloss = None
    if disc.get("回收款本金") is not None and disc.get("持续购买支出") is not None:
        disc_netloss = (wan(pool.balance) + disc["持续购买支出"]
                        - disc["回收款本金"])

    L.append(md_table(["流入端项目（AAAsf）", "本模型", "评级机构披露", "偏差"], [
        cmp_row("回收款利息", interest, disc.get("回收款利息")),
        cmp_row("回收款本金", principal, disc.get("回收款本金")),
        cmp_row("持续购买支出", purchased, disc.get("持续购买支出")),
        cmp_row("净损失（核销 − 回收）", netloss, disc_netloss),
        cmp_row("税费", tax, disc.get("税费")),
        ["累计放款 / 初始池", f"{(pool.balance + sum(r['purchase'] for r in rows)) / pool.balance:.2f}x", "—", "—"],
    ]))

    # P1-2/P2-4：税费的「隐含基数」反推（不称真实计税基数）。
    # 披露税费 ÷ 3.26% 得到一个隐含计税基数，与披露的回收款利息（合同利息的
    # 可见代理）比较；差额就是未公开的其他计税收入（手续费/罚息/账户利息等）。
    tax_disc = disc.get("税费")
    interest_disc = disc.get("回收款利息")
    if tax_disc and interest_disc:
        implied = tax_disc / 0.0326
        excess_v = implied - interest_disc
        L.append("\n**税费的隐含基数（P1-2）**：披露税费 {:,.2f} 万元 ÷ 3.26% = **{:,.2f} 万元**，"
                 "而披露回收款利息为 {:,.2f} 万元，隐含基数高出 **{:,.2f} 万元（{:.2f}%）**。"
                 "这一差额对应公开交易文件列示但未披露逐月金额的其他计税收入（手续费、罚息、"
                 "复利、违约金/滞纳金、违约贷款相关收入、信托账户利息、合格投资收益等）。"
                 "注意这是**隐含基数**，不是「真实计税基数」——公开文件不足以还原后者的构成。\n".format(
                     tax_disc, implied, interest_disc, excess_v, excess_v / interest_disc * 100))

    # 修复前后的 GAP 对照：第 5 周把累计核销改成「总量锁定 + 时序分配」，
    # 这张表的偏差会整体移动，甚至可能反向。把两列并排放，避免只报好的一面。
    pre = bm.get("pre_fix_netloss_wan")
    if pre and disc_netloss:
        L.append("\n**第 5 周守恒修复对这张表的影响**：净损失由 {:,.2f} 万元变为 {:,.2f} 万元，"
                 "对披露推算值 {:,.2f} 的偏差从 {:+.1f}% 变成 **{:+.1f}%**。{}"
                 "修复前后的完整对照（含各档实付、极端净损失、反解厚度）见 "
                 "`docs/loss-conservation.md` 第六节。".format(
                     pre, netloss, disc_netloss,
                     (pre - disc_netloss) / disc_netloss * 100,
                     (netloss - disc_netloss) / disc_netloss * 100,
                     "**方向反转**——旧模型约 22% 的守恒缺口把净损失系统性压低了，"
                     "修复后缺口消失，偏差朝相反方向露出。" if
                     (pre - disc_netloss) * (netloss - disc_netloss) < 0 else
                     "偏差收窄，但仍有缺口。"))

    # 现金守恒上限：购买率开到 100%，看披露参数下最多能买多少。
    # 若连上限都低于披露值，说明披露的持续购买额不可能由公开参数推出，
    # 这是"调参解决不了"的硬 GAP，必须单独标出来而不是靠调参掩盖。
    from dataclasses import replace as _rep
    # 注意：run_scenario 会用 sc["reinvest_mult"] 覆盖池子的购买率，
    # 求上限时必须把该乘数摘掉，否则算出来的还是加压后的同一个数。
    sc_full = dict(sc)
    sc_full.pop("reinvest_mult", None)
    p_full = _rep(pool, reinvest_rate=1.0)
    r_full = run_scenario(p_full, tranches, case.get("structure", {}), sc_full,
                          vintage_from_dict(case.get("vintage")),
                          TriggerTerms.from_dict(case.get("triggers")),
                          stop_revolving=False)
    ceiling = wan(sum(r["purchase"] for r in r_full[0]))
    L.append("\n**持续购买的现金守恒上限**：把购买率开到 100%（到账本金全额再投资、"
             "不留现金），本模型最多只能买到 {:,.2f} 万元；而评级机构披露的持续购买支出是 "
             "{:,.2f} 万元。{}".format(
                 ceiling, disc.get("持续购买支出", 0.0),
                 "连上限都低于披露值，说明这个数不可能由公开披露的月还款率、循环期长度和"
                 "初始池规模推出来——图表20 里还含有未公开的建模选择（可能是月还款率的实际"
                 "曲线形态，或持续购买次数多于披露的循环期月数）。这是调参解决不了的硬 GAP。"
                 if ceiling < disc.get("持续购买支出", 0.0) else
                 "上限高于披露值，说明披露的购买额落在公开参数允许的范围之内。"))

    L.append("\n### 分配端：用披露的流入端合计代入瀑布\n")
    L.append(bm.get("inflow_note", "") + "\n")

    res_rows = []
    disc_res = bm.get("aaa_result_wan") or {}
    for i, t in enumerate(tranches):
        face = t.share * pool.balance
        paid = face * (1 - metrics[i]["本金损失率"])
        d = disc_res.get(t.name)
        res_rows.append(cmp_row(t.name, wan(paid), d.get("实付") if d else None))
    L.append(md_table(["各档实付本金", "本模型", "评级机构披露", "偏差"], res_rows))

    L.append("\n> **这一层是分配端的检验，不是流入端的。** 把披露的流入端合计"
             "（流入合计 − 持续购买支出 − 税费 − 各档利息）代入顺序偿付瀑布，"
             "算术上必然得到披露的各档实付金额——上面这行勾稽在两单都精确成立，"
             "但它是**用披露汇总数做的算术验证**，只能说明瀑布顺序与税费封顶自洽，"
             "不能证明评级机构内部用了同一套分配。\n")

    # 支付端的可控对照：只替换压力票面，其余参数与情景设定不动。
    # 公开报告没有披露评级机构的逐月现金流，无法把流入端与支付端分开；
    # 但支付端基准本身确实不同（评级机构按**预期发行利率** +50bp 加压，
    # 本项目按**实际发行利率** +50bp），这一项足以单独造成金额差异。
    pcs = bm.get("pressure_coupons") or {}
    if pcs:
        from dataclasses import replace as _rep_coupon
        bps_i = float(sc.get("coupon_bps", 0.0))
        tr_alt = [_rep_coupon(t, coupon=float(pcs[t.name])) if t.name in pcs else t
                  for t in tranches]
        sc_alt = {k: v for k, v in sc.items() if k != "coupon_bps"}
        alt_rows, alt_res, alt_met = run_scenario(
            pool, tr_alt, case.get("structure", {}), sc_alt,
            vintage_from_dict(case.get("vintage")),
            TriggerTerms.from_dict(case.get("triggers")), stop_revolving=False)
        rows_cmp = []
        for t, m0, m1 in zip(tranches, metrics, alt_met):
            if t.name not in pcs:
                continue
            face = t.share * pool.balance
            rows_cmp.append([t.name, "{:.2f}%".format((t.coupon + bps_i) * 100),
                             "{:.2f}%".format(float(pcs[t.name]) * 100),
                             "{:,.2f}".format(wan(face * (1 - m0["本金损失率"]))),
                             "{:,.2f}".format(wan(face * (1 - m1["本金损失率"])))])
        L.append("\n### 支付端对照：压力票面的两种基准\n")
        L.append(bm.get("pressure_coupon_note", "") + "\n")
        L.append(md_table(["档位", "本模型压力票面（实际发行+50bp）",
                           "评级机构压力票面（预期发行+50bp）",
                           "本模型实付本金（万元）", "替换后实付本金（万元）"], rows_cmp))
        alt_purchased = wan(sum(r["purchase"] for r in alt_rows))
        L.append("\n> 结论：**不能把剩余偏差整体归于资产模型。** 上表只改支付端的压力票面、"
                 "其余参数与情景设定完全不动。由于证券利息成本变化，模型重算了持续购买可用资金"
                 "与后续资产现金流（累计购买 {:,.2f} → {:,.2f} 万元），因此这是**完整模型重跑**的"
                 "对照，不是固定资产端现金流的纯支付端实验；各档实付本金已经发生变化。"
                 "此外模型与评级机构还可能在触发反馈的执行顺序（是否把加速清偿反馈进现金流）、"
                 "回收时序、月度分配近似上存在差异。公开资料不足以把这些来源分离，因此本节只做"
                 "同口径下的对照，不判定差异由哪一端造成。\n".format(purchased, alt_purchased))
    disc_nl = disc_netloss or 0.0
    if disc_nl > 0:
        trunc_nl = summaries[-1]["净损失率"] * pool.balance / 1e4
        L.append("\n> **同一披露值在两种口径下的偏差不同，引用时必须写明条件。** 本节"
                 "（流入端对表）按**不截断循环期**计算，净损失偏差 {:+.1f}%；第二节情景表"
                 "按**执行触发截断**计算，净损失 {:,.2f} 万元，对同一披露值 {:,.2f} 万元的"
                 "偏差为 {:+.1f}%。两组数字都成立，但不能混用。\n".format(
                     (netloss - disc_nl) / disc_nl * 100, trunc_nl, disc_nl,
                     (trunc_nl - disc_nl) / disc_nl * 100))
    return L


def purchase_calibration(case, pool, tranches):
    """购买资金口径对照（第 6 周）。

    评级方法 p.6 只给了购买率的**分子分母文字**（当月新增资产 / 上月可用于购买
    的资金）、没给评级机构实际用的口径，而说明书里「收入账户剩余转入本金账户」
    的条款在两单都存在。故把两种口径都跑一遍，看哪一种能复现披露的持续购买支出。
    不做择一美化：两种口径的偏差都列出来。
    """
    bm = case.get("rating_benchmark") or {}
    disc = bm.get("aaa_inflow_wan") or {}
    if not disc.get("持续购买支出"):
        return []
    idx = next((i for i, s in enumerate(case["scenarios"]) if s["id"] == "aaa"), -1)
    if idx < 0:
        return []
    sc = case["scenarios"][idx]
    structure = case.get("structure", {})
    vintage = vintage_from_dict(case.get("vintage"))
    terms = TriggerTerms.from_dict(case.get("triggers"))

    # 披露口径的净损失 = 累计投放本金 − 回收款本金
    disc_net = (wan(pool.balance) + disc["持续购买支出"] - disc["回收款本金"])

    from dataclasses import replace as _r
    rows_out = []
    for mode, label in (("principal", "只算当期本金回收（旧口径）"),
                        ("available", "含收入账户转入＋上期留存（p.6 字面口径）")):
        rr = run_scenario(_r(pool, purchase_base=mode), tranches, structure, sc,
                          vintage, terms, stop_revolving=False)
        buy = wan(sum(r["purchase"] for r in rr[0]))
        net = wan(sum(r["charge_off"] - r["recovery"] for r in rr[0]))
        rows_out.append([
            label,
            "{:,.0f}".format(buy),
            "{:+.1f}%".format((buy - disc["持续购买支出"]) / disc["持续购买支出"] * 100),
            "{:,.0f}".format(net),
            "{:+.1f}%".format((net - disc_net) / disc_net * 100),
        ])

    L = ["\n## 二之四、购买资金口径：两种读法差多少（第 6 周；第 9 周按 V4 切换）\n"]
    L.append("**版本说明**：早期联合资信 V3 p.6 把购买率写成「当月新增资产规模 / "
             "**上月**可用于购买的资金」；现行 V4.0.202406 p.10（页内第 9 页）已改为"
             "「**当月**可用于购买的资金」。主模型采用现行 V4 的当月口径；V3 表述仅作为"
             "版本沿革保留，不再作为当前实现依据。本单说明书 p.48 对收入转账有明确条款"
             "（见下），据此可以构造出两种口径：\n")
    L.append("| 口径 | 购买基数 | 定位 |")
    L.append("|---|---|---|")
    L.append("| `available` | 本金分账户余额（含上期留存）+ 当期本金回收 + 当期回收款"
             " + 收入分账户剩余转入 | **V4 现行，本单默认** |")
    L.append("| `principal` | 当期本金回收 + 当期核销回收 | 旧版简化购买基数敏感性（附录并列一次） |")
    L.append("")
    L.append(md_table(["口径", "累计购买（万元）", "对披露偏差", "净损失（万元）", "对披露偏差"],
                      rows_out))
    L.append("> 披露的持续购买支出 {:,.2f} 万元、净损失 {:,.2f} 万元（= 累计投放 − 回收款本金）。".format(
        disc["持续购买支出"], disc_net))
    L.append("")
    L.append("**第 7 周 P0-D 修复后的重算说明**：修复前 `available` 口径把收入账户剩余"
             "转入拿去买资产的同时，又让完整利息进入瀑布形成留存（同一笔钱用两次），"
             "且本金账户补足款没有交给瀑布。修复后两笔划转在两个账户里同时记账，"
             "证券利息改按初始发行规模计提。`principal` 路径逐行不变（10 组基线 diff = 0），"
             "`available` 路径的累计购买仅微调不到 0.2%。第 8 周 P1-4 又把次级期间收益"
             "移到本金分配之前，两处修复后按 V4 口径统一切换为本单默认。切换前基线见"
             "仓库同级 `baseline/p0d/before-p0b*/`，完整论证见 `docs/purchase-base.md`"
             " 第八至十节。\n")
    clause = bm.get("purchase_clause")
    if clause:
        L.append("**本单条款原文**：{}\n".format(clause))
    return L


def servicer_section(case, pool, tranches):
    """服务机构替换：触发链条复现（第 7 周，原计划第 4 周的剩余项）。

    两单的条款不一样，不能用同一套：
      鼎柚 (129)(b)「贷款服务机构解任事件」—— 独立条件，发生时即构成加速清偿，无宽限；
      鼎柚 (129)(d)「需更换……但 90 日内仍无法找到合格继任者」—— 有 90 日链条；
      够花 (130)(b) 同为解任事件；(130)(c) 是「未在规定时间内任命后备服务机构」，无缓冲。

    本节只把「事件何时发生、后果何时兑现」这条链路跑出来，不做参数敏感性——
    因为披露的综合费率不足 0.02%，替换本身对现金流的直接影响接近于零；真正有量级的是
    混同风险（回收款划转链条断掉），那是第 5 周的事。
    """
    terms0 = TriggerTerms.from_dict(case.get("triggers"))
    if terms0 is None:
        return []
    structure = case.get("structure", {})
    vintage = vintage_from_dict(case.get("vintage"))
    base = next((s for s in case["scenarios"] if s.get("id") == "base"),
                case["scenarios"][0])
    grace = int(getattr(terms0, "servicer_grace_months", 3))

    variants = [
        ("不注入（基准）", {}),
        ("第 3 月发生解任事件（无宽限）", {"SERVICER_DEFAULT": 3}),
        ("第 3 月起需更换、宽限 {} 个月".format(grace),
         {"SERVICER_REPLACEMENT_REQUIRED": 3}),
    ]

    rows_out = []
    for label, flags in variants:
        t = TriggerTerms(**{**terms0.__dict__, "flags": dict(flags)})
        rr = run_scenario(pool, tranches, structure, base, vintage, t)
        evs = [e for e in rr[1].trigger_events if e.code.startswith("SERVICER")]
        cap = rr[1].revolving_cap
        a_paid = wan(sum(rr[1].cashflow.get("优先A", [0.0])))
        rows_out.append([
            label,
            "第 {} 月".format(evs[0].month) if evs else "未触发",
            "—" if cap is None else "第 {} 月".format(cap),
            "{:,.0f}".format(wan(sum(r["purchase"] for r in rr[0]))),
            "{:,.0f}".format(a_paid),
        ])

    L = ["\n## 七之二、服务机构替换：触发链条复现（第 7 周）\n"]
    L.append("> 数据源：鼎柚发行说明书 (129) 加速清偿事件 (b)(c)(d)、够花 (130) (b)(c)。"
             "两单条款结构不同，宽限月数按各自原文设定。\n")
    L.append(md_table(["情景", "触发时点", "循环期截断至", "累计购买（万元）", "优先A 本息合计（万元）"],
                      rows_out))
    note = case.get("triggers", {}).get("servicer_grace_note")
    if note:
        L.append("\n**本单口径**：{}\n".format(note))
    L.append("")
    L.append("**怎么读**：本表最直接可量化的后果是**循环期长度**：加速清偿一旦触发，"
             "持续购买立即终止，累计购买从基准的量级掉到表里那个数。另一个后果按条款"
             "同步执行——次月起停止支付次级期间收益、剩余资金转入本金账户，它不改变"
             "瀑布顺序（本单为顺序偿付），但会影响各档本金损失。优先A 的本息合计几乎"
             "不动（顺序偿付 + 超额利差保护下它始终足额受偿），因此这条条款对优先A "
             "主要体现为**规模风险**，对次级与次级优先档则直接影响损失归属。\n")
    L.append("> 注：本单披露的综合费率合计仅 {:.3f}%，「换一家服务机构」本身的费用差异"
             "可以忽略；它的真实杀伤力在混同风险——回收款还在原服务机构账上、划转链条中断，"
             "那是另一条链路（第 5 周）。这里不拿一个「不敏感」的结论冒充实测通过。\n"
             .format(pool.servicing_fee_rate * 100))
    return L


def recovery_section(case, pool, tranches):
    """回收时间分布敏感性（原计划第 3 周）。

    基准仍是「核销后第 6 月一次性到账」，与评级机构披露口径的语义映射一致。
    本节只做敏感性对照：把同一笔核销的回收款按不同月度分布铺开，看优先档 WAL
    与次级实现收益率怎么变。公开文件只给「回收周期 6 个月」，没有给分布形状，
    因此下列分布全部是**显式建模假设**，不是披露值。
    """
    from dataclasses import replace as _rep

    # 索引 k = 核销发生月 + k。k=0 留空，让三种形态都落在 1~6 月窗口内，
    # 与「回收周期 6 个月」口径可比；基准 one-hot 落在 k=6。
    variants = [
        ("固定滞后 6 月（基准）", None),
        ("均匀铺开 1–6 月", (0, 1/6, 1/6, 1/6, 1/6, 1/6, 1/6)),
        ("前高后低 1–6 月", (0, 0.30, 0.25, 0.20, 0.12, 0.08, 0.05)),
        ("后高前低 1–6 月", (0, 0.05, 0.08, 0.12, 0.20, 0.25, 0.30)),
    ]
    sc = case["scenarios"][0]
    structure = case.get("structure", {})
    rows_out, wals, sub_ys, multiples = [], [], [], []

    for label, dist in variants:
        p = pool if dist is None else _rep(pool, recovery_distribution=dist)
        rr = run_scenario(p, tranches, structure, sc,
                          vintage_from_dict(case.get("vintage")),
                          TriggerTerms.from_dict(case.get("triggers")),
                          stop_revolving=False)
        s = summarize_pool(rr[0], p)
        wal = rr[2][0]["加权平均期限(年)"]
        sub_y = rr[2][-1]["实现收益率"]
        mult = s["累计放款倍数"]
        wals.append(wal)
        sub_ys.append(sub_y)
        multiples.append(mult)
        rows_out.append([
            label,
            f"{wal:.4f}",
            pct(sub_y),
            f"{mult:.4f}x",
            f"{wan(sum(r['recovery'] for r in rr[0])):,.2f}",
            str(s["存续月数"]),
        ])

    L = ["\n## 二之三、回收时间分布（第 3 周）\n"]
    L.append("> **口径边界**：评级报告《表15》只给出「回收周期 6 个月」与核销后回收率，"
             "**没有披露回收款在 6 个月内如何分布**。基准行按「第 6 月一次性到账」处理，"
             "是对「回收周期」的语义映射；其余三行是本模型显式引入的分布假设，"
             "只用于敏感性分析，不得引用为披露值。见 `docs/recovery-timing.md`。\n")
    L.append(md_table(["回收形态", "优先A WAL(年)", "次级实现收益率",
                       "累计放款倍数", "累计回收(万元)", "存续月数"], rows_out))

    wal_gap = max(wals) - min(wals)
    sub_gap = max(sub_ys) - min(sub_ys)
    mult_gap = max(multiples) - min(multiples)
    L.append("\n**为什么这不是「只改时序」**：回收款是循环期可购买资金的一部分"
             "（`cash` 含 `cum_recovery` 与当月 `recovery`），到账月份一变，当月购买额、"
             "新队列规模、后续利息与核销都会跟着变。表中累计放款倍数从 {:0.4f}x 到 "
             "{:0.4f}x，虽然量级只有 {:.4f}x，仍说明这条反馈环**改变了总量**，不只是把"
             "同一笔钱挪到不同月份。因此第 2 周账龄曲线那套「总量不变、两遍跑法」"
             "不能套用在这里。\n".format(
                 min(multiples), max(multiples), mult_gap))
    L.append("**结果怎么读**：四种形态下优先A 的 WAL 极差只有 {:.4f} 年（约 {:.2f} 天），"
             "次级实现收益率极差也只有 {:.2f} 个百分点——**回收时间分布对本单定价几乎"
             "没有影响**。原因有两层：一是优先档在顺序偿付与超额利差保护下足额受偿，"
             "回收早到晚到只影响其现金流的时间分布；二是更关键的，核销后回收率只有 {}，"
             "回收款占资产池现金流的比重极低，即使把到账从「第 6 月一次性」改成"
             "「1–6 月铺开」，循环期可购买资金的变化也只有万分之几。方向与机制一致"
             "（回收前置 → 更早形成购买力 → 累计放款略增），但量级可忽略。\n".format(
                 wal_gap, wal_gap * 365, sub_gap * 100, pct(pool.recovery_rate)))
    L.append("这属于「做了才发现没那么重要」的一类发现，如实记录：原计划第 3 周的验收标准"
             "「优先档 WAL 变化可解释」成立，解释就是**变化接近零，因为回收款太小**。"
             "若未来拿到回收率显著更高的产品（车贷 ABS 有抵押物），这一步才可能变得重要。\n")
    L.append("> **对表不受影响**：两单 case 的 `recovery_distribution` 默认为 `[]`（定点滞后），"
             "一键运行与第二节之二的评级机构 AAAsf 对表口径完全一致。改造前后逐月现金流"
             "已做逐行 diff 验证：最大浮点差 0.0、差异 0 处。\n")
    return L


def param_table(case, pool):
    ps = case.get("param_sources", {})
    rows = []
    for key, label, unit, div in PARAM_LABELS:
        val = getattr(pool, key)
        if key == "recovery_distribution":
            shown = ("定点滞后（未启用分布）" if not val
                     else "自定义 {} 期权重".format(len(val)))
        elif unit == "亿元":
            shown = f"{val / div:,.2f}"
        elif unit == "月":
            shown = f"{val:.0f}"
        elif key == "servicing_fee_rate":
            # 够花费率合计 0.016%，两位小数会被显示成 0.02%，与披露值不符。
            shown = f"{val / div:.3f}%"
        else:
            shown = f"{val / div:.2f}%"
        src, note = ps.get(key, ("—", ""))
        rows.append([label, shown, src, note])
    return md_table(["参数", "取值", "来源", "说明"], rows)


def thickness_analysis(tranches, scenario_metrics):
    ranges, cum = {}, 0.0
    for t in reversed(tranches):
        lo, cum = cum, cum + t.share
        ranges[t.name] = (lo, cum)
    rows = []
    for i, t in enumerate(tranches):
        lo, hi = ranges[t.name]
        rows.append([t.name, pct(t.share, 1), f"{pct(lo, 1)} ~ {pct(hi, 1)}"]
                    + [pct(m[i]["本金损失率"]) for m in scenario_metrics])
    return rows


def build_report(case, pool, tranches, results, summaries, min_sub, counterfactual=None,
                 sub_yield_low=None, sub_yield_high=None, sub_yield_mode="interval"):
    scenario_metrics = [r[2] for r in results]
    structure = case.get("structure", {})
    # 加权票面按「有票面的档」加权，不能只算 mode == "solve"——
    # 全部档位改成 fixed 后，只算 solve 会得到 0，超额利差被凭空放大 3 个百分点。
    funded = sum(t.share for t in tranches if t.mode != "residual")
    weighted_coupon = (sum(t.share * t.coupon for t in tranches if t.mode != "residual")
                       / funded) if funded else 0.0
    excess = pool.annual_yield - weighted_coupon - pool.servicing_fee_rate

    sub = tranches[-1]
    sub_loss = scenario_metrics[-1][-1]["本金损失率"]
    sev_loss = summaries[-1]["净损失率"]
    absorbed = max(sev_loss - sub_loss * sub.share, 0)

    L = []
    L.append("# {} · 定价结果\n".format(case["case_name"]))
    L.append("> 数据状态：**{}**  \n> 披露来源：{}  \n> {}\n".format(
        case.get("data_status", ""), case["source"]["name"], case["source"]["url"]))

    L.append("## 一、参数与来源\n")
    L.append("参数口径采用评级机构披露的量化参数体系（收益率 / 核销率 / 月还款率 / 购买率），"
             "而非教科书的年金 + CPR/CDR，目的是让结果能与行业口径直接对比。\n")
    L.append(param_table(case, pool))
    L.append("\n> 分层数据：{}\n".format(case.get("tranche_sources", "")))
    ps = case.get("param_sources", {})
    kinds = [v[0] for v in ps.values()]
    n_disc = sum(1 for k in kinds if k == "披露")
    n_base = sum(1 for k in kinds if k.startswith("披露（"))
    n_map = sum(1 for k in kinds if k in ("映射", "换算"))
    n_assume = sum(1 for k in kinds if k == "假设")
    L.append("> 来源分类：产品/评级报告直接披露 {} 项、评级机构披露的基准假设 {} 项、"
             "模型映射与换算 {} 项、本项目显式假设 {} 项。"
             "基准假设与映射/换算项的含义及局限在第八节说明。\n".format(
                 n_disc, n_base, n_map, n_assume))

    v = case.get("vintage")
    if v:
        vc = VintageCurve(tau=float(v.get("tau", 8.0)), shape=float(v.get("shape", 2.0)))
        s = vc.summary()
        enabled = bool(v.get("enabled"))
        L.append("\n### 账龄损失曲线（第 2 周新增，本单{}）\n".format(
            "启用" if enabled else "未启用"))
        L.append("曲线形态为 Weibull 累计曲线 `S(t) = 1 - exp(-(t/tau)^k)`，"
                 "tau = {} 月、k = {}，边际违约率在第 {} 月见顶。"
                 "启用时按队列账龄把该队列的终身核销额分配逐月损失权重，"
                 "总量仍等于「核销率 × 队列放款额」。\n".format(
                     s["tau(月)"], s["shape"], s["边际峰值月"]))
        curve_rows = [[f"{t} 月", pct(vc.cum(t), 1), pct(vc.marginal(t), 2)]
                      for t in (1, 3, 6, 9, 12, 15, 18, 24)]
        L.append(md_table(["账龄", "累计违约率（占平台）", "边际违约率（占平台）"], curve_rows))
        L.append("\n> **为什么本单不启用**：公开报告只提供静态池累计违约率的**图形**，"
                 "没有逐月数据点，`tau` / `k` 无法从原件精确取得，把目测曲线当作披露参数"
                 "并不诚实。基准因此使用总量守恒的均匀时序，Weibull 仅作显式假设的"
                 "敏感性分析。\n")
        # 最终版复测：同一模型、同一情景，只切换损失时序，看累计核销率差多少。
        # 旧稿沿用「约 2.3 个百分点」的历史数字，与最终参数已经不一致，改为现算。
        sens_rows, sens_runs = [], []
        for s, p0 in zip(case["scenarios"], summaries):
            rr = run_scenario(pool, tranches, structure, s, vc,
                              TriggerTerms.from_dict(case.get("triggers")))
            q = summarize_pool(rr[0], pool)
            sens_runs.append(rr)
            sens_rows.append([s["label"], pct(p0["累计核销率"]), pct(q["累计核销率"]),
                              "{:+.4f}pp".format((q["累计核销率"] - p0["累计核销率"]) * 100)])
        L.append("> **启用 Weibull 的实际差异（按最终模型复测）**：\n")
        L.append(md_table(["情景", "均匀摊铺（基准）", "启用 Weibull", "差值"], sens_rows))
        worst = max(sens_rows, key=lambda r: abs(float(r[3].replace("pp", ""))))
        dmax = abs(float(worst[3].replace("pp", "")))
        L.append("\n> 差异不是一个统一数字：本单最大差值 {:.4f} 个百分点（{}）。"
                 "逐情景看，机制取决于**触发时点是否改变**：".format(dmax, worst[0]))
        for i, (s, r0, rr, row) in enumerate(
                zip(case["scenarios"], results, sens_runs, sens_rows)):
            a0 = getattr(r0[1], "accel_month", 0) or 0
            a1 = getattr(rr[1], "accel_month", 0) or 0
            buy0 = sum(x["purchase"] for x in r0[0]) / 1e4
            buy1 = sum(x["purchase"] for x in rr[0]) / 1e4
            dpct = float(row[3].replace("pp", ""))
            if a1 and (not a0 or a1 < a0):
                how = ("累计违约率更早越过阈值，加速清偿由第 {} 月提前到第 {} 月，循环期缩短，"
                       "累计购买由 {:,.2f} 万元降至 {:,.2f} 万元，累计核销率随之下降"
                       .format(a0 or 0, a1, buy0, buy1))
            else:
                how = ("触发时点不变（{}），核销时序变化只影响逐月可购买资金：累计购买由 "
                       "{:,.2f} 万元变为 {:,.2f} 万元，累计核销率小幅{}"
                       .format("未触发" if not a1 else "第 {} 月".format(a1), buy0, buy1,
                               "上升" if dpct > 0 else "下降"))
            L.append("\n> - **{}**：{}；差值 {:+.4f}pp。".format(s["label"], how, dpct))
        L.append("\n> 单个队列的终身核销总量仍精确守恒（偏差 0.000000%）；改变的只是损失"
                 "在逐月上的分布，以及由此引发的循环购买规模与触发时点。因此同一参数"
                 "对不同产品的影响可能方向相反，不能套用统一解释。早期「约 2.3 个百分点」"
                 "是旧参数下的测量值，仅作可追溯保留，不作为现行结论，见 "
                 "`docs/loss-conservation.md` 第八节。\n")
        L.append("> **口径提醒**：评级报告的累计违约率是**单只静态池**口径，本模型算的是**循环购买池**"
                 "的累计核销率。循环期内本金被反复投放，同一笔钱可能多次暴露于违约，"
                 "故循环池的累计核销率相对初始余额可以高于单池累计违约率，两者不可直接比较。\n")

    L.append("## 二、情景设置与资产池结果\n")
    rows = []
    for s, p, r in zip(case["scenarios"], summaries, results):
        cap = getattr(r[1], "revolving_cap", None)
        rev_txt = (f"{cap}（提前终止）" if cap is not None
                   else f"{pool.revolving_months}")
        rows.append([s["label"], s["note"], rev_txt, pct(p["累计核销率"]), pct(p["净损失率"]),
                     pct(p["本金回收率"]), f"{p['资产池加权平均期限(年)']:.2f}",
                     f"{p['池利息收入(亿元)']:.2f}", f"{p['累计放款倍数']:.2f}x", p["存续月数"]])
    L.append(md_table(["情景", "参数设定", "实际循环期(月)", "累计核销率", "净损失率", "本金回收率",
                       "池加权期限(年)", "池利息收入(亿元)", "累计放款倍数", "存续月数"], rows))

    # 累计违约率：占初始余额 vs 合同口径（分母含持续购买本金）
    cd_rows = []
    for s, p, r in zip(case["scenarios"], summaries, results):
        mx = max(r[0], key=lambda x: x["cum_default_rate"])
        cd_rows.append([s["label"], pct(mx["cum_charge_off_rate"]), pct(mx["cum_default_rate"]),
                        f"{(pool.balance + mx['cum_purchased']) / 1e8:,.2f}",
                        f"第 {mx['month']} 月"])
    L.append("\n**累计违约率的两种口径**（触发判定用的是后者）：\n")
    L.append(md_table(["情景", "累计核销率（占初始余额）", "累计违约率（合同口径）",
                       "合同口径分母(亿元)", "峰值时点"], cd_rows))

    # 触发事件记录（第 3 周新增）
    L.append("\n### 加速清偿事件与违约事件触发记录\n")
    ev_rows = []
    for s, r in zip(case["scenarios"], results):
        for e in r[1].trigger_events:
            ev_rows.append([s["label"], f"第 {e.month} 月", e.code, e.label,
                            e.kind_label, e.detail])
    tr = case.get("triggers") or {}
    if ev_rows:
        L.append(md_table(["情景", "触发时点", "条件代号", "条件", "类型", "触发依据"], ev_rows))
    else:
        L.append("三种情景均未触发任何条件。")
    # 事件表按条件代号去重，只记录**首次**触发；欠息是持续发生的，末月的累计
    # 未付利息会明显高于首次触发当月的金额，两者必须分开写清楚。
    for s, r in zip(case["scenarios"], results):
        res_i = r[1]
        ev = next((e for e in res_i.trigger_events
                   if e.code == "SENIOR_INTEREST_SHORTFALL"), None)
        if ev is None:
            continue
        total_unpaid = sum(v for v in res_i.unpaid_interest.values() if v > 1.0)
        if total_unpaid <= 0:
            continue
        final_m = max(rr["month"] for rr in r[0])
        L.append("\n> **欠息的两层口径（{}）**：第 {} 月首次触发时{}；至模型末月（第 {} 月）"
                 "累计未付利息 {} 万元。事件表按条件代号去重，只记录首次触发，"
                 "不能据此认为整个存续期只欠这一个数。\n".format(
                     s["label"], ev.month, ev.detail, final_m,
                     "{:,.2f}".format(wan(total_unpaid))))
    if tr:
        L.append("\n> 判定参数：累计违约率阈值 首年 {}、满 {} 个月后 {}。"
                 "分子为违约贷款（逾期 90 日以上）在成为违约贷款时的未偿本金余额；"
                 "分母为初始起算日资产池余额 + 各持续购买日购买资产的未偿本金余额（累加不扣减）。\n".format(
                     pct(tr.get("cdr_first_year", 0.05), 0),
                     tr.get("first_year_months", 12),
                     pct(tr.get("cdr_after_first_year", 0.08), 0),
                     tr.get("default_uplift", 1.0)))
        accel = [s["label"] for s, r in zip(case["scenarios"], results)
                 if getattr(r[1], "revolving_cap", None) is not None]
        if accel:
            L.append("> **两类条件的后果不同**：加速清偿事件的后果是持续购买终止、提前进入摊还期，"
                     "本模型中体现为循环期由 {} 个月截断至触发前一月；违约事件的后果是全部证券"
                     "本息立即到期应付，不改变循环期长度。{}\n".format(
                         pool.revolving_months,
                         "本次「{}」触发了加速清偿，循环期已相应截断。".format("、".join(accel))
                         if accel else ""))
        L.append("> **能力边界**：服务机构解任、后备机构缺位、发起机构丧失清偿能力、"
                 "交易文件终止等条件无法由资产池数据推演，已实现为情景开关（`flags`），"
                 "默认不注入。「优先档本金未按期足额分配」按条款原文逐单开关："
                 "本单{}。\n".format(
                     "（鼎柚 (129)(f)）有此条款，已启用" if tr.get("principal_overdue_enabled")
                     else "（够花 (130)）无此条款，不评估"))

    # CDR 条款在循环结构下为何触发不了
    if tr:
        peak = max(max(r[0], key=lambda x: x["cum_default_rate"])["cum_default_rate"]
                   for r in results)
        thr = tr.get("cdr_first_year", 0.05)
        idx_aaa = next((i for i, s in enumerate(case["scenarios"]) if s["id"] == "aaa"),
                       len(results) - 1)
        purch_trunc = sum(r["purchase"] for r in results[idx_aaa][0])
        _full = run_scenario(pool, tranches, structure, case["scenarios"][idx_aaa],
                             vintage_from_dict(case.get("vintage")),
                             TriggerTerms.from_dict(case.get("triggers")),
                             stop_revolving=False)
        purch_full = sum(r["purchase"] for r in _full[0])

        # 披露的持续购买支出：按与两种模型口径的绝对偏差判定哪一个更接近，
        # 不再写死"更接近未截断"。两单结论实际相反（鼎柚偏未截断、够花偏截断）。
        _bm = case.get("rating_benchmark") or {}
        _inflow = _bm.get("aaa_inflow_wan") or {}
        disc_purch = _inflow.get("持续购买支出")
        if disc_purch:
            # purch_full / purch_trunc 单位为元，披露值为万元，必须先换成同一单位。
            full_wan, trunc_wan = purch_full / 1e4, purch_trunc / 1e4
            dev_full = abs(full_wan - disc_purch) / disc_purch
            dev_trunc = abs(trunc_wan - disc_purch) / disc_purch
            closer = "未截断循环期" if dev_full < dev_trunc else "截断循环期"
            compare_note = (
                "披露的持续购买支出 {:,.2f} 万元，与未截断模型 {:,.0f} 万元偏差 {:+.1f}%、"
                "与截断模型 {:,.0f} 万元偏差 {:+.1f}%，**本单数值上更接近{}的结果**。"
                "该结论逐单判定，另一单的方向可能相反，不宜由单一案例推导评级机构"
                "是否叠加了触发反馈。\n".format(
                    disc_purch, full_wan, (full_wan - disc_purch) / disc_purch * 100,
                    trunc_wan, (trunc_wan - disc_purch) / disc_purch * 100,
                    closer))
        else:
            compare_note = ("公开文件未披露压力测试中触发事件的判定时点、现金流重跑方式"
                            "及两者的迭代顺序，因此本节仅列数值对照，不据此认定评级机构"
                            "是否叠加了触发机制反馈。\n")

        if peak > thr:
            L.append("\n### 累计违约率阈值会被突破——两种口径与披露值的接近程度逐单判定\n")
            L.append("按合同口径，本单各情景的累计违约率峰值 **{}**，首年阈值 {}，"
                     "**压力情景下会触发**加速清偿。\n".format(pct(peak), pct(thr, 0)))
            L.append("这个结论与上一版相反，原因是核销率口径修正：核销率由年化改为"
                     "**累计终身**口径后，累计违约本金约放大一倍，分母虽然被持续购买"
                     "稀释，仍不足以压到 5% 之下。\n")
            L.append("本模型把加速清偿反馈进现金流（循环期截断到触发前一月）后，"
                     "购买额由 {:,.0f} 万元掉到 {:,.0f} 万元，循环期被砍掉 {} 个月。\n".format(
                         wan(purch_full), wan(purch_trunc),
                         pool.revolving_months - (results[idx_aaa][1].revolving_cap or 0)))
            L.append(compare_note)
        else:
            L.append("\n### 为什么累计违约率条款触发不了\n")
            L.append("按合同口径，本单三情景的累计违约率峰值 **{}**，首年阈值 {}，{}。\n".format(
                pct(peak), pct(thr, 0), "**始终不触发**" if peak <= thr else "极端情景下会触发"))
            L.append("机制在于分母：持续购买期内每月购买额约等于当月本金回收额，"
                     "分母由初始 {} 亿元一路累加到 {} 亿元；而分子（累计违约本金）只按违约速度增长。"
                     "两种口径因此差出一倍以上——占初始余额的累计核销率看起来早已越过阈值，"
                     "换成合同口径后连一半都不到。\n".format(
                         f"{pool.balance/1e8:,.2f}",
                         f"{(pool.balance + max(max(r[0], key=lambda x: x['cum_purchased'])['cum_purchased'] for r in results))/1e8:,.2f}"))
            L.append("这不是参数估错，是**循环购买结构本身的性质**：新资产不断注入分母，"
                     "单笔违约在比率上被持续稀释。\n")

    L.append("\n### 模型清偿月 vs 披露预期到期日\n")
    rec_rows = []
    for t in tranches:
        if t.mode == "residual" or not t.expected_maturity_month:
            continue   # 次级预期到期日是留给清收的窗口，不是摊还推论，不参与对账
        bal = t.share * pool.balance
        clear = 0
        for i, p in enumerate(results[0][1].principal[t.name]):
            bal -= p
            if bal <= 1.0:
                clear = i + 1
                break
        rec_rows.append([t.name, f"第 {t.expected_maturity_month} 月",
                         f"第 {clear} 月" if clear else "未清偿",
                         f"{clear - t.expected_maturity_month:+d} 月" if clear else "—"])
    if rec_rows:
        L.append(md_table(["档位", "披露预期到期日（折月）", "模型清偿月", "差异"], rec_rows))
        gaps = [int(r[3].split()[0]) for r in rec_rows if r[3] != "—"]
        if gaps and max(gaps) > 0:
            L.append("\n两单评级报告均明确摊还期采用按月付息、过手还本，模型的本金分配方向与"
                     "披露一致；鼎柚摊还期首个支付日只付息不还本也已单独实现。因此，残余 {} 个月"
                     "差异**不能归因于「按月过手与约定日偿还」的选择**。公开汇总数据下，差异可能"
                     "来自月度 cohort 的水平本金近似、整月队列寿命、收款期与支付日的日历离散化，"
                     "以及未披露的逐笔剩余期限和逐月回款分布；各因素无法单独识别，保留为 GAP，"
                     "不通过调参消除。".format(max(gaps)))
            L.append("\n> 这是一个**没有修正的已知偏差**，故意留着：修正它需要静态池的逐月摊还表，"
                     "而披露文件只有汇总的月还款率。把它列出来，比调参数把数字凑上去更诚实。\n")

    L.extend(benchmark_section(case, pool, tranches, results, summaries))
    L.extend(recovery_section(case, pool, tranches))
    L.extend(purchase_calibration(case, pool, tranches))

    L.append("\n## 三、分层结果（基准情景）\n")
    headers = ["档位", "评级", "发行规模(亿元)", "占比", "票面利率", "目标收益率", "实现收益率",
               "利差", "加权平均期限(年)", "本金损失率"]
    body = [[m["档位"], m["评级"], f"{m['发行规模(亿元)']:.2f}", pct(m["占比"], 1),
             pct(m["票面利率"]), pct(m["目标收益率"]) if m["目标收益率"] else "—",
             pct(m["实现收益率"]), pct(m["利差"]) if m["利差"] is not None else "—",
             f"{m['加权平均期限(年)']:.2f}", pct(m["本金损失率"])] for m in scenario_metrics[0]]
    L.append(md_table(headers, body))

    L.append("\n## 四、压力测试：各档本金损失率\n")
    rows = [[t.name] + [pct(scenario_metrics[j][i]["本金损失率"]) for j in range(len(results))]
            for i, t in enumerate(tranches)]
    L.append(md_table(["档位"] + [s["label"] for s in case["scenarios"]], rows))

    L.append("\n## 五、厚度与超额利差\n")
    # 表头按实际情景数动态生成：够花只有基准 + AAAsf 两个情景，
    # 写死三个表头会出现「6 个表头 5 个单元格」的坏表。
    L.append(md_table(["档位", "厚度", "静态吸收的净损失区间"]
                      + [s["label"] for s in case["scenarios"]],
                      thickness_analysis(tranches, scenario_metrics)))
    L.append("\n**超额利差**：资产端收益率 {} − 证券端加权票面 {} − 综合费率 {} ≈ **{}**（年化）。\n".format(
        pct(pool.annual_yield), pct(weighted_coupon), pct(pool.servicing_fee_rate, 3), pct(excess)))
    pierce = ("已超过次级厚度 {} 个百分点".format(f"{(sev_loss - sub.share) * 100:.2f}")
              if sev_loss > sub.share else "未超过次级厚度")
    # 早期版本把「净损失 − 次级承担」整体算作超额利差吸收，但极端情景下
    # 优先档也会出现本金损失，该差额并非全部由利差吸收，归属错误，已撤回。
    # 这里改为按各档实际本金损失拆分，剩余部分才记为超额利差与期间收益吸收。
    senior_borne = sum(scenario_metrics[-1][i]["本金损失率"] * t.share
                       for i, t in enumerate(tranches[:-1]))
    sub_borne = sub_loss * sub.share
    L.append("极端情景净损失 {}，{}；各档本金损失率见第四节，其中次级本金损失 {}（约合资产池 {}），"
             "优先档合计承担约 {}（按各档占资产池比例折算）。其余部分由存续期超额利差逐步吸收"
             "（若交易含超额抵押，还包括期末可释放的超额抵押）；次级期间收益本身是资金流出，"
             "不属于吸收损失的来源。由于优先档已出现本金损失，不能把「净损失 − 次级承担」"
             "整体归为超额利差吸收。".format(
                 pct(sev_loss), pierce, pct(sub_loss), pct(sub_borne), pct(senior_borne)))
    if sub_yield_mode == "point":
        L.append("\n> **次级档收益按公开分配顺序报条件性模型点估计。** 本单的公开分配顺序"
                 "没有后端服务报酬科目，偿还次级本金后的剩余资金全部作为次级收益，因此按 "
                 "`excess_sweep=0` 报出 **{}**。这是基于公开分配顺序的条件性模型结果，"
                 "**不是市场报价**；原 0%–100% 后端报酬区间对本单不适用，已撤销。\n".format(
                     pct(sub_yield_high)))
        # 发行价口径：够花次级实际按 102 元/百元面值发行，票面「不适用」。
        # 引擎按面值投入算出的是模型收益率，不等于投资者实际投入 102 元的 IRR。
        issue_price = float(case.get("disclosed", {}).get("sub_issue_price", 100) or 100)
        if abs(issue_price - 100.0) > 1e-9:
            # 用基准情景现金流（与 sub_yield_high 同口径），不能用压力情景的——
            # 压力下次级本金全损，IRR 可能落在求解区间之外。
            cf_sub = results[0][1].cashflow[sub.name]
            face_sub = results[0][1].notional[sub.name]
            y_price = irr(cf_sub, face_sub * issue_price / 100.0)
            L.append("\n> **发行价口径说明**：次级档发行结果公告的实际发行价为 **{:g} 元/百元面值**、"
                     "票面「不适用」（无固定票面，不等于 0% 固定票面）。上面的 **{}** 是按"
                     "**面值 100 元投入**的模型收益率；同一现金流若按实际发行价 {:g} 元投入，"
                     "投资者 IRR 为 **{}**，相差约 {:.2f} 个百分点。两者都不是市场报价，"
                     "该差异不改变资产池现金流与分层厚度结论。\n".format(
                         issue_price, pct(sub_yield_high), issue_price, pct(y_price),
                         abs(sub_yield_high - y_price) * 100))
    else:
        L.append("\n> **次级档的实现收益率只能给条件区间，给不出点估计。** 说明书的分配顺序末端是"
                 "「先支付后端服务报酬，再由次级取得剩余收益」，即次级拿到的是扣完后端报酬之后的"
                 "余额；而后端报酬的计算方式由《收费文件》约定，该文件不公开。取后端报酬占期末剩余"
                 "的 0% 与 100% 两种极端，得到本单次级收益率的区间 **{} ~ {}**；"
                 "在其他模型假设不变的前提下，区间内的取值由那份不公开的收费文件决定，"
                 "因此这只是**条件区间**，两者都不是市场报价，也不构成对真实次级收益的估计。\n".format(
                     pct(sub_yield_low), pct(sub_yield_high)))

    L.append("\n## 六、厚度反解 vs 披露结构\n")
    L.append("反解问题：在极端情景下，次级档最薄做到多少，其余各档仍不违约？\n")
    disc = case.get("disclosed_support", {})
    base_loss = summaries[0]["净损失率"]
    floor_hit = min_sub is not None and min_sub <= 0.006
    min_sub_txt = "≤0.5%（触及搜索下界）" if floor_hit else (pct(min_sub, 2) if min_sub else "超出上限")
    rows = [
        ["反解最小次级厚度（不违约下限）", min_sub_txt, "压力测试口径"],
        ["极端情景净损失", pct(sev_loss), "见第二节"],
        ["基准情景净损失", pct(base_loss), "见第二节"],
        ["实际次级厚度", pct(sub.share, 1), "{}档，披露值".format(sub.name)],
        ["实际厚度 ÷ 极端净损失", f"{sub.share / sev_loss:.2f}x" if sev_loss else "—", "压力口径覆盖倍数"],
        ["实际厚度 ÷ 基准净损失", f"{sub.share / base_loss:.2f}x" if base_loss else "—", "预期损失口径覆盖倍数"],
    ]
    for t in tranches[:-1]:
        v = disc.get(t.name)
        if v is not None:
            rows.append([f"{t.name} 的披露信用支持", pct(v, 1),
                         "联合资信评级报告披露（含超额抵押）"])
    L.append(md_table(["项目", "数值", "口径"], rows))

    if min_sub:
        L.append("\n" + thickness_gap_sentence(min_sub, sub.share,
                                               scenario_metrics[-1], tranches))
    if floor_hit:
        L.append("\n> 注：本次反解命中搜索下界，结果应读作「不超过该值」的下界估计，"
                 "而非精确反解值。\n")

    L.append("\n> **反解目标的边界（务必与评级机构目标区分）**：本项目的反解目标是考察"
             "在**同一个统一极端压力情景下保护全部优先档**需要多少次级支持，"
             "且安全判定只检查各档本金是否足额偿付，不检查利息是否按期足额支付。"
             "评级机构按**各档目标信用等级分别**做压力测试：联合资信图表20 显示鼎柚 AAAsf "
             "情景下优先A 足额偿付、优先B/C 本金不能全部偿付，图表21 显示够花 AAAsf 情景下"
             "优先A/B 均足额偿付，这与各档目标评级相符，不构成评级设计失败。"
             "因此反解下限与市场实际厚度之间的差距是**自定义结构目标下的条件对照**，"
             "不能直接解释为真实产品的信用支持不足。反解值本身已代回完整压力情景做反向验证："
             "报告值 {} 代回后各优先档未偿本金为 0 元，而把展示值调低 0.01 个百分点"
             "即重新出现未偿本金，因此对外报出的是「代回就安全」的向上取整值，"
             "不是四舍五入后的近似（见 `tests/test_smoke.py`）。\n".format(min_sub_txt))

    L.append("\n## 七、触发机制\n")
    pm = case["structure"].get("pay_mode")
    L.append("分配方式：`{}`。{}".format(
        pm,
        "所有本金优先偿付优先A，A 清零后依次轮到 B、C，次级最后——"
        "因此本单**在顺序偿付条款下，加速清偿不改变瀑布的分配顺序**，"
        "但有两项可量化后果：①「持续购买终止、提前进入摊还期」；"
        "②「次月起停止支付次级期间收益，剩余资金转入本金账户」"
        "（两份发行说明书一致规定：仅在未发生加速清偿时才继续分配次级期间收益）。"
        if pm == "sequential" else
        "循环期内各档按比例受偿本金，一旦触发加速清偿即转为顺序偿付——"
        "此时加速清偿对优先档是实质保护。"))

    if tr:
        L.append("\n判定的条件分两类，后果不同：\n")
        rows = []
        for code, label in [("CDR", "累计违约率突破阈值"),
                            ("SENIOR_INTEREST_SHORTFALL", "优先档利息未足额偿付"),
                            ("SENIOR_PRINCIPAL_OVERDUE", "优先档本金未按期足额分配"),
                            ("SERVICER_DEFAULT", "贷款服务机构解任事件"),
                            ("SERVICER_FAILURE", "后备贷款服务机构缺位"),
                            ("SPONSOR_INSOLVENCY", "发起机构/委托人丧失清偿能力"),
                            ("DOC_TERMINATION", "交易文件终止、无效或不可主张权利")]:
            from abs.trigger import CONDITION_KINDS, KIND_CONSEQUENCES, KIND_LABELS
            k = CONDITION_KINDS[code]
            if code == "CDR":
                how = "模型判定（阈值 首年 {} / 之后 {}）".format(
                    pct(tr.get("cdr_first_year", 0.05), 0),
                    pct(tr.get("cdr_after_first_year", 0.08), 0))
            elif code == "SENIOR_INTEREST_SHORTFALL":
                how = "模型判定（取瀑布欠付利息余额）"
            elif code == "SENIOR_PRINCIPAL_OVERDUE":
                how = ("模型判定（鼎柚(129)(f) 逐单开启）"
                       if tr.get("principal_overdue_enabled", False) else
                       "实现但本单不启用（够花 (130) 无此条款，按原件关闭）")
            else:
                how = "情景开关（{}）".format(
                    "已注入" if code in (tr.get("flags") or {}) else "未注入")
            rows.append([code, label, KIND_LABELS[k], how, KIND_CONSEQUENCES[k]])
        L.append(md_table(["条件代号", "条款内容", "分类", "本模型处理", "后果"], rows))
        L.append("\n> 关键区别：只有**加速清偿事件**会终止持续购买。违约事件的后果是"
                 "全部证券本息立即到期应付，它不会让已经进入摊还期的交易再加速一次。"
                 "早期版本把两类条件混在一起，导致「优先A本金逾期」也去截断循环期，已修正。\n")
    else:
        L.append("\n- 触发阈值：累计核销率 > {}（未启用多条件触发，退回单一阈值口径）".format(
            pct(case["structure"].get("trigger_cdr", 0.06), 1)))
    L.append("\n各情景的加速清偿后果：\n")
    for s, r in zip(case["scenarios"], results):
        cap = getattr(r[1], "revolving_cap", None)
        m = r[1].accel_month
        L.append("- {}：{}".format(
            s["label"],
            "第 {} 个月触发加速清偿，持续购买终止，循环期由 {} 个月缩短至 {} 个月".format(
                m, pool.revolving_months, cap)
            if (m and cap is not None) else
            ("第 {} 个月触发加速清偿".format(m) if m else "未触发加速清偿")))

    if counterfactual:
        L.append("\n### 加速清偿的效果：与「不截断循环期」对照\n")
        L.append("把同一个情景在「条款存在但不执行」下重跑一遍，两者的差就是这项机制的实际价值：\n")
        rows = []
        for label, (cf_sum, cf_metrics) in counterfactual.items():
            idx = [s["label"] for s in case["scenarios"]].index(label)
            cur_sum = summaries[idx]
            cur_metrics = results[idx][2]
            rows.append([
                label,
                "{} → {}".format(pct(cf_sum["累计核销率"]), pct(cur_sum["累计核销率"])),
                "{} → {}".format(pct(cf_sum["净损失率"]), pct(cur_sum["净损失率"])),
                "{} → {}".format(pct(cf_metrics[0]["本金损失率"]), pct(cur_metrics[0]["本金损失率"])),
                "{} → {}".format(cf_sum["存续月数"], cur_sum["存续月数"]),
            ])
        L.append(md_table(["情景", "累计核销率", "净损失率", "优先A本金损失率", "池存续月数"], rows))
        gain = []
        for label, (cf_sum, cf_metrics) in counterfactual.items():
            idx = [s["label"] for s in case["scenarios"]].index(label)
            cur = summaries[idx]["净损失率"]
            gain.append(f"{label} {(cf_sum['净损失率'] - cur) * 100:.2f}pp")
        L.append("\n不加速相对加速多亏的净损失率：{}。加速清偿的作用不是「让优先档不亏」，"
                 "而是**在损失继续累积之前把资产池关掉**——循环期越短，同一笔本金重复暴露于违约的次数越少，"
                 "因此累计核销率下降，优先档的受偿来源也随之提前锁定。\n".format("；".join(gain)))

    L.extend(servicer_section(case, pool, tranches))

    L.append("\n## 八、假设与局限\n")
    is_gouhua = str(case.get("case_id", "")).startswith("gouhua")
    L.append("1. **期限口径**：联合资信图表17/18 已直接披露评级模型使用的持续购买期"
             "（鼎柚 8 个月 / 够花 6 个月）与摊还期（鼎柚 13 个月 / 够花 **28 个月**），"
             "综合费率、税率、压力调整系数亦为披露值，不再是「未取到具体数字」。"
             + ("本单 `amort_months=37` 是按持续购买终止日至次级预期到期日推算的证券存续期，"
                "与评级模型摊还期 28 个月口径不同，已在 `cases/README.md` 与第一节来源列说明；"
                if is_gouhua else "鼎柚按日期推算的 13 个月与评级模型摊还期一致；")
             + "模型终点由队列寿命与回收尾期决定，`amort_months` 不限制现金流长度，"
               "把它改成 1 个月试算两单结果均不变，属只读参考参数。")
    L.append("2. 循环期按队列推演，购买额 = 当月可用于购买的资金 × 购买率，并以本金分账户"
             "余额封顶；未刻画资产置换质量下降与合格资产不足。循环期不分配本金，收入分账"
             "剩余转入本金账户用于持续购买，期末释放给次级。购买率分母按现行 V4 p.10"
             "「当月可用于购买的资金」实现（含上期本金账户留存与收入账户转入）；V3 的"
             "「上月」表述仅作版本沿革，见 `docs/purchase-base.md` 第一节。")
    if is_gouhua:
        L.append("3. 联合资信够花图表18 披露的持续购买期为**按月付息不还本**；本模型按月计息"
                 "并当月支付，与该付息频率一致，但循环期本金账户的处理仍按队列近似，"
                 "未刻画逐笔支付日日历。")
    else:
        L.append("3. 真实交易在循环期按季付息，本模型按月计息并当月支付，会小幅高估优先档现金流的时间价值。")
    L.append("4. 核销率按评级方法 p.5 取**累计终身口径**（`核销率 = 逾期 90 天后仍未偿还的未偿本金余额 / "
             "静态池初始放款金额`）。实现上是**总量锁定 + 时序分配**：每个队列的终身核销总量固定为 "
             "`face × 最终压力核销率`，ramp 与账龄曲线只决定在哪几个月确认，不改变总量。"
             "**核销率乘在什么基数上（仅初始池，还是初始池 + 持续购买）公开文件未说明**，"
             "本模型取后者；披露结果隐含的净损失更接近前者，这一条是当前最大的口径不确定性，"
             "详见 `docs/loss-conservation.md` 第七节。账龄曲线仍作为敏感性开关保留，基准不启用"
             "（见 `docs/inflow-calibration.md` 第五节）。")
    L.append("5. 摊还期本金分配已按两单披露建模为按月过手；鼎柚摊还期首个支付日只付息不还本"
             "亦已实现。模型清偿月与披露预期到期日仍有 1–2 个月差异，公开数据不足以在月度"
             "队列近似、支付日日历和逐笔期限分布之间分解该偏差，因此保留为 GAP。")
    L.append("6. **次级收益口径按交易文件分别处理。** 鼎柚的本金分配顺序在偿还次级本金后先支付"
             "贷款服务机构后端服务报酬，再将剩余资金分给次级；其计算算法由《收费文件》约定且未公开，"
             "因此仅报告 0% 与 100% 抽取边界形成的条件区间。够花的公开分配顺序没有后端服务报酬科目，"
             "偿还次级本金后的剩余资金全部作为次级收益，因此按 `excess_sweep=0` 报告条件性模型点估计，"
             "不再套用 0%–100% 区间。上述点估计或区间均不是市场报价。")
    L.append("7. 核销后回收率取自**对应产品中债资信评级报告表15披露的压力测试基准假设**"
             "（本单 {:.2f}%），属评级机构的建模假设，不代表本期资产池已经实际实现的回收率；"
             "披露的 6 个月「回收周期」在本模型中被**映射**为核销后回收款固定滞后 6 个月，"
             "原件并无「回收滞后」一词。基准把回收款放在第 6 月一次性到账；"
             "`recovery_distribution` 支持按月分布，但公开文件没有给出分布形状，"
             "任何非空取值都是本项目显式建模假设，只用于第二节之三的敏感性分析。\n"
             .format(pool.recovery_rate * 100))
    L.append("8. 票面为发行结果的实际值（`mode: fixed`），不再由模型反解——面值发行下反解票面是循环论证，"
             "详见 `docs/param-calibration.md`。")
    L.append("9. 税率 3.26% 为评级报告披露值。公开交易文件显示，计税收入不只可能包含合同利息，"
             "还包括具有利息性质的手续费、罚息、复利、违约金/滞纳金、违约贷款相关收入、信托账户"
             "利息和合格投资收益等。但公开文件未披露上述组成项的逐月金额，因此模型暂以"
             "「合同利息 × 3.26%」作语义映射，该实现不能复现评级报告披露税费，差额保留为 GAP。"
             "未计入流动性溢价、中介发行费用与外部增信。")
    L.append("10. 联合资信方法 p.7 还有一条**未建模**的兜底条款：「对最大核销率设定了一个最低值，"
             "当基准情景核销率乘上相应乘数后小于该最低值时，要以该最低值作为最大核销率」。"
             "该方法表未披露最低值本身；两单项目评级报告已经直接披露最终压力核销率 17.27% 和"
             "29.10%，模型不再通过评级方法表反推最低值。"
             + ((case.get("rating_benchmark") or {}).get("co_rounding_note") or "")
             + "对于未披露最终压力参数的新案例，该最低值无法由公开资料实现，明确标记为 GAP。")
    L.append("11. **「二之二」对表那一栏统一在「不截断循环期」口径下进行**，以便与披露值可比；"
             "第二节情景表与第七节则保留触发反馈（加速清偿→停止持续购买）。两单与披露持续购买"
             "支出的接近方向并不一致：鼎柚更接近未截断模型，够花更接近截断模型。公开文件未披露"
             "压力测试中触发事件的判定时点与逐月迭代顺序，因此本报告只列两种口径的数值对照，"
             "**不据此认定评级机构是否叠加了触发反馈**；该差异本身已列入 GAP 分析。")
    return "\n".join(L)


def run_one(case_path, out_dir, quiet=False):
    with open(case_path, encoding="utf-8") as f:
        case = json.load(f)
    pool = Pool.from_dict(case["pool"])
    tranches = [Tranche.from_dict(t) for t in case["tranches"]]
    structure = case.get("structure", {})
    scenarios = case["scenarios"]
    vintage = vintage_from_dict(case.get("vintage"))
    terms = TriggerTerms.from_dict(case.get("triggers"))

    # P2-3：分层占比与披露超额抵押率（oc_rate）的一致性断言。
    # 1 − Σshare 是「资产池初始余额中没有被证券覆盖的部分」，应等于披露 OC 率。
    # 容差 5e-6：分层占比只保留六位小数（鼎柚 1−Σshare=0.002121 vs 披露 0.002122）。
    computed = case.get("computed") or {}
    oc_rate = computed.get("oc_rate")
    if oc_rate is not None:
        implied_oc = 1.0 - sum(t.share for t in tranches)
        if abs(implied_oc - float(oc_rate)) > 5e-6:
            raise ValueError(
                "{}: 分层占比隐含 OC {:.9f} 与披露 oc_rate {:.9f} 不一致（容差 5e-6）".format(
                    case.get("case_id", "case"), implied_oc, float(oc_rate)))

    rows0 = build_schedule(pool, vintage=vintage)
    solve_coupons(rows0, pool.balance, tranches, structure.get("pay_mode", "sequential"),
                  structure.get("trigger_cdr", 0.06), terms)

    results, summaries = [], []
    for s in scenarios:
        r = run_scenario(pool, tranches, structure, s, vintage, terms)
        ok, gap = check_conservation(r[0], r[1])
        results.append(r)
        summaries.append(summarize_pool(r[0], pool))
        if not quiet:
            print(f"[守恒] {s['label']}: {'通过' if ok else '失败'}（残差 {gap:.2f}）")

    # 反事实：触发条件存在但不执行（不截断循环期），用于量化加速清偿的效果
    counterfactual = {}
    for s, r in zip(scenarios, results):
        if getattr(r[1], "revolving_cap", None) is None:
            continue
        rr = run_scenario(pool, tranches, structure, s, vintage, terms,
                          stop_revolving=False)
        counterfactual[s["label"]] = (summarize_pool(rr[0], pool), rr[2])

    cid = case.get("case_id", "case")
    write_schedule_csv(os.path.join(out_dir, f"{cid}_schedule.csv"), results[0][0])

    # 厚度反解：每个候选厚度都重跑完整压力情景。
    # 早期版本在「已算好的极端情景现金流」上只重跑瀑布，厚度改变后证券利息成本、
    # 持续购买可用资金与压力票面都没有重算，导致反解值代回完整模型后优先档仍
    # 出现本金损失（自证失败）。这里通过 evaluator 让候选厚度走完整 run_scenario，
    # 同时保留原分层占比之和（鼎柚 0.997879 的超额抵押不能被抹掉）。
    from abs.structure import _build as _rebuild_tranches
    sev_sc = scenarios[-1]
    total_share = sum(t.share for t in tranches)

    def _eval_sub(s):
        tr_s = _rebuild_tranches(tranches, s, total_share)
        return run_scenario(pool, tr_s, structure, sev_sc, vintage, terms)[1]

    min_sub, _ = min_subordination(results[-1][0], pool.balance, tranches,
                                   structure.get("pay_mode", "sequential"),
                                   structure.get("trigger_cdr", 0.06), terms=terms,
                                   evaluator=_eval_sub)
    # 二分返回的是最后一个安全值，但报告只显示两位小数百分比（0.01pp）。
    # 若直接向下截断，老师拿展示值代回会重现优先档损失。对外口径统一向上
    # 取整到 0.01pp，保证「报告写多少，代回就安全多少」。
    if min_sub is not None:
        min_sub = math.ceil(min_sub * 10000) / 10000

    # 次级收益率的上下界：后端服务报酬占期末剩余 100% / 0%
    rows_b = results[0][0]
    res_hi = run_waterfall(rows_b, pool.balance, tranches, structure.get("pay_mode", "sequential"),
                           structure.get("trigger_cdr", 0.06), terms, excess_sweep=0.0)
    res_lo = run_waterfall(rows_b, pool.balance, tranches, structure.get("pay_mode", "sequential"),
                           structure.get("trigger_cdr", 0.06), terms, excess_sweep=1.0)
    sub_yield_high = tranche_metrics(res_hi, tranches[-1])["实现收益率"]
    sub_yield_low = tranche_metrics(res_lo, tranches[-1])["实现收益率"]
    # P1-6：够花的公开分配顺序没有后端服务报酬科目，撤销 0%–100% 区间，
    # 只按 excess_sweep=0 报条件性模型点估计（不是市场报价）。
    sub_yield_mode = structure.get("sub_yield_mode", "interval")
    if sub_yield_mode == "point":
        sub_yield_low = None

    report = build_report(case, pool, tranches, results, summaries, min_sub,
                          counterfactual, sub_yield_low, sub_yield_high,
                          sub_yield_mode=sub_yield_mode)
    md_path = os.path.join(out_dir, f"{cid}_report.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(report)

    if not quiet:
        print("反解票面：" + "，".join(f"{t.name} {t.coupon*100:.2f}%" for t in tranches if t.mode == "solve"))
        print(f"[厚度] 极端情景最小次级厚度 {pct(min_sub) if min_sub else '—'}（实际 {pct(tranches[-1].share, 1)}）")
        for s, r in zip(scenarios, results):
            print(f"\n== {s['label']} ==")
            for m in r[2]:
                print(f"  {m['档位']:<4} {m['发行规模(亿元)']:.2f}亿 票面 {pct(m['票面利率'])} "
                      f"实现 {pct(m['实现收益率'])} WAL {m['加权平均期限(年)']:.2f}y 损失 {pct(m['本金损失率'])}")
        print("\n报告：" + md_path)

    return {"case": case, "pool": pool, "tranches": tranches, "results": results,
            "summaries": summaries, "min_sub": min_sub, "report": md_path}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="cases/dingyou_2025_3.json")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--out", default="output")
    args = ap.parse_args()

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(root, args.out)
    os.makedirs(out_dir, exist_ok=True)

    if args.all:
        paths = sorted(glob.glob(os.path.join(root, "cases", "*.json")))
        outs = [run_one(p, out_dir, quiet=True) for p in paths]
        print("=" * 78)
        print("横向对比")
        print("=" * 78)
        for o in outs:
            c, p = o["case"], o["pool"]
            print(f"\n{c['case_name']}")
            print(f"  收益率 {pct(p.annual_yield)}   核销率 {pct(p.charge_off_rate)}   "
                  f"月还款率 {pct(p.monthly_repayment_rate)}   极端净损失 {pct(o['summaries'][-1]['净损失率'])}")
            print(f"  实际次级厚度 {pct(o['tranches'][-1].share, 1)}   反解最小厚度 "
                  f"{pct(o['min_sub']) if o['min_sub'] else '—'}")
            for m in o["results"][0][2]:
                print(f"    {m['档位']:<4} 占比 {pct(m['占比'], 1):>7} 票面 {pct(m['票面利率']):>6} "
                      f"实现 {pct(m['实现收益率']):>7} WAL {m['加权平均期限(年)']:.2f}y")
        print("\n报告目录：" + out_dir)
    else:
        p = args.case if os.path.isabs(args.case) else os.path.join(root, args.case)
        run_one(p, out_dir)


if __name__ == "__main__":
    main()
