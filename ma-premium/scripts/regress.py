"""并购交易规模驱动因素回归。

研究问题
--------
在公开可得的并购事件层面数据约束下，哪些交易特征能解释交易规模？

因变量
------
log(交易金额，万元) —— 交易规模的可核验代理。
**注意**：这不是学术文献里的"并购溢价率"（(交易价−标的净资产)/净资产）。
免费公开源没有标的净资产，无法构造真溢价率。这一限制本身是本项目的核心 GAP，
在 docs/quantified-gap.md 中量化。本回归用于验证"公开数据能支持到哪一步"。

驱动因素（全部来自东财并购重组库，可回溯到原始公告）
--------------------------------------------------
    log_stake   : ln(收购股权比例)，控制交易规模的结构性部分
    related     : 是否关联交易（明细接口 SFGL）
    cash        : 支付方式是否现金（明细接口 METHODPAY，仅抽样子集有）
    completed   : 是否实施完成（列表 JD）
    board_sh/sz : 上交所/深证主板虚拟变量（基准=其他板块）
    year_*      : 年份固定效应（基准=2015）

识别局限
--------
1. 样本是"披露过的并购事件"，存在选择偏差（未披露/终止早期的不在样本里）。
2. 缺买方财务特征（ROA、现金流、杠杆、市值）、标的财务特征——这是与 CSMAR/Wind
   文献标准配置的最大差距。
3. log_stake 与 log(deal_value) 有机械相关：交易金额本就随收购比例放大，
   因此该系数只作控制，不解释因果。

用法
----
    python scripts/regress.py
    python scripts/regress.py --min-year 2018 --top 2000
"""

import argparse
import csv
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from abs.ols import ols, cluster_robust  # noqa: E402

CSV = os.path.join(ROOT, "data", "events.csv")
OUT = os.path.join(ROOT, "output")


def load(min_year=2015, max_events=None, completed_only=False):
    rows = []
    with open(CSV, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            try:
                v = float(r["deal_value_wan"])
                stake = float(r["stake_pct"]) if r["stake_pct"] else None
            except ValueError:
                continue
            y = int((r["ann_date"] or "0000")[:4])
            if y < min_year or v <= 0:
                continue
            if completed_only and "完成" not in r["progress"]:
                continue
            if stake is not None and (stake <= 0 or stake > 100):
                stake = None
            r["_v"] = v
            r["_stake"] = stake
            r["_year"] = y
            rows.append(r)
    if max_events:
        rows = rows[:max_events]
    return rows


def build(rows):
    """构造 y / X / names / 聚类组。样本按 listwise deletion 对齐。"""
    ys, Xs, names, groups, used = [], [], [], [], []

    years = sorted({r["_year"] for r in rows})
    for r in rows:
        # 聚类层级用"收购方"，不用"年份"：按年份 FE 回归若再按年份聚类，
        # 组内年份虚拟变量是常数，聚类得分可完全预测 -> SE=0、t=∞（不可识别）。
        # 按收购方聚类允许同一收购方多次并购的残差相关，是事件研究的常规做法。
        stake = r["_stake"]
        if stake is None:
            continue          # 股权比例缺失：无法控制交易结构
        y = math.log(r["_v"])
        x = [
            math.log(stake),
            1.0 if r["related_party"] == "是" else 0.0,
            1.0 if "完成" in r["progress"] else 0.0,
            1.0 if r["market"] == "sh" else 0.0,
            1.0 if r["market"] in ("szzb", "szcy", "sz") else 0.0,
        ]
        nm = ["log_stake", "related", "completed", "exchange_sh", "exchange_sz"]
        for yy in years[1:]:                       # 基准年 = 最早一年
            x.append(1.0 if r["_year"] == yy else 0.0)
            nm.append("year_{}".format(yy))
        ys.append(y); Xs.append(x); names = nm
        groups.append(r["acquirer_code"] or r["acquirer"] or "NA")
        used.append(r)
    return ys, Xs, names, groups, used


def describe(rows):
    vals = sorted(r["_v"] for r in rows)
    n = len(vals)
    q = lambda p: vals[min(n - 1, int(p * n))]
    stakes = [r["_stake"] for r in rows if r["_stake"] is not None]
    counts = {}
    for r in rows:
        counts[r["progress"]] = counts.get(r["progress"], 0) + 1
    return [
        ["样本量", n],
        ["交易金额中位数（万元）", "{:,.0f}".format(q(0.5))],
        ["交易金额均值（万元）", "{:,.0f}".format(sum(vals) / n)],
        ["交易金额 P10 / P90（万元）", "{:,.0f} / {:,.0f}".format(q(0.1), q(0.9))],
        ["股权比例中位数（%）", "{:.2f}".format(sorted(stakes)[len(stakes) // 2])],
        ["年份范围", "{}–{}".format(min(r["_year"] for r in rows),
                                    max(r["_year"] for r in rows))],
        ["进度分布", "；".join("{}={}".format(k, v)
                            for k, v in sorted(counts.items(),
                                               key=lambda x: -x[1])[:5])],
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-year", type=int, default=2015)
    ap.add_argument("--top", type=int, default=None)
    ap.add_argument("--completed-only", action="store_true")
    a = ap.parse_args()

    rows = load(a.min_year, a.top, a.completed_only)
    print("=" * 72)
    print("描述性统计（公开可得字段）")
    print("=" * 72)
    for k, v in describe(rows):
        print("{:<28s} {}".format(k, v))

    y, X, names, groups, used = build(rows)
    print("\n回归样本 N = {}（股权比例缺失 {} 条已剔除）".format(
        len(used), len(rows) - len(used)))

    print("\n" + "=" * 72)
    print("模型 1：OLS + 异方差稳健标准误（HC1）")
    print("=" * 72)
    m1 = ols(y, X, names)
    print(m1.summary())

    print("\n" + "=" * 72)
    print("模型 2：按收购方聚类的稳健标准误（同收购方多次并购允许残差相关）")
    print("=" * 72)
    m2 = cluster_robust(y, X, names, groups)
    print(m2.summary())

    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "regression_results.csv"), "w",
              newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["模型", "变量", "系数", "HC1稳健SE", "t", "p",
                    "收购方聚类SE", "t_聚类", "p_聚类"])
        for nm, b, se, t, p, se2, t2, p2 in zip(
                names, m1.beta[1:], m1.se[1:], m1.tvals[1:], m1.pvals[1:],
                m2.se[1:], m2.tvals[1:], m2.pvals[1:]):
            w.writerow(["log(交易金额)", nm,
                        "{:.6f}".format(b), "{:.6f}".format(se),
                        "{:.3f}".format(t), "{:.4f}".format(p),
                        "{:.6f}".format(se2), "{:.3f}".format(t2),
                        "{:.4f}".format(p2)])
    print("\n结果已写入 output/regression_results.csv")


if __name__ == "__main__":
    main()
