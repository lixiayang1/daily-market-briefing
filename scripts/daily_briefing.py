#!/usr/bin/env python3
"""每日投资简报云端生成器（GitHub Actions 版）。

用法:
  python scripts/daily_briefing.py gen     # 抓数据、写简报、生成表格图、提交 main
  python scripts/daily_briefing.py notify  # 验证线上部署并推送 Server酱

环境变量:
  SCT_KEYS        Server酱 SendKey，多个用英文逗号分隔（必填，仅 notify 与失败提醒用）
  DRY_RUN=1       只写文件，不提交不推送（本地调试用）
  SITE_BASE       默认 https://lixiayang1.github.io/daily-market-briefing
"""
import csv, io, json, os, re, subprocess, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

SITE = os.environ.get("SITE_BASE", "https://lixiayang1.github.io/daily-market-briefing")
# 读者访问入口（微信不拦截 kimi.link；数据由每日同步任务从 GitHub 构建发布）
READER_SITE = os.environ.get("READER_SITE_BASE", "https://daily-market-briefing.ok.kimi.link")
CST = timezone(timedelta(hours=8))
TODAY = datetime.now(CST).date()
TODAY_S = TODAY.isoformat()
TITLE_DATE = f"{TODAY.year}年{TODAY.month}月{TODAY.day}日"
BRIEF_DIR = os.environ.get("BRIEF_DIR", "public/briefings")
CACHE_FILE = os.path.join(BRIEF_DIR, ".cons50_cache.json")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

# ---------- 数据抓取 ----------

def http_get(url, timeout=25, retries=3, extra_headers=None):
    last = None
    headers = dict(UA)
    if extra_headers:
        headers.update(extra_headers)
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8-sig", "replace")
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise last

def fetch_yahoo(sym, days=1100):
    end = int(time.time()) + 86400
    start = end - days * 86400
    last = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            d = json.loads(http_get(
                f"https://{host}/v8/finance/chart/{sym}"
                f"?period1={start}&period2={end}&interval=1d"))
            break
        except Exception as e:
            last = e
    else:
        raise last
    r = d["chart"]["result"][0]
    off = r["meta"].get("gmtoffset", 0)
    out = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            out[datetime.fromtimestamp(t + off, timezone.utc).date().isoformat()] = c
    return sorted(out.items())

def fetch_tencent_us_index(code, n=640):
    """腾讯美股指数（标普500/道指/纳指100）历史K线，Yahoo 被封时备用。"""
    d = json.loads(http_get(
        f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={code},day,,,{n},qfq"))
    node = d["data"][code]
    rows = node.get("qfqday") or node.get("day")
    if not rows:
        raise RuntimeError(f"empty tencent us-index series: {code}")
    return [(r[0], float(r[2])) for r in rows]

def fetch_tencent(code, n=600):
    d = json.loads(http_get(
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{n},qfq"))
    node = d["data"][code]
    rows = node.get("qfqday") or node.get("day")
    if not rows:
        raise RuntimeError(f"empty tencent series: {code}")
    return [(r[0], float(r[2])) for r in rows]

def fetch_eastmoney(secid, years=3):
    beg = (TODAY - timedelta(days=years * 365)).strftime("%Y%m%d")
    last = None
    # 编号子域名走不同 CDN 节点：主域名被 WAF 按 IP 封禁时仍可兜底（2026-10-26 实证）
    for host in ("push2his.eastmoney.com", "92.push2his.eastmoney.com",
                 "17.push2his.eastmoney.com", "push2his1.eastmoney.com",
                 "push2his2.eastmoney.com", "push2his3.eastmoney.com"):
        try:
            body = http_get(
                f"https://{host}/api/qt/stock/kline/get?secid={secid}"
                f"&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&beg={beg}&end=20500101"
                f"&ut=fa5fd1943c7b386f172d6893dbfba10b")
            try:
                d = json.loads(body)
            except Exception as e:
                raise RuntimeError(f"{type(e).__name__}({e}) body[:80]={body[:80]!r}")
            rows = (d.get("data") or {}).get("klines") or []
            if rows:
                return [(r.split(",")[0], float(r.split(",")[1])) for r in rows]
            last = RuntimeError(f"empty eastmoney series: {secid}")
        except Exception as e:
            last = e
    raise last

def _parse_jsonp(body):
    """解析 sina jsonp：var _x=([...]); 或 var _x=(null);"""
    mt = re.search(r"=\((.*)\)\s*;?\s*$", body, re.S)
    if not mt:
        raise RuntimeError("unexpected sina jsonp body")
    inner = mt.group(1).strip()
    if inner == "null":
        raise RuntimeError("sina returned null series")
    return json.loads(inner)

def fetch_sina_us(sym):
    """新浪美股日线（K线实算用）：.inx/.dji/.ndx/nvda/abnb。Yahoo/腾讯失效时的第三来源。"""
    body = http_get(
        "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_x=/"
        f"US_MinKService.getDailyK?symbol={sym}",
        extra_headers={"Referer": "https://finance.sina.com.cn"})
    return [(r["d"], float(r["c"])) for r in _parse_jsonp(body)]

def fetch_sina_cn(sym):
    """新浪 A 股指数日线：sh000510/sh000905/sh000688/sz399006 等（不含 931139）。"""
    body = http_get(
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/CN_MarketDataService.getKLineData"
        f"?symbol={sym}&scale=240&ma=no&datalen=600",
        extra_headers={"Referer": "https://finance.sina.com.cn"})
    return [(r["day"], float(r["close"])) for r in _parse_jsonp(body)]

def drop_intraday(series, mkt):
    """港股/A股在盘中会返回当日未完成K线：15:00(CST)收盘前的当日 bar 一律剔除。"""
    if mkt in ("港", "A") and datetime.now(CST).hour < 15 and series and series[-1][0] == TODAY_S:
        return series[:-1]
    return series

def metrics(series):
    vals = [v for _, v in series]
    last = vals[-1]
    m = {"date": series[-1][0], "close": last,
         "day": (last / vals[-2] - 1) * 100,
         "chg5": (last / vals[-6] - 1) * 100,
         "chg20": (last / vals[-21] - 1) * 100,
         "ma250": sum(vals[-250:]) / min(250, len(vals))}
    m["dev250"] = (last / m["ma250"] - 1) * 100
    for n in (50, 200):
        m[f"ma{n}"] = sum(vals[-n:]) / n
        m[f"dev{n}"] = (last / m[f"ma{n}"] - 1) * 100
    return m

def try_sources(key, sources):
    """按序尝试多个数据源，全部失败时抛出带完整原因的错误。"""
    errs = []
    for label, fn in sources:
        try:
            series = fn()
            if not series:
                raise RuntimeError("empty series")
            return series, label
        except Exception as e:
            errs.append(f"{label}: {e!r}")
            print(f"  {key} ← {label} 失败: {e!r}", flush=True)
        time.sleep(0.6)
    raise RuntimeError(f"{key} 全部数据源失败: " + " | ".join(errs))

def collect():
    src = {}
    m = {}
    mkt_of = {"SPX": "美", "DJI": "美", "NDX": "美", "NVDA": "美", "ABNB": "美",
              "HSI": "港", "HSTECH": "港", "A500": "A", "CSI500": "A",
              "STAR50": "A", "CHINEXT": "A", "CONS50": "A"}
    us_idx = {"SPX": ("^GSPC", "usINX", ".inx"), "DJI": ("^DJI", "usDJI", ".dji"),
              "NDX": ("^NDX", "usNDX", ".ndx")}
    for k, (y_sym, tc_sym, sina_sym) in us_idx.items():
        print(f"[collect] {k} ...", flush=True)
        series, label = try_sources(k, [
            ("Yahoo", lambda y=y_sym: fetch_yahoo(y)),
            ("腾讯", lambda t=tc_sym: fetch_tencent_us_index(t)),
            ("新浪美股", lambda s=sina_sym: fetch_sina_us(s)),
        ])
        m[k] = metrics(drop_intraday(series, mkt_of[k])); src[k] = label
    stocks = {"NVDA": "usNVDA.OQ", "ABNB": "usABNB.OQ"}
    sina_stock = {"NVDA": "nvda", "ABNB": "abnb"}
    for k, tc_sym in stocks.items():
        print(f"[collect] {k} ...", flush=True)
        series, label = try_sources(k, [
            ("腾讯", lambda t=tc_sym: fetch_tencent(t)),
            ("新浪美股", lambda s=sina_stock[k]: fetch_sina_us(s)),
        ])
        m[k] = metrics(drop_intraday(series, mkt_of[k])); src[k] = label
    hk = {"HSI": "hkHSI", "HSTECH": "hkHSTECH"}
    for k, tc_sym in hk.items():
        print(f"[collect] {k} ...", flush=True)
        series, label = try_sources(k, [("腾讯", lambda t=tc_sym: fetch_tencent(t))])
        m[k] = metrics(drop_intraday(series, mkt_of[k])); src[k] = label
    a_idx = {"A500": ("sh000510", "1.000510", "sh000510"),
             "CSI500": ("sh000905", "1.000905", "sh000905"),
             "STAR50": ("sh000688", "1.000688", "sh000688"),
             "CHINEXT": ("sz399006", "0.399006", "sz399006")}
    for k, (tc_sym, em_secid, sina_sym) in a_idx.items():
        print(f"[collect] {k} ...", flush=True)
        series, label = try_sources(k, [
            ("腾讯", lambda t=tc_sym: fetch_tencent(t)),
            ("新浪A股", lambda s=sina_sym: fetch_sina_cn(s)),
            ("东财", lambda e=em_secid: fetch_eastmoney(e)),
        ])
        m[k] = metrics(drop_intraday(series, mkt_of[k])); src[k] = label
    print("[collect] CONS50 ...", flush=True)
    try:
        series, label = try_sources("CONS50", [
            ("腾讯", lambda: fetch_tencent("sh931139")),
            ("东财", lambda: fetch_eastmoney("2.931139")),
        ])
        series = drop_intraday(series, "A")
        # 缓存最近收盘序列：数据源被反爬整体拦截时，可沿用上一期数据兜底出简报
        json.dump(series[-300:], open(CACHE_FILE, "w"), ensure_ascii=False)
        m["CONS50"] = metrics(series); src["CONS50"] = label
    except Exception as e:
        print(f"  CONS50 全部数据源失败，尝试缓存兜底: {e!r}", flush=True)
        try:
            m["CONS50"] = metrics(json.load(open(CACHE_FILE)))
            m["CONS50"]["stale"] = True
            src["CONS50"] = "缓存"
            print(f"  CONS50 沿用缓存至 {m['CONS50']['date']}", flush=True)
        except Exception:
            raise RuntimeError(f"CONS50 无缓存可用: {e!r}")
    need = set(mkt_of)
    missing = need - set(m)
    if missing:
        raise RuntimeError(f"数据缺失: {sorted(missing)}")
    print(f"[collect] 完成，数据源: {src}", flush=True)
    return m, src

# ---------- 估值与拥挤度（尽力刷新，失败沿用上一期） ----------

def parse_prev(prev_md, pattern):
    mt = re.search(pattern, prev_md)
    return mt.groups() if mt else None

def refresh_valuations(prev_md):
    v = {}
    try:  # 高收益债利差 FRED
        beg = (TODAY - timedelta(days=10)).isoformat()
        rows = list(csv.reader(io.StringIO(http_get(
            f"https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2&cosd={beg}"))))
        rows = [r for r in rows[1:] if len(r) > 1 and r[1] not in ("", ".")]
        v["oas"] = (f"{float(rows[-1][1]):.2f}", rows[-1][0], True)
    except Exception:
        p = parse_prev(prev_md, r"高收益债OAS约([\d.]+)%（FRED/ICE BofA，([^，）]*)")
        v["oas"] = (p[0], p[1], False) if p else ("3.2", "上期", False)
    try:  # Shiller CAPE multpl
        mt = re.search(r"Current Shiller PE Ratio is ([\d.]+)",
                       http_get("https://www.multpl.com/shiller-pe"))
        v["cape"] = (f"{float(mt.group(1)):.1f}", TODAY_S, True)
    except Exception:
        p = parse_prev(prev_md, r"Shiller CAPE约([\d.]+)倍（multpl，([^，）]*)")
        v["cape"] = (p[0], p[1], False) if p else ("41", "上期", False)
    p = parse_prev(prev_md, r"Fear & Greed (\d+)（CNN，([^，）]*)")  # CNN 反爬，直接沿用
    v["fng"] = (p[0], p[1], False) if p else ("46", "上期", False)
    p = parse_prev(prev_md, r"远期PE约([\d.]+)倍（FactSet，([^，）]*)")
    v["fwdpe"] = (p[0], p[1], False) if p else ("19.0", "上期", False)
    return v

# ---------- 规则化解读 ----------

def pct(x, nd=2):
    return f"{x:+.2f}%"

def us_commentary(m):
    spx, dji, ndx = m["SPX"], m["DJI"], m["NDX"]
    s = (f"美股最近交易日：标普500{pct(spx['day'])}报{spx['close']:,.2f}，"
         f"道指{pct(dji['day'])}，Nasdaq-100{pct(ndx['day'])}。")
    if ndx["day"] - dji["day"] > 1.0:
        s += "科技股显著强于蓝筹，资金偏成长。"
    elif dji["day"] - ndx["day"] > 1.0:
        s += "道指强、科技弱，资金从拥挤的AI交易向价值与防御轮动。"
    else:
        s += "三大指数方向基本一致。"
    if spx["dev250"] > 8:
        s += f"标普仍处年线上方约{spx['dev250']:.0f}%的高位区，估值容错空间小，维持“持有不追”。"
    elif spx["dev250"] < 0:
        s += "标普已跌破年线，趋势转弱，控制风险敞口为先。"
    else:
        s += "标普位于年线附近，方向待确认，维持既有仓位不追高。"
    return s

def cn_commentary(m):
    a, cx, cons = m["A500"], m["CHINEXT"], m["CONS50"]
    s = (f"A股最近交易日：中证A500{pct(a['day'])}，创业板指{pct(cx['day'])}，"
         f"中证消费50{pct(cons['day'])}。")
    if a["day"] < -1.5:
        s += "市场明显下挫，"
    elif a["day"] > 1.5:
        s += "市场明显反弹，"
    rel = cons["chg20"] - a["chg20"]
    if rel > 2:
        s += f"消费50近20日跑赢A500约{rel:.1f}pct，防御属性持续兑现；"
    if cx["chg20"] < -10:
        s += f"创业板指20日已跌{abs(cx['chg20']):.1f}%，科技成长仍在寻底，接飞刀为时过早，等连续缩量企稳信号。"
    elif cx["chg20"] < -5:
        s += "科技成长仍弱于大盘，加仓等企稳信号。"
    else:
        s += "成长与价值暂未明显分化。"
    return s

def nvda_commentary(nv, weekly=False):
    lead = (f"NVDA {nv['close']:.2f}美元，本周{pct(nv['chg5'])}（20日{pct(nv['chg20'])}），"
            if weekly else
            f"NVDA {nv['close']:.2f}美元（{pct(nv['day'])}），20日{pct(nv['chg20'])}，")
    pos = (lead
           + f"MA50{('上方' if nv['dev50'] >= 0 else '下方')}约{abs(nv['dev50']):.0f}%，"
             f"MA200上方约{nv['dev200']:.0f}%。")
    if nv["dev50"] < 0:
        pos += ("股价跌破MA50，短期动能转弱，不抄底；已有仓位可持有，"
                "更好介入点在财报验证或接近MA200（约%.0f美元）且盈利预期未下修时。" % nv["ma200"])
    elif nv["dev50"] < 3:
        pos += "股价在MA50附近拉锯，不追，等财报或回踩企稳。"
    else:
        pos += "股价偏离MA50较多且拥挤度高，不追高，持有为主。"
    return pos

def abnb_commentary(ab, weekly=False):
    lead = (f"ABNB {ab['close']:.2f}美元，本周{pct(ab['chg5'])}（20日{pct(ab['chg20'])}），"
            if weekly else
            f"ABNB {ab['close']:.2f}美元（{pct(ab['day'])}），20日{pct(ab['chg20'])}，")
    pos = (lead
           + f"MA50{('上方' if ab['dev50'] >= 0 else '下方')}约{abs(ab['dev50']):.0f}%，"
             f"MA200上方约{ab['dev200']:.0f}%。")
    if ab["dev50"] >= 0:
        pos += "重新站上MA50是积极信号，但需2–3个交易日确认守住再考虑小仓第一批；财报是下一验证点。"
    elif ab["dev200"] > 10:
        pos += "仍低于MA50、高于MA200，维持观察；重新站稳MA50或回踩150–155美元再考虑分批。"
    else:
        pos += "接近长期均线区域，若基本面未恶化可小仓分批，跌破前低需重新评估。"
    return pos

def portfolio_action(m):
    a = m["A500"]
    acts = ["核心仓位不减"]
    acts.append("暂停对拥挤科技方向的加仓" if m["NDX"]["dev250"] > 8 else "科技仓位持有为主")
    acts.append(f"A500继续分批（20日{pct(a['chg20'])}），节奏拉开间距" if a["chg20"] < -5
                else "A500按原计划小额分批")
    acts.append("新增资金优先消费50、恒指等估值与趋势相对友好的方向")
    acts.append("中证500/科创50/创业板指等连续缩量企稳信号再动")
    acts.append("个股：NVDA、ABNB均以财报与均线信号为准，不做重仓决定")
    return "；".join(acts) + "。"

# ---------- 文案组装 ----------

INDEX_ROWS = [
    ("SPX", "S&P 500", "美", "美股基准", "远期约19倍（中等）/ TTM偏高", "🟡"),
    ("DJI", "道指", "美", None, "中等", "🟢"),
    ("NDX", "Nasdaq-100", "美", None, "中等", "🔴"),
    ("HSI", "恒生指数", "港", "港股基准", "中等（PE约10.7倍）", "🟢"),
    ("HSTECH", "恒生科技", "港", None, "偏低（PE约22.6倍）", "🟢"),
    ("A500", "中证A500", "A", "A股基准", "中等偏低*", "🟢"),
    ("CSI500", "中证500", "A", None, "偏高（PE约31.9倍）", "🟢"),
    ("STAR50", "科创50", "A", None, "高", "🟢"),
    ("CHINEXT", "创业板指", "A", None, "中低", "🟢"),
    ("CONS50", "中证消费50", "A", None, "低（PE约17.7倍）", "🟢"),
]

def yearline(mt):
    d = mt["dev250"]
    ma = mt["ma250"]
    if d >= 8:
        return f"明显上方（约+{d:.0f}%）"
    if d >= 0:
        return f"上方（约+{d:.0f}%）"
    return f"年线下方约{abs(d):.0f}%（均线约{ma:,.0f}）"

def build_md(m, v, src, prev_md, weekly=False):
    d_us, d_hk, d_a = m["SPX"]["date"], m["HSI"]["date"], m["A500"]["date"]
    ck = "chg5" if weekly else "chg20"          # 本周(5交易日) / 20交易日
    col = "本周" if weekly else "20交易日"
    if weekly:
        mon, fri = week_range(m)
        title = f"# 全球投资市场周报 | {mon.month}月{mon.day}日–{fri.month}月{fri.day}日"
        sec3, sec3_label = "## 本周重点解读", "本周"
    else:
        title = f"# 全球投资市场简报 | {TITLE_DATE}"
        sec3, sec3_label = "## 今日重点解读", "今日"
    lines = [title, "",
             f"**数据截至：** 美股 {int(d_us[5:7])}月{int(d_us[8:10])}日收盘；港股 {int(d_hk[5:7])}月{int(d_hk[8:10])}日收盘；A股 {int(d_a[5:7])}月{int(d_a[8:10])}日收盘。" + ("本周列为最近5个交易日表现。" if weekly else ""),
             "**策略口径：** 面向未来约2个月和中长期配置；\"分批买入\"不是一次性加仓，默认分2–4批。", "",
             f"| 指数 | {col} | 相对强弱 | 估值 | 拥挤度 | 年线位置 |",
             "|---|---|---|---|---|---|"]
    for key, name, mkt, rel_label, val, crowd in INDEX_ROWS:
        mt = m[key]
        if mt.get("stale"):
            name = f"{name}（数据沿用至{int(mt['date'][5:7])}月{int(mt['date'][8:10])}日）"
        rel_name = {"美": "S&P", "港": "恒指", "A": "A500"}[mkt]
        rel = rel_label or f"较{rel_name} {mt[ck]-m[base_of(mkt)][ck]:+.2f}pct"
        lines.append(f"| {name} | {pct(mt[ck])} | {rel} | {val} | {crowd} | {yearline(mt)} |")
    nv, ab = m["NVDA"], m["ABNB"]
    lines += ["", "## 个股持续观察", "",
              f"| 个股 | {col} | 相对S&P | 估值 | 拥挤度 | 趋势 |",
              "|---|---|---|---|---|---|",
              f"| Nvidia (NVDA) | {pct(nv[ck])} | {nv[ck]-m['SPX'][ck]:+.2f}pct | Fwd PE 约19倍 | 🔴 | MA50{('上方' if nv['dev50']>=0 else '下方')}约{abs(nv['dev50']):.0f}%；MA200上方约{nv['dev200']:.0f}% |",
              f"| Airbnb (ABNB) | {pct(ab[ck])} | {ab[ck]-m['SPX'][ck]:+.2f}pct | Fwd PE 约29倍（估算） | 🟢 | MA50{('上方' if ab['dev50']>=0 else '下方')}约{abs(ab['dev50']):.0f}%；MA200上方约{ab['dev200']:.0f}% |",
              "",
              f"**NVDA：** {nvda_commentary(nv, weekly)}",
              "",
              f"**ABNB：** {abnb_commentary(ab, weekly)}",
              "", f"{sec3}", "",
              f"**1. 美股：** {(us_weekly if weekly else us_commentary)(m)}",
              "",
              f"**2. A股与港股：** {(cn_weekly if weekly else cn_commentary)(m)}恒指{sec3_label}{pct(m['HSI'][ck])}、恒生科技{pct(m['HSTECH'][ck])}，估值分位中等偏低，风险收益比仍优于A股科技方向。",
              "",
              f"**3. 拥挤度与信用：** Shiller CAPE约{v['cape'][0]}倍（{v['cape'][1]}{'' if v['cape'][2] else '，未刷新'}）、高收益债OAS约{v['oas'][0]}%（{v['oas'][1]}{'' if v['oas'][2] else '，未刷新'}）、Fear & Greed {v['fng'][0]}（{v['fng'][1]}，未刷新）。利差走阔意味着信用端开始定价风险，组合层面保持防御权重。",
              "",
              f"**组合动作：** {portfolio_action(m)}",
              "", "---", "",
              f"**注：** 本版MA250均用K线实算（数据源：{('、'.join(sorted(set(src.values()))))}；本{'周报' if weekly else '简报'}由云端定时任务自动生成）。估值数据日期：S&P 500远期PE约{v['fwdpe'][0]}倍（FactSet，{v['fwdpe'][1]}{'' if v['fwdpe'][2] else '，未刷新'}）、Shiller CAPE约{v['cape'][0]}倍（multpl，{v['cape'][1]}{'' if v['cape'][2] else '，未刷新'}）、Fear & Greed {v['fng'][0]}（CNN，{v['fng'][1]}，未刷新）、高收益债OAS约{v['oas'][0]}%（FRED/ICE BofA，{v['oas'][1]}{'' if v['oas'][2] else '，未刷新'}）；A股/港股指数PE及历史分位为既有口径，未逐一刷新。ABNB远期PE为估算值。以上为市场分析，不构成投资建议。"]
    return "\n".join(lines) + "\n"

def build_push(m, v, weekly=False):
    """Server酱 图文版 desp（移动排版，禁用 Markdown 表格）。"""
    nv, ab = m["NVDA"], m["ABNB"]
    d_us, d_hk, d_a = m["SPX"]["date"], m["HSI"]["date"], m["A500"]["date"]
    if weekly:
        mon, fri = week_range(m)
        title_line = f"**全球投资市场周报 | {mon.month}月{mon.day}日–{fri.month}月{fri.day}日**"
        focus_label = "**▍本周重点**"
    else:
        title_line = f"**全球投资市场简报 | {TITLE_DATE}**"
        focus_label = "**▍今日重点**"
    return "\n\n".join([
        title_line,
        f"### 📂 [点这里 → 网站归档与历史简报]({READER_SITE}/)",
        f"数据截至：美股 {int(d_us[5:7])}月{int(d_us[8:10])}日收盘；港股 {int(d_hk[5:7])}月{int(d_hk[8:10])}日收盘；A股 {int(d_a[5:7])}月{int(d_a[8:10])}日收盘" + ("；本周=最近5个交易日" if weekly else ""),
        f"![指数总表]({SITE}/briefings/img/{TODAY_S}-table.png)",
        "**▍个股观察**\n\n" + nvda_commentary(nv, weekly) + "\n\n" + abnb_commentary(ab, weekly),
        focus_label + "\n\n1. " + (us_weekly if weekly else us_commentary)(m) + "\n\n2. " + (cn_weekly if weekly else cn_commentary)(m),
        "**▍组合动作**\n\n" + portfolio_action(m),
        "以上为市场分析，不构成投资建议。",
    ])

# ---------- 表格图片 ----------

def make_table_image(m, out_path, weekly=False):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import font_manager, pyplot as plt
    import glob
    for pat in ("/usr/share/fonts/**/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/**/NotoSansSC-Regular*",
                os.path.expanduser("~/Library/Application Support/kimi-desktop/daimon-share/daimon/runtime/python/fonts/NotoSansSC-*.ttf")):
        for f in glob.glob(pat, recursive=True):
            try:
                font_manager.fontManager.addfont(f)
            except Exception:
                pass
    plt.rcParams["font.family"] = ["Noto Sans CJK SC", "Noto Sans SC", "sans-serif"]
    ck = "chg5" if weekly else "chg20"
    cols = ["指数", "本周" if weekly else "20交易日", "相对强弱", "年线位置", "拥挤度"]
    crowd_map = {"🟡": "中", "🟢": "低", "🔴": "高"}
    rows = []
    for key, name, mkt, rel_label, _, crowd in INDEX_ROWS:
        mt = m[key]
        rel_name = {"美": "S&P", "港": "恒指", "A": "A500"}[mkt]
        rel = rel_label or f"较{rel_name} {mt[ck]-m[base_of(mkt)][ck]:+.2f}pct"
        yl = yearline(mt).replace("（均线约", "\n（均线约")
        rows.append([f"{mkt}·{name}", pct(mt[ck]), rel, yl, crowd_map[crowd]])
    crowd_color = {"低": "#dafbe1", "中": "#fff8c5", "高": "#ffebe9"}
    crowd_text = {"低": "#1a7f37", "中": "#9a6700", "高": "#cf222e"}
    # 周报换一种底色以便和日报区分：米白底 + 米色表头
    fig_bg, header_bg = ("#fffdf5", "#efe3c8") if weekly else ("white", "#f2f2f2")
    if weekly:
        mon, fri = week_range(m)
        img_title = f"全球投资市场周报 · 指数总表（{mon.month}月{mon.day}日–{fri.month}月{fri.day}日）"
        footer_note = "本周=最近5个交易日涨跌幅；相对强弱为与各市场基准本周涨跌幅之差；年线为250日均线实算。"
    else:
        img_title = f"全球投资市场简报 · 指数总表（{TODAY_S}）"
        footer_note = "相对强弱为与各市场基准20日涨跌幅之差；年线为250日均线实算。"
    fig, ax = plt.subplots(figsize=(11, 0.42 * len(rows) + 0.9), dpi=160, facecolor=fig_bg)
    ax.axis("off")
    fig.text(0.03, 0.97, img_title, fontsize=15, fontweight="bold", va="top")
    d_us, d_hk, d_a = m["SPX"]["date"], m["HSI"]["date"], m["A500"]["date"]
    fig.text(0.03, 0.012,
             f"数据截至：美股 {d_us} / 港股 {d_hk} / A股 {d_a} 收盘；{footer_note}",
             fontsize=8.5, color="#666", va="bottom")
    table = ax.table(cellText=rows, colLabels=cols, loc="upper center", cellLoc="center")
    table.auto_set_font_size(False)
    table.set_fontsize(10.5)
    table.scale(1, 2.1)
    for (r, c), cell in table.get_celld().items():
        cell.set_edgecolor("#ddd")
        if r == 0:
            cell.set_facecolor(header_bg)
            cell.set_text_props(fontweight="bold")
        elif c == 4:
            txt = cell.get_text().get_text()
            cell.set_facecolor(crowd_color.get(txt, "#fff"))
            cell.set_text_props(color=crowd_text.get(txt, "#333"))
        elif c == 1:
            txt = cell.get_text().get_text()
            cell.set_text_props(color="#cf222e" if txt.startswith("+") else "#1a7f37")  # A股习惯：红涨绿跌
    fig.savefig(out_path, bbox_inches="tight", facecolor=fig_bg)
    plt.close(fig)

def base_of(mkt):
    return {"美": "SPX", "港": "HSI", "A": "A500"}[mkt]

def week_range(m):
    """本周区间：以三个市场最新交易日（一般为周五）所在周的周一为起点。"""
    fri = max(datetime.strptime(m[k]["date"], "%Y-%m-%d").date() for k in ("SPX", "HSI", "A500"))
    return fri - timedelta(days=fri.weekday()), fri

def us_weekly(m):
    spx, dji, ndx = m["SPX"], m["DJI"], m["NDX"]
    s = (f"本周美股：标普500全周{pct(spx['chg5'])}，道指{pct(dji['chg5'])}，"
         f"Nasdaq-100{pct(ndx['chg5'])}。")
    if ndx["chg5"] - dji["chg5"] > 1.5:
        s += "科技股明显强于蓝筹，成长风格占优。"
    elif dji["chg5"] - ndx["chg5"] > 1.5:
        s += "蓝筹跑赢科技，资金从拥挤的AI交易向价值与防御轮动。"
    else:
        s += "三大指数方向基本一致。"
    if spx["dev250"] > 8:
        s += f"标普仍处年线上方约{spx['dev250']:.0f}%的高位区，估值容错空间小，维持“持有不追”。"
    elif spx["dev250"] < 0:
        s += "标普已跌破年线，趋势转弱，控制风险敞口为先。"
    else:
        s += "标普位于年线附近，方向待确认，维持既有仓位不追高。"
    return s

def cn_weekly(m):
    a, cx, cons = m["A500"], m["CHINEXT"], m["CONS50"]
    s = (f"本周A股：中证A500全周{pct(a['chg5'])}，创业板指{pct(cx['chg5'])}，"
         f"中证消费50{pct(cons['chg5'])}。")
    rel = cons["chg5"] - a["chg5"]
    if rel > 2:
        s += f"消费50本周跑赢A500约{rel:.1f}pct，防御属性继续兑现；"
    elif rel < -2:
        s += f"消费50本周跑输A500约{abs(rel):.1f}pct，防御资金暂时撤离；"
    if cx["chg5"] < -5:
        s += "创业板周线大幅走弱，科技成长仍在寻底，接飞刀为时过早，等连续缩量企稳信号。"
    elif cx["chg5"] > 3:
        s += "成长方向明显反弹，但单周反弹不等于趋势反转，确认企稳再动。"
    else:
        s += "成长与价值暂未明显分化。"
    return s

# ---------- git / 推送 ----------

def git(*args):
    subprocess.run(["git"] + list(args), check=True)

def server_chan(title, desp):
    keys = [k.strip() for k in os.environ.get("SCT_KEYS", "").split(",") if k.strip()]
    if not keys:
        print("SCT_KEYS 未配置，跳过微信推送")
        return
    for k in keys:
        for attempt in (0, 1):
            try:
                data = urllib.parse.urlencode({"title": title, "desp": desp}).encode()
                req = urllib.request.Request(f"https://sctapi.ftqq.com/{k}.send", data=data)
                with urllib.request.urlopen(req, timeout=20) as r:
                    resp = json.loads(r.read())
                print(f"push {k[:12]}...: {resp.get('data', {}).get('error') or resp}")
                break
            except Exception as e:
                print(f"push {k[:12]}... attempt{attempt} failed: {e}")
                time.sleep(30)

import urllib.parse

def latest_briefing_date():
    try:
        return json.load(open(f"{BRIEF_DIR}/index.json"))["briefings"][0]["date"]
    except Exception:
        return None

STATE_FILE = os.path.join(os.environ.get("BRIEF_DIR", "public/briefings"), ".state.json")

def read_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}

def write_state(m):
    json.dump({"us": m["SPX"]["date"], "hk": m["HSI"]["date"], "a": m["A500"]["date"],
               "briefing_date": TODAY_S},
              open(STATE_FILE, "w"), ensure_ascii=False, indent=2)

def expected_dates():
    """不采集即可推断的「最新可能已有终值」的日期：
    美股 T 日收盘约北京时间 T+1 05:00 后终值；港/A 股 T 日 16:00 收盘后终值。
    节假日不处理（state 日期会偏旧，比较结果是不跳过，行为退化为正常采集，安全）。"""
    def prev_bd(d):
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d
    now = datetime.now(CST)
    # 美股 T 日收盘在北京时间 T+1 清晨才终值：取「当前时刻前一天」的最近交易日
    us_base = TODAY if now.hour >= 5 else TODAY - timedelta(days=1)
    exp_us = prev_bd(us_base)
    exp_hka = TODAY if (TODAY.weekday() < 5 and now.hour >= 16) else prev_bd(TODAY)
    return exp_us.isoformat(), exp_hka.isoformat()

def phase_gen():
    weekly = (TODAY.weekday() == 6)  # 周日：出本周周报（周五收盘数据周六已齐，周日无新数据）
    prev = latest_briefing_date()
    now = datetime.now(CST)
    # 发布窗口（北京 07:30–09:45）：GitHub 定时档位常被推迟到深夜，深夜运行时美股
    # 尚未收盘、A股数据也是前一天的，绝不允许在窗口外发布；本地触发器负责在窗口内触发。
    in_window = ((7, 30) <= (now.hour, now.minute) < (9, 45)) or os.environ.get("FORCE")
    if not in_window:
        print(f"当前 {now.strftime('%H:%M')} 不在发布窗口（07:30–09:45），静默跳过", flush=True)
        json.dump({"status": "skipped"}, open("/tmp/gen_result.json", "w"))
        return "skip"
    prev_md = ""
    if prev:
        prev_md = open(f"{BRIEF_DIR}/{prev}.md", encoding="utf-8").read()
    if not weekly and not os.environ.get("FORCE"):
        # 采集前置短路：周一早上等「最新数据尚未产生」的时段直接静默跳过，
        # 不再依赖先采集成功（数据源抖动不会再把本该跳过的日子打成失败+异常推送）。
        exp_us, exp_hka = expected_dates()
        st = read_state()
        if (st.get("us", "") >= exp_us and st.get("hk", "") >= exp_hka
                and st.get("a", "") >= exp_hka):
            print(f"最新数据尚未产生（预期不早于 us={exp_us} hk/a={exp_hka}，"
                  f"state={st.get('us')}/{st.get('hk')}/{st.get('a')}），静默跳过")
            json.dump({"status": "skipped"}, open("/tmp/gen_result.json", "w"))
            return "skip"
    m = src = None
    last_err = None
    for attempt in range(3):  # 数据源偶发返回非JSON/空数据：整轮采集最多重试3次
        try:
            m, src = collect()
            break
        except Exception as e:
            last_err = e
            print(f"collect attempt{attempt} failed: {e!r}")
            time.sleep(45)
    if m is None:
        raise last_err
    sig = {"us": m["SPX"]["date"], "hk": m["HSI"]["date"], "a": m["A500"]["date"]}
    st = read_state()
    no_new_data = (sig["us"] == st.get("us") and sig["hk"] == st.get("hk")
                   and sig["a"] == st.get("a"))
    if weekly:
        if latest_briefing_date() == TODAY_S and not os.environ.get("FORCE"):
            print(f"本周周报已发布（{TODAY_S}），静默跳过")
            json.dump({"status": "skipped"}, open("/tmp/gen_result.json", "w"))
            return "skip"
    elif (latest_briefing_date() == TODAY_S or no_new_data) and not os.environ.get("FORCE"):
        print(f"无需更新（简报日期={latest_briefing_date()}，数据口径={sig}），静默跳过")
        json.dump({"status": "skipped"}, open("/tmp/gen_result.json", "w"))
        return "skip"
    print(json.dumps({k: {"date": v["date"], "close": round(v["close"], 2),
                          "chg20": round(v["chg20"], 2)} for k, v in m.items()},
                     ensure_ascii=False, indent=1))
    v = refresh_valuations(prev_md)
    md = build_md(m, v, src, prev_md, weekly=weekly)
    open(f"{BRIEF_DIR}/{TODAY_S}.md", "w", encoding="utf-8").write(md)
    os.makedirs(f"{BRIEF_DIR}/img", exist_ok=True)
    make_table_image(m, f"{BRIEF_DIR}/img/{TODAY_S}-table.png", weekly=weekly)
    if weekly:
        mon, fri = week_range(m)
        doc_title = f"全球投资市场周报 | {mon.month}月{mon.day}日–{fri.month}月{fri.day}日"
        push_title = (f"周报 {mon.month}/{mon.day}–{fri.month}/{fri.day}｜已发布｜标普 {m['SPX']['chg5']:+.1f}% "
                      f"恒指 {m['HSI']['chg5']:+.1f}% A500 {m['A500']['chg5']:+.1f}%")
        commit_msg = f"weekly {TODAY_S}"
    else:
        doc_title = f"全球投资市场简报 | {TITLE_DATE}"
        push_title = (f"简报 {TODAY.month}月{TODAY.day}日｜已发布｜标普 {m['SPX']['day']:+.1f}% "
                      f"恒指 {m['HSI']['day']:+.1f}% A500 {m['A500']['day']:+.1f}%")
        commit_msg = f"briefing {TODAY_S}"
    idx = json.load(open(f"{BRIEF_DIR}/index.json"))
    idx["briefings"].insert(0, {"date": TODAY_S, "title": doc_title})
    json.dump(idx, open(f"{BRIEF_DIR}/index.json", "w"), ensure_ascii=False, indent=2)
    # 推送内容存文件供 notify 阶段使用
    json.dump({"title": push_title, "desp": build_push(m, v, weekly)},
              open("/tmp/push_payload.json", "w"), ensure_ascii=False)
    write_state(m)
    json.dump({"status": "published"}, open("/tmp/gen_result.json", "w"))
    if os.environ.get("DRY_RUN"):
        print("DRY_RUN：不提交不推送")
        return "dry"
    git("add", BRIEF_DIR)
    git("-c", "user.name=github-actions", "-c", "user.email=actions@github.com",
        "commit", "-m", commit_msg)
    git("push", "origin", "main")
    # 推送发出前把图片换成国内可达的镜像（GitHub 域名在微信里经常被拦）
    try:
        payload = json.load(open("/tmp/push_payload.json"))
        old_img = f"{SITE}/briefings/img/{TODAY_S}-table.png"
        new_img = best_img_url(TODAY_S)
        if old_img in payload["desp"] and new_img != old_img:
            payload["desp"] = payload["desp"].replace(old_img, new_img)
            json.dump(payload, open("/tmp/push_payload.json", "w"), ensure_ascii=False)
            print(f"推送图片使用镜像: {new_img}", flush=True)
    except Exception as e:
        print(f"镜像择优失败（沿用原图链接）: {e!r}", flush=True)
    return "ok"

def phase_notify():
    try:
        gen_status = json.load(open("/tmp/gen_result.json")).get("status")
    except Exception:
        gen_status = "unknown"
    if gen_status == "skipped":
        # 静默休息日：只做健康检查，网站异常才提醒
        try:
            http_get(SITE + "/")
            http_get(f"{SITE}/briefings/index.json")
            print("休息日静默跳过，网站健康检查通过")
        except Exception as e:
            server_chan(f"简报 {TODAY.month}月{TODAY.day}日｜异常",
                        f"网站健康检查失败：{e!r}\n\n{SITE}")
        return
    ok = False
    for i in range(3):
        try:
            body = http_get(f"{SITE}/briefings/index.json")
            img_ok = http_get(f"{SITE}/briefings/img/{TODAY_S}-table.png") is not None
            if TODAY_S in body:
                ok = True
                break
        except Exception as e:
            print(f"verify attempt{i}: {e}")
        time.sleep(30)
    try:
        payload = json.load(open("/tmp/push_payload.json"))
    except Exception:
        payload = None
    if ok and payload:
        server_chan(payload["title"], payload["desp"])
    elif ok:
        server_chan(f"简报 {TODAY.month}月{TODAY.day}日｜已是最新，跳过",
                    f"### 📂 [网站归档]({READER_SITE}/)\n\n今日无需更新（最新交易日已覆盖），网站运行正常。\n\n以上为市场分析，不构成投资建议。")
    else:
        server_chan(f"简报 {TODAY.month}月{TODAY.day}日｜异常",
                    f"云端任务异常：网站验证未通过（{SITE}）。请检查 GitHub Actions 运行日志。\n\n以上为市场分析，不构成投资建议。")
    print("notify done, site_ok =", ok)

def img_reachable(url, timeout=15):
    """探测图片 URL 是否返回合法 PNG 头（供挑选微信推送可用的镜像）。"""
    try:
        req = urllib.request.Request(url, headers=dict(UA))
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(8) == b"\x89PNG\r\n\x1a\n"
    except Exception:
        return False

def best_img_url(date_s):
    """GitHub 域名在国内经常被微信拦截，优先走可达的 raw 代理镜像。"""
    gh = f"{SITE}/briefings/img/{date_s}-table.png"
    raw = (f"https://raw.githubusercontent.com/lixiayang1/daily-market-briefing"
           f"/main/public/briefings/img/{date_s}-table.png")
    for u in (f"https://gh-proxy.com/{raw}", f"https://ghfast.top/{raw}", gh):
        if img_reachable(u):
            return u
    return gh  # 全部不可用时仍给原链

def phase_resend(date_s):
    """补发指定日期简报的微信推送（图表强制走 jsdelivr 镜像）。
    用于当天图片链接被微信拦截等情况；重新采集的数据与当日收盘一致。"""
    md = open(f"{BRIEF_DIR}/{date_s}.md", encoding="utf-8").read()
    weekly = "周报" in md.splitlines()[0]
    idx = json.load(open(f"{BRIEF_DIR}/index.json"))
    prev = next((b["date"] for b in idx["briefings"] if b["date"] < date_s), None)
    prev_md = open(f"{BRIEF_DIR}/{prev}.md", encoding="utf-8").read() if prev else ""
    m, _src = collect()
    v = refresh_valuations(prev_md)
    desp = build_push(m, v, weekly)
    old_img = f"{SITE}/briefings/img/{TODAY_S}-table.png"
    desp = desp.replace(old_img, best_img_url(date_s))
    if weekly:
        mon, fri = week_range(m)
        title = (f"周报 {mon.month}/{mon.day}–{fri.month}/{fri.day}｜重发｜标普 {m['SPX']['chg5']:+.1f}% "
                 f"恒指 {m['HSI']['chg5']:+.1f}% A500 {m['A500']['chg5']:+.1f}%")
    else:
        title = (f"简报 {TODAY.month}月{TODAY.day}日｜重发｜标普 {m['SPX']['day']:+.1f}% "
                 f"恒指 {m['HSI']['day']:+.1f}% A500 {m['A500']['day']:+.1f}%")
    server_chan(title, desp)
    print("resend done:", title, flush=True)

if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "gen"
    try:
        if phase == "gen":
            phase_gen()
        elif phase == "notify":
            phase_notify()
        elif phase == "resend":
            phase_resend(sys.argv[2] if len(sys.argv) > 2 else TODAY_S)
    except Exception as e:
        print("FATAL:", repr(e))
        try:
            server_chan(f"简报 {TODAY.month}月{TODAY.day}日｜异常",
                        f"云端任务执行失败：{e!r}\n\n请检查 GitHub Actions 日志。")
        finally:
            sys.exit(1)
