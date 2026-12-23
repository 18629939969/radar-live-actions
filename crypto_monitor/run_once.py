"""加密货币 BOLL / EMA / Vegas 盘中首次触碰监控 —— 单次运行版（cron / GitHub Actions）。

    python crypto_monitor/run_once.py            # 扫描一轮后退出
    python crypto_monitor/run_once.py --dry-run  # 只打印会触发的报警，不推送、不记录去重

策略（标的、周期、BOLL 400/2.0、EMA 144/169、触发条件与优先级）与 market-monitoring v1.2.0 bot.py 一致。
在原有“当前未收盘 K 线 vs 上一根”判断之外，额外用同一套条件复查“刚收盘 K 线 vs 再上一根”，
补报定时延迟/跨整点期间漏掉的触碰（推送时标明「刚收盘补报」）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.runner import run_market  # noqa: E402

# ==========================================
# 监控币种和周期（与原 bot.py 一致）
# ==========================================
SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "HYPEUSDT",
    "AAVEUSDT",
    "PAXGUSDT",
    "SUIUSDT",
    "ZECUSDT",
    "NEARUSDT",
    "RAYUSDT",
]

BOLL_INTERVALS = ["15m", "1h", "4h", "1d"]
EMA_INTERVALS = ["1h", "4h", "1d"]

# 原脚本钉钉关键词兜底：消息自动确保包含“报警”与“crypto”
DEFAULT_KEYWORDS = ["报警", "crypto"]

KLINE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume", "close_time", "quote_asset_volume",
                 "trades", "taker_buy_base", "taker_buy_quote", "ignore"]


def _signal(df: pd.DataFrame, c: int, p: int, check_boll: bool, check_ema: bool) -> str:
    """以 df.iloc[c] 为“当前 K 线”、df.iloc[p] 为“上一根”，执行原脚本的首次触碰判断（条件与优先级逐行沿用）。"""
    curr = df.iloc[c]
    prev = df.iloc[p]

    c_high = curr["high"]
    c_low = curr["low"]

    p_high = prev["high"]
    p_low = prev["low"]

    msg = ""

    # 与原脚本相同的首次触碰条件及优先级
    if check_boll:
        bbu_c = curr["BBU"]
        bbl_c = curr["BBL"]
        bbu_p = prev["BBU"]
        bbl_p = prev["BBL"]

        if p_high < bbu_p and c_high >= bbu_c:
            msg = "首次触碰【布林上轨】"
        elif p_low > bbl_p and c_low <= bbl_c:
            msg = "首次触碰【布林下轨】"

    if not msg and check_ema:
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
    if len(data) < 400:
        return {"status": "insufficient", "note": f"K线不足：{len(data)} 根，至少需要 400 根"}

    df = pd.DataFrame(data, columns=KLINE_COLUMNS)

    df["close"] = df["close"].astype(float)
    df["high"] = df["high"].astype(float)
    df["low"] = df["low"].astype(float)

    if check_boll:
        sma = df["close"].rolling(window=400).mean()
        std = df["close"].rolling(window=400).std()

        df["BBU"] = sma + 2.0 * std
        df["BBL"] = sma - 2.0 * std

    if check_ema:
        df["EMA_144"] = df["close"].ewm(span=144, adjust=False).mean()
        df["EMA_169"] = df["close"].ewm(span=169, adjust=False).mean()

    signals = [{"pos": pos, "msg": _signal(df, pos, pos - 1, check_boll, check_ema),
                "timestamp": int(df.iloc[pos]["timestamp"])} for pos in (-1, -2)]
    return {"status": "ok", "signals": signals, "close": float(df.iloc[-1]["close"])}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="crypto 盘中首次触碰监控（单次运行）")
    ap.add_argument("--dry-run", action="store_true", help="不推送、不记录去重")
    args = ap.parse_args(argv)
    s = run_market("crypto", "crypto ", SYMBOLS, BOLL_INTERVALS, EMA_INTERVALS, detect, DEFAULT_KEYWORDS,
                   dry_run=args.dry_run)
    return 0 if s["skipped"] or s["ok"] or not (s["failed"] or s["timeout"]) else 1


if __name__ == "__main__":
    sys.exit(main())
