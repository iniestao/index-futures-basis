# -*- coding: utf-8 -*-
"""四指数日线（中证指数官网主源 + 新浪备用），2015-01-01 起

2026-12-21 修复：
- 新浪源自 2026-11-13 起在 GitHub Actions（Azure 海外 IP）上被拒，且旧版脚本
  吞掉异常仍 exit 0，导致指数数据静默冻结五周无人察觉。
- 改为中证指数官网 csindex 主源（对海外 IP 相对宽容、权威）；腾讯、新浪依次为备用。
- 任一品种三源均失败 -> exit 1，让 run_daily 报 PARTIAL FAILURE。
- check_data_quality.py 配套新增「指数数据过期」哨兵（指数最后日期 < 期货最后日期）。
"""
import os, sys, time
from datetime import date
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW, PRODUCTS, START, env_setup
env_setup()
import pandas as pd

CUTOFF = "2014-12-01"  # 与原口径一致，早于 START(2015-01-01) 留缓冲
CST_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CST_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def fetch_csindex(index_code: str) -> pd.DataFrame:
    """中证指数官网历史行情，一次请求拉全量（2014-12 起）"""
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = CST_UA
    r = s.get(CST_URL, params={
        "indexCode": index_code,
        "startDate": "20141201",
        "endDate": date.today().strftime("%Y%m%d"),
    }, timeout=30)
    r.raise_for_status()
    data = r.json().get("data") or []
    if not data:
        raise RuntimeError("csindex empty payload")
    df = pd.DataFrame(data)
    df["date"] = pd.to_datetime(df["tradeDate"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
    df = df.dropna(subset=["close"])
    df = df[df["date"] >= CUTOFF][["date", "open", "high", "low", "close"]]
    if df.empty:
        raise RuntimeError("csindex filtered empty")
    return df.sort_values("date").reset_index(drop=True)


def fetch_sina(sina_idx: str) -> pd.DataFrame:
    """新浪源（备用）：akshare"""
    import akshare as ak
    df = ak.stock_zh_index_daily(symbol=sina_idx)
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df[df["date"] >= CUTOFF][["date", "open", "high", "low", "close"]]
    return df.sort_values("date").reset_index(drop=True)


def fetch_tx(sina_idx: str) -> pd.DataFrame:
    """腾讯源（备用，对海外 IP 最宽容）：akshare，页面循环抓取较慢"""
    import akshare as ak
    df = ak.stock_zh_index_daily_tx(symbol=sina_idx)
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df[df["date"] >= CUTOFF][["date", "open", "high", "low", "close"]]
    if df.empty:
        raise RuntimeError("tx filtered empty")
    return df.sort_values("date").reset_index(drop=True)


def fetch_with_fallback(prod, cfg):
    """主源 csindex 3 次 -> 腾讯 2 次 -> 新浪 2 次；全部失败返回 None"""
    for attempt in range(3):
        try:
            df = fetch_csindex(cfg["index"])
            return df, "csindex"
        except Exception as e:
            print(f"  csindex retry {prod} #{attempt}: {type(e).__name__} {str(e)[:80]}")
            time.sleep(5)
    for attempt in range(2):
        try:
            df = fetch_tx(cfg["sina_idx"])
            return df, "tx"
        except Exception as e:
            print(f"  tx retry {prod} #{attempt}: {type(e).__name__} {str(e)[:80]}")
            time.sleep(5)
    for attempt in range(2):
        try:
            df = fetch_sina(cfg["sina_idx"])
            return df, "sina"
        except Exception as e:
            print(f"  sina retry {prod} #{attempt}: {type(e).__name__} {str(e)[:80]}")
            time.sleep(5)
    return None, None


def main():
    failed = []
    for prod, cfg in PRODUCTS.items():
        out_path = os.path.join(RAW, "index", f"{prod}_{cfg['sina_idx']}.csv")
        # 每次全量重抓（单指数十年日线仅数百KB，覆盖式写入保证增量更新）
        df, src = fetch_with_fallback(prod, cfg)
        if df is None:
            print(f"[FAIL] {prod}: csindex 与新浪均失败，保留旧文件")
            failed.append(prod)
        else:
            df.to_csv(out_path, index=False, encoding="utf-8-sig")
            print(f"[OK] {prod} ({src}): rows={len(df)}, {df['date'].iloc[0]}~{df['date'].iloc[-1]}")
        time.sleep(1)
    if failed:
        print(f"FAILED products: {failed}")
        sys.exit(1)


if __name__ == "__main__":
    main()
