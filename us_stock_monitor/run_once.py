"""美股合约 BOLL / EMA / Vegas 盘中首次触碰监控 —— 单次运行版（cron / GitHub Actions）。

    python us_stock_monitor/run_once.py            # 扫描一轮后退出
    python us_stock_monitor/run_once.py --dry-run  # 只打印会触发的报警，不推送、不记录去重

策略（标的、周期、BOLL 400/2.0、EMA 144/169、分指标 K 线门槛、触发条件与优先级）与 market-monitoring v1.2.0
main.py 一致；按合约行情 7×24 扫描。额外复查“刚收盘 K 线 vs 再上一根”，推送时标明「刚收盘补报」。
数据源默认 Bitget U 本位合约（radar_config.yaml → us_stock.source），Bitget 上不存在的标的自动跳过。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.runner import run_market  # noqa: E402

# ==========================================
# 监控标的和周期（与原 main.py 一致）
# ==========================================
SYMBOLS = [
    "MUUSDT",
    "SNDKUSDT",
    "NVDAUSDT",
    "AMDUSDT",
    "SKHYNIXUSDT",  # 原 000660.KS（SK海力士）
    "INTCUSDT",
    "CRDOUSDT",
    "AAPLUSDT",
    "METAUSDT",
    "MSFTUSDT",
    "GOOGLUSDT",    # 原 GOOG
    "MSTRUSDT",
    "BABAUSDT",
    "CRCLUSDT",
    "AMZNUSDT",
    "NFLXUSDT",
    "COINUSDT",
    "TSLAUSDT",
    "AVGOUSDT",
    "ORCLUSDT",
    "HOODUSDT",
    "HK1810USDT",   # 原 1810.HK（小米集团）
    "ARMUSDT",
    "TSMUSDT",      # 原 TSM（台积电）
    "NOKUSDT",      # 原 NOKIA.HE（诺基亚）
    "SONYUSDT",
]

BOLL_INTERVALS = ["15m", "1h", "4h", "1d"]
EMA_INTERVALS = ["1h", "4h", "1d"]

# 指标所需最少 K 线根数（BOLL 窗口 400；Vegas 最长 EMA 为 169）
BOLL_MIN_BARS = 400
EMA_MIN_BARS = 169

DEFAULT_KEYWORDS = ["报警", "美股"]

KLINE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume", "close_time", "quote_asset_volume",
                 "trades", "taker_buy_base", "taker_buy_quote", "ignore"]


def _signal(df: pd.DataFrame, c: int, p: int, boll_ready: bool, ema_ready: bool) -> str:
    """以 df.iloc[c] 为“当前 K 线”、df.iloc[p] 为“上一根”，执行原 main.py 的首次触碰判断（逐行沿用）。"""
    curr = df.iloc[c]
    prev = df.iloc[p]

    c_high = curr["high"]
    c_low = curr["low"]

    p_high = prev["high"]
    p_low = prev["low"]

    msg = ""

    # 与原脚本相同的首次触碰条件及优先级
    if boll_ready:
        bbu_c = curr["BBU"]
        bbl_c = curr["BBL"]
        bbu_p = prev["BBU"]
        bbl_p = prev["BBL"]

        if pd.notna(bbu_c) and pd.notna(bbu_p):
            if p_high < bbu_p and c_high >= bbu_c:
                msg = "首次触碰【布林上轨】"
            elif p_low > bbl_p and c_low <= bbl_c:
                msg = "首次触碰【布林下轨】"

    if not msg and ema_ready:
        e144_c = curr["EMA_144"]
        e169_c = curr["EMA_169"]
        e144_p = prev["EMA_144"]
        e169_p = prev["EMA_169"]

        if (
            (p_low > e144_p and c_low <= e144_c)
            or (p_high < e144_p and c_high >= e144_c)
        ):
            msg = "首次触碰【Vegas 144】"
        elif (
            (p_low > e169_p and c_low <= e169_c)
            or (p_high < e169_p and c_high >= e169_c)
        ):
            msg = "首次触碰【Vegas 169】"

    return msg


def detect(data: list, check_boll: bool, check_ema: bool) -> dict:
    """返回两个判断点：pos=-1 当前未收盘 K 线（原逻辑），pos=-2 刚收盘 K 线（兜底补报）。"""
    bar_count = len(data)
    boll_ready = check_boll and bar_count >= BOLL_MIN_BARS
    ema_ready = check_ema and bar_count >= EMA_MIN_BARS

    if not boll_ready and not ema_ready:
        min_needed = EMA_MIN_BARS if check_ema else BOLL_MIN_BARS
        return {"status": "insufficient", "note": f"K线不足：{bar_count} 根，至少需要 {min_needed} 根"}

    boll_deferred = check_boll and not boll_ready  # K 线不足 400 根：本周期暂不算 BOLL，只检测 Vegas

    df = pd.DataFrame(data, columns=KLINE_COLUMNS)

    df["close"] = df["close"].astype(float)
    df["high"] = df["high"].astype(float)
    df["low"] = df["low"].astype(float)

    if boll_ready:
        sma = df["close"].rolling(window=400).mean()
        std = df["close"].rolling(window=400).std()

        df["BBU"] = sma + 2.0 * std
        df["BBL"] = sma - 2.0 * std

    if ema_ready:
        df["EMA_144"] = df["close"].ewm(span=144, adjust=False).mean()
        df["EMA_169"] = df["close"].ewm(span=169, adjust=False).mean()

    signals = [{"pos": pos, "msg": _signal(df, pos, pos - 1, boll_ready, ema_ready),
                "timestamp": int(df.iloc[pos]["timestamp"])} for pos in (-1, -2)]
    return {"status": "ok", "signals": signals, "close": float(df.iloc[-1]["close"]),
            "boll_deferred": boll_deferred}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="美股合约盘中首次触碰监控（单次运行）")
    ap.add_argument("--dry-run", action="store_true", help="不推送、不记录去重")
    args = ap.parse_args(argv)
    s = run_market("us_stock", "美股", SYMBOLS, BOLL_INTERVALS, EMA_INTERVALS, detect, DEFAULT_KEYWORDS,
                   dry_run=args.dry_run)
    return 0 if s["skipped"] or s["ok"] or not (s["failed"] or s["timeout"]) else 1


if __name__ == "__main__":
    sys.exit(main())
