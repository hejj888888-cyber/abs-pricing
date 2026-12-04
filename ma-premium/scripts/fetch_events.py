"""并购事件采集器：东方财富数据中心并购重组库（免费公开接口）。

数据源
------
列表接口：https://datacenter-web.eastmoney.com/api/data/v1/get
    reportName = RPTA_WEB_BGCZMX   （数据中心 → 并购重组）
明细接口：同 URL
    reportName = RPTA_WEB_BGCZ_BDXQ（按 MXID 取标的详情、支付方式、关联关系）

两个接口都是网页本身调用的结构化 JSON 接口，不是爬虫抓 HTML，字段可核验：
每条记录带首次公告日、证券代码、交易金额，可回到巨潮/交易所原始公告复核。

采集范围
--------
A 股股权类并购，首次公告日 2015-01-01 ~ 2025-12-31，交易金额 > 1000 万元。
排除资产类（土地、设备等）与金额未披露的交易——它们没有"标的公司"可供对表。

用法
----
    python scripts/fetch_events.py                 # 全量列表 + 抽样明细
    python scripts/fetch_events.py --list-only     # 只抓列表
    python scripts/fetch_events.py --max-pages 5   # 试跑（限制页数）
    python scripts/fetch_events.py --detail-n 300  # 明细抽样条数

断点续传：每页落盘到 data/raw/page_*.json，重跑时跳过已存在页。
"""

import argparse
import csv
import json
import os
import random
import time
import urllib.parse
import urllib.request

BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Referer": "https://data.eastmoney.com/bgcz/",
}
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RAW = os.path.join(ROOT, "data", "raw")
DATA = os.path.join(ROOT, "data")

FILTER = ("(JYJE>1000)(OBJTYPE=\"股权\")"
          "(SCGGRQ>='2015-01-01')(SCGGRQ<='2025-12-31')")

# 列表接口字段 → 本库统一字段名（保留原始名的同时给可读名）
LIST_FIELDS = [
    "MXID", "H_COMNAME", "G_GOMNAME", "S_COMNAME", "SCODE", "SNAME",
    "ZRBL", "OBJTYPE", "JYJE", "JD", "ZRFS", "SCGGRQ", "ANNOUNDATE",
    "BZNAME", "TJEBZH", "MKT", "REORGANIZECODE",
]


def fetch(params, retries=3, sleep=0.6):
    """带重试的 GET，返回解析后的 JSON。"""
    url = BASE + "?" + urllib.parse.urlencode(params)
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:                      # noqa: BLE001 - 网络重试
            last = e
            time.sleep(sleep * (i + 1))
    raise RuntimeError("fetch failed: {} ({})".format(url[:120], last))


def fetch_list(max_pages=None):
    """抓列表，逐页落盘，支持断点续传。返回 (页数, 总条数)。"""
    os.makedirs(RAW, exist_ok=True)
    p = dict(columns="ALL", reportName="RPTA_WEB_BGCZMX", source="WEB",
             pageNumber=1, pageSize=500, sortColumns="SCGGRQ",
             sortTypes="-1", filter=FILTER)
    d = fetch(p)
    res = d.get("result") or {}
    total, pages = int(res.get("count") or 0), int(res.get("pages") or 0)
    print("[list] count={} pages={}".format(total, pages))
    if max_pages:
        pages = min(pages, max_pages)

    for n in range(1, pages + 1):
        path = os.path.join(RAW, "page_{:04d}.json".format(n))
        if os.path.exists(path):
            continue
        q = dict(p, pageNumber=n)
        d = fetch(q)
        rows = ((d.get("result") or {}).get("data")) or []
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        if n % 10 == 0 or n == pages:
            print("[list] page {}/{} done".format(n, pages))
        time.sleep(0.35)
    return pages, total


def read_list():
    rows = []
    for fn in sorted(os.listdir(RAW)):
        if not fn.startswith("page_") or not fn.endswith(".json"):
            continue
        with open(os.path.join(RAW, fn), encoding="utf-8") as f:
            rows.extend(json.load(f))
    # 按 MXID 去重（分页边界可能重复）
    seen, out = set(), []
    for r in rows:
        mid = r.get("MXID")
        if mid and mid in seen:
            continue
        seen.add(mid)
        out.append(r)
    return out


def fetch_details(rows, n=300, seed=20261117):
    """对列表做等距抽样抓明细，补齐支付方式/关联关系/标的关系。"""
    path = os.path.join(DATA, "details.json")
    cache = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)

    todo = [r for r in rows if r.get("MXID") and r["MXID"] not in cache]
    if n and len(todo) > n:
        random.seed(seed)
        todo = random.sample(todo, n)
    print("[detail] to fetch={} (cache={})".format(len(todo), len(cache)))

    for i, r in enumerate(todo, 1):
        mid = r["MXID"]
        try:
            d = fetch(dict(columns="ALL", reportName="RPTA_WEB_BGCZ_BDXQ",
                           source="WEB", filter='(MXID="{}")'.format(mid)))
            data = ((d.get("result") or {}).get("data")) or []
            cache[mid] = data[0] if data else {}
        except Exception as e:                      # noqa: BLE001
            print("[detail] skip", mid, str(e)[:60])
        if i % 25 == 0:
            print("[detail] {}/{}".format(i, len(todo)))
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
        time.sleep(0.12)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    return cache


def write_csv(rows, details):
    """落地可核验数据库 data/events.csv。"""
    cols = [
        "event_id", "ann_date", "last_ann_date", "acquirer_code", "acquirer",
        "target", "seller", "deal_value_wan", "stake_pct", "asset_type",
        "progress", "transfer_method", "currency", "market", "related_party",
        "payment_method", "target_relation", "source_url",
    ]
    out = os.path.join(DATA, "events.csv")
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            det = details.get(r.get("MXID"), {}) or {}
            w.writerow({
                "event_id": r.get("MXID", ""),
                "ann_date": (r.get("SCGGRQ") or "")[:10],
                "last_ann_date": (r.get("ANNOUNDATE") or "")[:10],
                "acquirer_code": r.get("SCODE", ""),
                "acquirer": r.get("SNAME", ""),
                "target": r.get("H_COMNAME", ""),
                "seller": (r.get("S_COMNAME") or "")[:500],
                "deal_value_wan": r.get("JYJE", ""),
                "stake_pct": r.get("ZRBL", ""),
                "asset_type": r.get("OBJTYPE", ""),
                "progress": r.get("JD", ""),
                "transfer_method": r.get("ZRFS", ""),
                "currency": r.get("BZNAME", ""),
                "market": r.get("MKT", ""),
                "related_party": det.get("SFGL", ""),
                "payment_method": det.get("METHODPAY", ""),
                "target_relation": det.get("H_PLRELA", ""),
                "source_url": ("https://data.eastmoney.com/bgcz/stock/{}-{}.html".format(
                    r.get("SCODE", ""), r.get("MXID", ""))),
            })
    print("[csv] {} rows -> {}".format(len(rows), out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=None)
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--detail-n", type=int, default=500)
    a = ap.parse_args()

    fetch_list(a.max_pages)
    rows = read_list()
    print("[list] total unique rows = {}".format(len(rows)))
    details = {} if a.list_only else fetch_details(rows, a.detail_n)
    write_csv(rows, details)


if __name__ == "__main__":
    main()
