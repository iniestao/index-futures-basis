# -*- coding: utf-8 -*-
"""抓取四指数成分与权重（中证官网 closeweight.xls），并派生成分股清单

2026-12-22 新增：定期调仓检测与锚点自动落库。
closeweight.xls 是月末权重（滞后约1个月），而 6/12 月半年度调仓在第二个周五收市后
生效 —— 生效日到月末文件发布之间（约 3-7 周）成分已变、锚点仍旧，DPV 会用错成分。
故每运行日比对 cons/{idx}cons.xls（调仓后最新成分名单，无权重）与最新锚点：
成分有差异且生效日锚点不存在时，自动构建锚点文件——留任成员沿用最新锚点权重、
新进成员按「流通市值 × 留任成员 w/流通市值 中位校准因子」估计、全体归一到 100。
新进权重为近似值（流通市值代理 ≠ 中证自由流通市值，且未模拟分级靠档/上限约束），
待月末 closeweight 发布后由正式锚点自然覆盖后续期间。
"""
import io, os, sys, time, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import PROJ, RAW, PRODUCTS, env_setup
env_setup()
import requests
import pandas as pd

BASE = ("https://oss-ch.csindex.com.cn/static/html/csindex/"
        "public/uploads/file/autofile/closeweight/")
CONS_BASE = ("https://oss-ch.csindex.com.cn/static/html/csindex/"
             "public/uploads/file/autofile/cons/")
QT_URL = "https://qt.gtimg.cn/q="

def fetch_one(code):
    url = BASE + f"{code}closeweight.xls"
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=40)
            if r.status_code == 200 and len(r.content) > 5000:
                return r.content
        except Exception as e:
            print(f"  retry {code} #{attempt}: {e}")
        time.sleep(3)
    return None

def fetch_cons_codes(idx):
    """调仓后最新成分名单（cons/{idx}cons.xls，无权重）；失败返回 None"""
    for attempt in range(3):
        try:
            r = requests.get(CONS_BASE + f"{idx}cons.xls", timeout=60)
            if r.status_code == 200 and len(r.content) > 5000:
                df = pd.read_excel(io.BytesIO(r.content))
                ccol = [c for c in df.columns if "成份券代码" in str(c) or "成分券代码" in str(c)][0]
                return set(df[ccol].astype(int).astype(str).str.zfill(6))
        except Exception as e:
            print(f"  retry cons {idx} #{attempt}: {type(e).__name__} {str(e)[:60]}")
        time.sleep(3)
    return None

def fetch_float_mv(codes):
    """腾讯行情批量取流通市值(亿)。返回 {code: 亿}；缺的代码不出现在结果里"""
    out = {}
    def qprefix(c):
        return ("sh" if c.startswith("6") else "sz") + c
    lst = sorted(codes)
    for i in range(0, len(lst), 60):
        for attempt in range(3):
            try:
                r = requests.get(QT_URL + ",".join(qprefix(c) for c in lst[i:i+60]), timeout=30)
                txt = r.content.decode("gbk", errors="replace")
                ok = 0
                for line in txt.strip().split(";"):
                    line = line.strip()
                    if not line or '="' not in line:
                        continue
                    sym, val = line.split('="', 1)
                    f = val.rstrip('"').split("~")
                    if len(f) > 45 and f[2]:
                        code = sym.split("v_")[1][2:]
                        out[code] = float(f[45])   # 流通市值(亿)
                        ok += 1
                if ok:
                    break
            except Exception as e:
                print(f"  retry qt.gtimg #{attempt}: {type(e).__name__} {str(e)[:60]}")
            time.sleep(2)
        time.sleep(0.3)
    return out

def latest_anchor(idx):
    """返回 (日期 'YYYYMMDD', {code6: weight}) 最新锚点；无则 (None, {})"""
    best_d, best_map = None, {}
    for fp in os.listdir(os.path.join(RAW, "weights")):
        if not fp.startswith(f"{idx}.SH_") or not fp.endswith(".csv"):
            continue
        d = fp.replace(f"{idx}.SH_", "").replace(".csv", "")
        if not (len(d) == 8 and d.isdigit()):
            continue
        if best_d is None or d > best_d:
            best_d = d
    if best_d is None:
        return None, {}
    try:
        df = pd.read_csv(os.path.join(RAW, "weights", f"{idx}.SH_{best_d}.csv"),
                         dtype={"wind_code": str})
        return best_d, {w[:6]: float(wt) for w, wt in zip(df["wind_code"], df["i_weight"])}
    except Exception:
        return best_d, {}

def rebalance_effective_date(today):
    """最近一次半年度调仓生效日（6/12月第二个周五后的第一个周一，简化为+3天）≤ today"""
    cands = []
    for y in (today.year, today.year - 1):
        for m in (6, 12):
            d2 = datetime.date(y, m, 8 + (4 - datetime.date(y, m, 1).weekday()) % 7)  # 第二个周五
            eff = d2 + datetime.timedelta(days=3)                                     # 下一交易日(近似周一)
            cands.append(eff)
    cands = [d for d in cands if d <= today]
    return max(cands) if cands else None

def ensure_rebalance_anchor(idx, prod):
    """成分有变化且生效日锚点缺失时，自动构建调仓锚点文件"""
    cons_set = fetch_cons_codes(idx)
    if not cons_set:
        print(f"[WARN] {prod} {idx}: cons 名单获取失败，跳过调仓检测")
        return
    d_latest, wmap = latest_anchor(idx)
    if d_latest and set(wmap) == cons_set:
        return  # 成分无变化
    today = datetime.date.today()
    eff = rebalance_effective_date(today)
    if eff is None:
        return
    arch = os.path.join(RAW, "weights", f"{idx}.SH_{eff:%Y%m%d}.csv")
    if os.path.exists(arch):
        return
    base_map = wmap  # d_latest 的权重（留任沿用）
    added = sorted(cons_set - set(base_map))
    removed = sorted(set(base_map) - cons_set)
    if not added and not removed:
        return
    print(f"[REBALANCE] {prod} {idx}: 成分变化（最新锚点 {d_latest} vs cons 当前名单）"
          f" 调入 {len(added)} 调出 {len(removed)} -> 构建锚点 {eff:%Y-%m-%d}")
    # 优先尝试官方生效日权重文件（调仓窗口期中证官网/相关渠道可能提供，
    # URL 模式 closeweight/{idx}closeweight{YYYYMMDD}.xls；2026-12 实测 404，留作探测）
    try:
        r = requests.get(BASE + f"{idx}closeweight{eff:%Y%m%d}.xls", timeout=60)
        if r.status_code == 200 and len(r.content) > 5000:
            odf = pd.read_excel(io.BytesIO(r.content))
            oc = [c for c in odf.columns if "成分券代码" in str(c) or "成份券代码" in str(c)][0]
            ow = [c for c in odf.columns if "权重" in str(c) and "%" in str(c)][0]
            oe = [c for c in odf.columns if "交易所" in str(c)][0]
            ocodes = odf[oc].astype(int).astype(str).str.zfill(6)
            osuffix = odf[oe].map(lambda s: ".SH" if "Shanghai" in str(s)
                                  else (".BJ" if "Beijing" in str(s) else ".SZ"))
            pd.DataFrame({"wind_code": ocodes + osuffix,
                          "i_weight": pd.to_numeric(odf[ow]).round(4).to_numpy()}).to_csv(
                arch, index=False, encoding="utf-8-sig")
            print(f"[OK] archived OFFICIAL rebalance anchor -> weights/{idx}.SH_{eff:%Y%m%d}.csv")
            return
    except Exception:
        pass
    mv = fetch_float_mv(set(added) | set(base_map))
    # 校准因子：留任成员 官方权重/流通市值 中位数（剔除 5*MAD 离群）
    import statistics
    ratios = [w / mv[c] for c, w in base_map.items() if mv.get(c, 0) > 0]
    if ratios:
        med = statistics.median(ratios)
        mad = statistics.median([abs(r - med) for r in ratios]) or 1e-12
        gam = statistics.median([r for r in ratios if abs(r - med) < 5 * mad])
    else:
        gam = None
    new_est = {c: mv[c] * gam for c in added if mv.get(c, 0) > 0} if gam else {}
    no_mv = [c for c in added if c not in new_est]
    if no_mv:
        avg = sum(new_est.values()) / max(len(new_est), 1) if new_est else 0.0
        for c in no_mv:
            new_est[c] = avg
    total = sum(base_map.values()) + sum(new_est.values())
    if total <= 0:
        print(f"[WARN] {prod} {idx}: 锚点构建失败（权重全 0）")
        return
    k = 100.0 / total
    final = {**{c: w * k for c, w in base_map.items()}, **{c: w * k for c, w in new_est.items()}}
    rows = sorted(((c + (".SH" if c.startswith("6") else ".SZ"), w) for c, w in final.items()),
                  key=lambda x: -x[1])
    pd.DataFrame({"wind_code": [r[0] for r in rows],
                  "i_weight": [round(r[1], 4) for r in rows]}).to_csv(
        arch, index=False, encoding="utf-8-sig")
    print(f"[OK] archived rebalance anchor -> weights/{idx}.SH_{eff:%Y%m%d}.csv "
          f"({len(rows)} rows; 新进权重为流通市值近似，待月末 closeweight 修正)")

def main():
    universe_rows = []
    for prod, cfg in PRODUCTS.items():
        idx = cfg["index"]
        raw = fetch_one(idx)
        if raw is None:
            print(f"[FAIL] {prod} {idx} closeweight")
            continue
        df = pd.read_excel(io.BytesIO(raw))
        # 列：日期Date / 指数代码 / ... / 成份券代码Constituent Code / 成份券名称Constituent Name / 权重(%)
        wcol = [c for c in df.columns if "权重" in str(c)][0]
        ccol = [c for c in df.columns if "成份券代码" in str(c) or "成分券代码" in str(c)][0]
        ncol = [c for c in df.columns if "成份券名称" in str(c) or "成分券名称" in str(c)][0]
        dcol = [c for c in df.columns if "日期" in str(c)][0]
        df["_code"] = df[ccol].astype(str).str.zfill(6)
        out = pd.DataFrame({
            "product": prod,
            "index_code": idx,
            "weight_date": pd.to_datetime(df[dcol].astype(str), format="%Y%m%d", errors="coerce").dt.date.astype(str),
            "stock_code": df["_code"],
            "stock_name": df[ncol].astype(str),
            "weight_pct": pd.to_numeric(df[wcol], errors="coerce"),
        })
        out = out.dropna(subset=["weight_pct"])
        out.to_csv(os.path.join(RAW, "weights", f"{prod}_weights.csv"), index=False, encoding="utf-8-sig")
        print(f"[OK] {prod} {idx}: rows={len(out)}, weight_date={out['weight_date'].iloc[0]}, sum={out['weight_pct'].sum():.2f}")

        # ---- 月末权重落库：把中证最新已发布月末数据按历史月度文件格式归档 ----
        # closeweight.xls 为最近已发布月末权重（滞后约1个月）。若无该月末文件则落库，
        # 使月度历史序列随时间自动滚动补全，避免历史权重断档。
        wd = str(out["weight_date"].iloc[0]).replace("-", "")
        arch = os.path.join(RAW, "weights", f"{idx}.SH_{wd}.csv")
        if not os.path.exists(arch):
            arch_df = pd.DataFrame({
                "wind_code": [c + (".SH" if str(c).startswith("6") else ".SZ")
                              for c in out["stock_code"]],
                "i_weight": out["weight_pct"].to_numpy(),
            })
            arch_df.to_csv(arch, index=False, encoding="utf-8-sig")
            print(f"[OK] archived monthly weights -> weights/{idx}.SH_{wd}.csv ({len(arch_df)} rows)")
        else:
            print(f"[skip] weights/{idx}.SH_{wd}.csv already exists")

        # ---- 定期调仓检测：cons 名单 vs 最新锚点，成分变化则自动落生效日锚点 ----
        try:
            ensure_rebalance_anchor(idx, prod)
        except Exception as e:
            print(f"[WARN] {prod} {idx}: 调仓检测失败 {type(e).__name__}: {e}")

        for _, r in out.iterrows():
            universe_rows.append((r["stock_code"], prod))

    # 历史月度权重文件（静态）的成分并集也纳入 universe：
    # 历史成分（后被调出/退市前）的分红事件参与历史 DPV 计算，必须有分红数据
    import glob as _glob
    for fp in _glob.glob(os.path.join(RAW, "weights", "*.SH_*.csv")):
        try:
            hw = pd.read_csv(fp)
            if "wind_code" in hw.columns:
                for c in hw["wind_code"].astype(str).str[:6].unique():
                    universe_rows.append((c, "hist"))
        except Exception:
            continue

    uni = pd.DataFrame(universe_rows, columns=["stock_code", "in_products"])
    uni_grouped = uni.groupby("stock_code")["in_products"].apply(lambda s: "|".join(sorted(s))).reset_index()
    uni_grouped.to_csv(os.path.join(RAW, "universe_all.csv"), index=False, encoding="utf-8-sig")
    print(f"[OK] universe: {len(uni_grouped)} unique stocks -> data_raw/universe_all.csv")

if __name__ == "__main__":
    main()
