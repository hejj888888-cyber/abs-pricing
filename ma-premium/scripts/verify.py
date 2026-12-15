"""数据质量核验：去重、字段完整率、量纲、日期范围、描述性统计。

用法：python scripts/verify.py
输出：output/verify_report.md
"""

import csv
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV = os.path.join(ROOT, "data", "events.csv")
OUT = os.path.join(ROOT, "output", "verify_report.md")


def main():
    with open(CSV, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    n = len(rows)
    ids = [r["event_id"] for r in rows]
    years = [int((r["ann_date"] or "0000")[:4]) for r in rows]
    # 描述性金额统计限定人民币：原始金额按各交易原币记录，混合币种没有可比性。
    # 回归样本同样限定人民币（见 regress.py），这里与看板展示保持一致。
    vals = []
    for r in rows:
        if r.get("currency") != "人民币":
            continue
        try:
            v = float(r["deal_value_wan"])
        except (ValueError, TypeError):
            continue
        if v > 0:
            vals.append(v)

    def rate(col):
        return sum(1 for r in rows if r.get(col)) / n * 100 if n else 0

    lines = [
        "# 并购事件库：数据质量核验",
        "",
        "数据源：东方财富数据中心并购重组库（免费公开结构化接口）",
        "采集脚本：`scripts/fetch_events.py`，每条记录带 `source_url` 可回到原始页面复核。",
        "",
        "## 一、规模与范围",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        "| 总记录数 | {:,} |".format(n),
        "| 唯一 event_id | {:,} |".format(len(set(ids))),
        "| 重复记录 | {:,} |".format(n - len(set(ids))),
        "| 日期范围 | {} — {} |".format(min(r["ann_date"] for r in rows),
                                        max(r["ann_date"] for r in rows)),
        "| 人民币记录且金额 > 0 | {:,} |".format(len(vals)),
        "| 人民币交易金额中位数（万元） | {:,.2f} |".format(sorted(vals)[len(vals) // 2]),
        "",
        "> 原始金额按交易原币记录，非人民币记录不参与金额统计。个别人民币记录存在金额单位异常，"
        "因此不展示最大值；回归样本另按股权比例缺失进一步剔除。",
        "",
        "## 二、字段完整率",
        "",
        "| 字段 | 完整率 | 说明 |",
        "|---|---:|---|",
    ]
    for c, note in [("ann_date", "首次公告日"), ("acquirer", "收购方简称"),
                    ("target", "标的名称"), ("deal_value_wan", "交易金额"),
                    ("stake_pct", "收购股权比例"), ("progress", "进度"),
                    ("transfer_method", "转让方式"), ("market", "市场板块"),
                    ("related_party", "是否关联（抽样明细）"),
                    ("payment_method", "支付方式（抽样明细）"),
                    ("source_url", "可核验来源链接")]:
        lines.append("| `{}` | {:.1f}% | {} |".format(c, rate(c), note))

    prog = Counter(r["progress"] for r in rows)
    lines += ["", "## 三、交易进度分布", "", "| 进度 | 数量 | 占比 |",
              "|---|---:|---:|"]
    for k, v in prog.most_common(8):
        lines.append("| {} | {:,} | {:.1f}% |".format(k or "(空)", v, v / n * 100))

    yr = Counter(years)
    lines += ["", "## 四、年度分布", "", "| 年份 | 数量 |", "|---|---:|"]
    for k in sorted(yr):
        lines.append("| {} | {:,} |".format(k, yr[k]))

    lines += ["", "## 五、已知限制", "",
              "1. **统一口径的溢价率分母不可得**：无结构化净资产/评估值字段；600 条明细中 `JYJJ` 命中 22 条、`OBJDETAILS` 命中 159 条（72 条可抽出金额），但口径不一致、无法批量构造分母。见 `docs/quantified-gap.md` 第一节。",
              "2. 关联交易/支付方式字段来自 600 条明细抽样，覆盖率为抽样率，非全量。",
              "3. 交易金额币种混合（人民币/港元/美元），`currency` 字段保留，回归样本",
              "   默认只用人民币（`TJEBZH=CNY`），避免量纲混淆。",
              "4. 事件为「曾披露」，不是「已完成」全样本；`progress` 字段保留以便筛选。",
              ""]

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("[verify] {} rows -> {}".format(n, OUT))


if __name__ == "__main__":
    main()
