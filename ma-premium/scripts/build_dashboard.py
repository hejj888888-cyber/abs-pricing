"""把 events.csv + 回归结果生成一个自包含的交互看板 index.html。

为什么内嵌数据：浏览器用 file:// 打开时 fetch 本地 CSV 会被 CORS 拦截，
内嵌 JSON 后双击即可用，无需起服务器。

用法：python scripts/build_dashboard.py
"""

import csv
import json
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CSV = os.path.join(ROOT, "data", "events.csv")
REG = os.path.join(ROOT, "output", "regression_results.csv")
OUT = os.path.join(ROOT, "index.html")


def load_events():
    if not os.path.exists(CSV):
        raise SystemExit("缺少 data/events.csv，请先运行 fetch_events.py")
    with open(CSV, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    # 紧凑数组编码：看板只需这些列；source_url 由 JS 端模板生成，
    # seller/last_ann_date 等长文本不进看板（完整字段仍在 events.csv）。
    # 字段顺序见 HTML_TEMPLATE 的 EV_* 常量。
    out = []
    for r in rows:
        try:
            v = float(r["deal_value_wan"])
        except (ValueError, TypeError):
            v = None
        code = r.get("acquirer_code", "")
        out.append([
            r.get("event_id", ""),          # 0 id
            (r.get("ann_date") or "")[:10], # 1 date
            code,                            # 2 acquirer_code（拼 url）
            r.get("acquirer", ""),           # 3 acq
            r.get("target", ""),             # 4 tgt
            v,                               # 5 value
            r.get("stake_pct", ""),          # 6 stake
            r.get("progress", ""),           # 7 progress
            r.get("market", ""),             # 8 market
            r.get("related_party", ""),      # 9 related
            r.get("currency", ""),           # 10 currency（回归样本筛选要用）
        ])
    return out


def load_reg():
    if not os.path.exists(REG):
        return []
    with open(REG, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def load_meta():
    """优先读 regress.py 写出的元数据，保证看板样本数/统计量与回归程序一致。"""
    path = os.path.join(ROOT, "output", "regression_meta.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def count_reg_sample(events):
    """与 regress.py 的 load()+build() 口径一致：人民币、金额>0、年份>=2015、股权比例有效。"""
    n = 0
    for e in events:
        if e[10] != "人民币":
            continue
        v = e[5]
        if v is None or v <= 0:
            continue
        if int((e[1] or "0000")[:4] or 0) < 2015:
            continue
        try:
            s = float(e[6]) if e[6] else None
        except (TypeError, ValueError):
            s = None
        if s is None or s <= 0 or s > 100:
            continue
        n += 1
    return n


def build():
    events = load_events()
    reg = load_reg()
    meta = load_meta()
    # 描述性金额统计必须限定人民币。原始金额字段按各交易原币计价，
    # 直接把美元/越南盾等与人民币混在一起取中位数和最大值没有经济含义。
    # 回归样本本来就已经限定人民币（见 regress.py / count_reg_sample），
    # 这里只把同一口径用在看板的展示层。
    valid = [e for e in events
             if e[10] == "人民币" and e[5] is not None and e[5] > 0]
    years = Counter(e[1][:4] for e in events)
    prog = Counter(e[7] for e in events)
    vals = sorted(e[5] for e in valid)
    q = lambda p: vals[min(len(vals) - 1, int(p * len(vals)))] if vals else 0
    reg_n = int(meta.get("n") or count_reg_sample(events))

    data = {
        "events": events,
        "reg": reg,
        "stats": {
            "total": len(events),
            "unique": len({e[0] for e in events}),
            "year_min": min(years) if years else "-",
            "year_max": max(years) if years else "-",
            "regN": reg_n,
            "r2": meta.get("r2"),
            "adjR2": meta.get("adj_r2"),
            "cnyN": len(vals),
            "median": q(0.5),
        },
        "yearCounts": sorted(years.items()),
        "progCounts": prog.most_common(10),
    }
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    html = HTML_TEMPLATE.replace("__DATA__", blob)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    print("[dashboard] {} events, regression N={} (meta: {}) -> {}".format(
        len(events), reg_n, "yes" if meta else "fallback", OUT))


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>并购事件库与驱动因素 · 交互看板</title>
<style>
  :root{--bg:#f7f8fa;--card:#fff;--ink:#1f2329;--sub:#646a73;--line:#e5e6eb;
        --blue:#3370ff;--blue-bg:#e8f0ff;--red:#f53f3f;--green:#00b42a;
        --amber:#ff7d00;--shadow:0 2px 8px rgba(0,0,0,.06)}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       font-size:14px;line-height:1.6}
  .wrap{max-width:1180px;margin:0 auto;padding:28px 20px 60px}
  h1{font-size:26px;margin:0 0 6px;font-weight:700}
  h2{font-size:18px;margin:0 0 14px;padding-left:10px;border-left:3px solid var(--blue)}
  .lead{color:var(--sub);margin:0 0 22px}
  .notice{background:#fff7e8;border:1px solid #ffd591;color:#874d00;
          border-radius:8px;padding:12px 16px;margin-bottom:22px;font-size:13px}
  .notice b{color:#a63d00}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
         gap:12px;margin-bottom:24px}
  .card{background:var(--card);border-radius:10px;padding:16px;box-shadow:var(--shadow)}
  .card .k{font-size:12px;color:var(--sub)}
  .card .v{font-size:24px;font-weight:700;margin-top:4px}
  .card .v small{font-size:12px;color:var(--sub);font-weight:400}
  .panel{background:var(--card);border-radius:10px;padding:20px;
         box-shadow:var(--shadow);margin-bottom:20px}
  .filters{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
  .filters label{font-size:12px;color:var(--sub);display:flex;flex-direction:column;gap:4px}
  select,input{height:34px;border:1px solid var(--line);border-radius:6px;
               padding:0 10px;background:#fff;color:var(--ink);font-size:13px;min-width:130px}
  input[type=search]{min-width:220px}
  button{height:34px;border:0;border-radius:6px;background:var(--blue);color:#fff;
         padding:0 16px;cursor:pointer;font-size:13px}
  button.ghost{background:var(--blue-bg);color:var(--blue)}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:20px}
  @media(max-width:820px){.grid2{grid-template-columns:1fr}}
  table{width:100%;border-collapse:collapse;font-size:12.5px}
  th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
  th{color:var(--sub);font-weight:600;background:#fafbfc;position:sticky;top:0}
  td.num{text-align:right;font-variant-numeric:tabular-nums}
  .scroll{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:8px}
  .tag{display:inline-block;padding:1px 7px;border-radius:10px;background:var(--blue-bg);
       color:var(--blue);font-size:11px}
  .tag.done{background:#e8ffea;color:#009a29}
  .tag.warn{background:#fff3e8;color:#d25f00}
  a{color:var(--blue);text-decoration:none}
  a:hover{text-decoration:underline}
  .sig{color:var(--red);font-weight:600}
  .gap-tbl td:first-child{font-weight:600}
  .c-gap{color:var(--red);font-weight:600}
  .c-ok{color:var(--green);font-weight:600}
  .bar{height:16px;background:var(--blue);border-radius:3px;display:inline-block;vertical-align:middle}
  .foot{color:var(--sub);font-size:12px;text-align:center;margin-top:30px}
  .cnt{color:var(--sub);font-size:12px;margin:8px 0}
</style>
</head>
<body>
<div class="wrap">
  <h1>并购事件库与驱动因素 · 交互看板</h1>
  <p class="lead">《投资银行理论与实践》期末作业 · 第二题 · 数据源：东方财富数据中心并购重组库（免费公开接口）</p>

  <div class="notice">
    <b>方法声明：</b>本次使用的公开接口<b>没有能够批量统一使用的结构化净资产字段</b>，因此<b>无法计算学术口径的并购溢价率</b>
    <code>(交易价−净资产)/净资产</code>。本项目不编造数据，把这一不可得作为核心 GAP
    量化（见下方 GAP 对照），回归因变量改用 <code>log(交易金额)</code>，明确称为<b>交易规模</b>而非"溢价代理"。
    <br><b>金额口径：</b>原始金额按交易<b>原币</b>记录，明细表逐条显示币种；金额中位数只统计
    <b>人民币记录</b>，不同币种不可直接比较。已发现个别人民币记录存在金额单位异常，
    因此不再展示未经逐笔核验的最大值。最终回归样本限定人民币且剔除股权比例缺失。
  </div>

  <div class="cards" id="cards"></div>

  <div class="panel">
    <h2>数据筛选</h2>
    <div class="filters">
      <label>年份
        <select id="fYear"><option value="">全部</option></select>
      </label>
      <label>板块
        <select id="fMarket"><option value="">全部</option></select>
      </label>
      <label>进度
        <select id="fProg"><option value="">全部</option></select>
      </label>
      <label>关联交易
        <select id="fRel"><option value="">全部</option><option value="是">是</option><option value="否">否</option></select>
      </label>
      <label>搜索收购方 / 标的
        <input type="search" id="fSearch" placeholder="输入关键词">
      </label>
      <button class="ghost" id="btnReset">重置</button>
    </div>
    <div class="cnt" id="cnt"></div>
    <div class="scroll">
      <table id="tbl">
        <thead><tr><th>公告日</th><th>收购方</th><th>标的</th><th class="num">原始金额</th>
          <th>币种</th><th class="num">股权%</th><th>板块</th><th>进度</th><th>来源</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>
    <div class="cnt" id="pg"></div>
  </div>

  <div class="grid2">
    <div class="panel">
      <h2>年度分布</h2>
      <div id="chartYear"></div>
    </div>
    <div class="panel">
      <h2>交易进度分布</h2>
      <div id="chartProg"></div>
    </div>
  </div>

  <div class="panel">
    <h2>驱动因素回归：log(交易金额)</h2>
    <p class="lead" style="margin:0 0 12px">模型因变量为交易规模（非溢价率）。HC1 = 异方差稳健标准误；聚类 = 按收购方聚类稳健标准误（同一收购方多次并购允许残差相关；不按年份聚类，因年份 FE 下年份聚类不可识别）。红色系数表示在 5% 水平显著（p&lt;0.05）。</p>
    <div class="scroll" style="max-height:none">
      <table id="regTbl">
        <thead><tr><th>变量</th><th class="num">系数</th><th class="num">HC1 SE</th><th class="num">t</th>
          <th class="num">p</th><th class="num">收购方聚类 SE</th><th class="num">t</th><th class="num">p</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="panel">
    <h2>与行业第一的 GAP 对照</h2>
    <table class="gap-tbl">
      <thead><tr><th>环节</th><th>行业第一（方法论配置）</th><th>本项目（公开事件库）</th><th>GAP</th></tr></thead>
      <tbody>
        <tr><td>事件识别</td><td>付费库全量口径未取得授权，无法核对</td><td id="gEvt">—</td><td>覆盖差无法量化</td></tr>
        <tr><td>溢价率因变量</td><td>(交易价−净资产)/净资产</td><td>拿不到统一口径分母：无结构化净资产字段；600 条明细中 JYJJ 命中 22 条、OBJDETAILS 命中 159 条（72 条含金额）</td><td class="c-gap">核心阻断</td></tr>
        <tr><td>评估方法 / 买方 / 标的财务</td><td>评估法、ROA、现金流、成长性…</td><td>无结构化字段</td><td class="c-gap">维度差</td></tr>
        <tr><td>交易条款</td><td>业绩承诺、股份/现金比例、对赌</td><td>仅支付方式文本（抽样明细）</td><td class="c-gap">部分可得</td></tr>
        <tr><td>驱动因素回归</td><td>溢价率 ~ 关联/支付/成长 + 固定效应</td><td>交易规模 ~ log(股权比例)/完成/板块 + 年份 FE；关联与支付方式因覆盖率不足未入模</td><td class="c-gap">因变量不同</td></tr>
        <tr><td>可回溯性</td><td>清洗后字段，通常无直链</td><td>每条带 source_url，可回东财原始页核对</td><td class="c-ok">本项目优势</td></tr>
      </tbody>
    </table>
  </div>

  <p class="foot">数据内嵌于本 HTML，双击即可离线打开 · 用 <code>scripts/build_dashboard.py</code> 重新生成</p>
</div>

<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const fmt = n => n==null ? '—' : Number(n).toLocaleString('zh-CN',{maximumFractionDigits:0});
const esc = s => String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

// 指标卡
(function(){
  const s=D.stats;
  const cards=[
    ['事件总数',fmt(s.total),'条股权并购'],
    ['唯一事件ID',fmt(s.unique),'去重后'],
    ['年份范围',s.year_min+'–'+s.year_max,'首次公告日'],
    ['人民币记录',fmt(s.cnyN),'金额>0，原币为人民币'],
    ['金额中位数',fmt(s.median),'万元 · 仅人民币'],
    ['回归样本',fmt(s.regN),'同 regress.py 口径'],
    ['R²',s.r2==null?'—':Number(s.r2).toFixed(4),'当前回归设定'],
  ];
  $('#cards').innerHTML=cards.map(c=>`<div class="card"><div class="k">${c[0]}</div><div class="v">${c[1]} <small>${c[2]}</small></div></div>`).join('');
  $('#gEvt').textContent=fmt(s.total)+' 条，2015–2025';
})();

// 筛选项
function fill(id, items){
  const el=$(id);
  const uniq=[...new Set(items.filter(x=>x!==''&&x!=null))].sort();
  uniq.forEach(x=>{const o=document.createElement('option');o.value=x;o.textContent=x;el.appendChild(o)});
}
// 数组索引：0 id / 1 date / 2 code / 3 acq / 4 tgt / 5 value /
//           6 stake / 7 progress / 8 market / 9 related / 10 currency
const urlOf = e => `https://data.eastmoney.com/bgcz/stock/${e[2]}-${e[0]}.html`;
fill('#fYear', D.events.map(e=>e[1].slice(0,4)));
fill('#fMarket', D.events.map(e=>e[8]));
fill('#fProg', D.events.map(e=>e[7]));

// 表格渲染（分页）
let page=0, PER=40, filtered=[];
function apply(){
  const fy=$('#fYear').value, fm=$('#fMarket').value, fp=$('#fProg').value,
        fr=$('#fRel').value, q=$('#fSearch').value.trim().toLowerCase();
  filtered=D.events.filter(e=>
    (!fy||e[1].slice(0,4)===fy)&&(!fm||e[8]===fm)&&(!fp||e[7]===fp)&&
    (!fr||e[9]===fr)&&(!q||(e[3]+e[4]).toLowerCase().includes(q))
  );
  page=0; render();
}
function render(){
  const start=page*PER, slice=filtered.slice(start,start+PER);
  $('#cnt').textContent=`共 ${filtered.length.toLocaleString()} 条 · 显示 ${start+1}–${Math.min(start+PER,filtered.length)}`;
  $('#tbl tbody').innerHTML=slice.map(e=>{
    const pt=e[7]&&e[7].includes('完成')?'done':(e[7]?'warn':'');
    const url=(e[2]&&e[0])?urlOf(e):'';
    return `<tr>
      <td>${esc(e[1])}</td>
      <td title="${esc(e[3])}">${esc(e[3]).slice(0,18)}</td>
      <td title="${esc(e[4])}">${esc(e[4]).slice(0,20)}</td>
      <td class="num">${fmt(e[5])}</td>
      <td>${esc(e[10]||'—')}</td>
      <td class="num">${esc(e[6])}</td>
      <td>${esc(e[8])}</td>
      <td><span class="tag ${pt}">${esc(e[7]||'—')}</span></td>
      <td>${url?`<a href="${esc(url)}" target="_blank">查看</a>`:'—'}</td>
    </tr>`}).join('');
  const pages=Math.ceil(filtered.length/PER);
  $('#pg').innerHTML=`第 ${page+1} / ${pages||1} 页　<button class="ghost" id="prev" ${page===0?'disabled':''}>上一页</button> <button class="ghost" id="next" ${page>=pages-1?'disabled':''}>下一页</button>`;
  $('#prev').onclick=()=>{if(page>0){page--;render()}};
  $('#next').onclick=()=>{if(page<pages-1){page++;render()}};
}
['#fYear','#fMarket','#fProg','#fRel'].forEach(id=>$(id).onchange=apply);
$('#fSearch').oninput=apply;
$('#btnReset').onclick=()=>{['#fYear','#fMarket','#fProg','#fRel','#fSearch'].forEach(id=>$(id).value='');apply()};

// 柱状图（纯 CSS，无外部依赖）
function bars(el, pairs, color){
  if(!pairs.length){el.innerHTML='<p class="lead">无数据</p>';return}
  const max=Math.max(...pairs.map(p=>p[1]))||1;
  el.innerHTML=pairs.map(p=>`<div style="display:flex;align-items:center;gap:8px;margin:3px 0">
    <div style="width:110px;font-size:12px;color:var(--sub);text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p[0])}</div>
    <div class="bar" style="background:${color};width:${(p[1]/max*100).toFixed(1)}%"></div>
    <div style="font-size:12px;font-variant-numeric:tabular-nums">${fmt(p[1])}</div>
  </div>`).join('');
}
bars('#chartYear', D.yearCounts.map(p=>[p[0],p[1]]), '#3370ff');
bars('#chartProg', D.progCounts.map(p=>[p[0]||'(空)',p[1]]), '#00b42a');

// 回归表
$('#regTbl tbody').innerHTML=D.reg.map(r=>{
  const sig=parseFloat(r['p'])<0.05?'sig':'';
  return `<tr>
    <td>${esc(r['变量'])}</td>
    <td class="num ${sig}">${esc(r['系数'])}</td>
    <td class="num">${esc(r['HC1稳健SE'])}</td>
    <td class="num">${esc(r['t'])}</td>
    <td class="num">${esc(r['p'])}</td>
    <td class="num">${esc(r['收购方聚类SE'])}</td>
    <td class="num">${esc(r['t_聚类'])}</td>
    <td class="num">${esc(r['p_聚类'])}</td>
  </tr>`}).join('')||'<tr><td colspan="8">尚无回归结果，请先运行 scripts/regress.py</td></tr>';

apply();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    build()
