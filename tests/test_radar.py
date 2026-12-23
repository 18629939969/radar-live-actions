"""离线测试（不联网、不发真实钉钉）。

    python tests/test_radar.py [原仓库路径，默认 ../market-monitoring；找不到则跳过等价性测试]
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ORIG = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "market-monitoring"

import common.runner as runner  # noqa: E402
from common import datasource  # noqa: E402
from common.state import RunLock  # noqa: E402
from crypto_monitor import run_once as crypto_new  # noqa: E402
from us_stock_monitor import run_once as us_new  # noqa: E402

STEP = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def make_rows(seed, n, interval, mode):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    high = close * (1 + np.abs(rng.normal(0, 0.002, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.002, n)))
    s = pd.Series(close)
    if mode in ("up", "down") and n >= 400:
        mu, sd = s.iloc[-400:].mean(), s.iloc[-400:].std()
        if mode == "up":
            high[-1] = mu + 3 * sd
        else:
            low[-1] = mu - 3 * sd
    elif mode in ("ema144", "ema169"):
        ema = s.ewm(span=144 if mode == "ema144" else 169, adjust=False).mean()
        high[-2], low[-2] = ema.iloc[-2] * 1.03, ema.iloc[-2] * 1.02
        low[-1], high[-1] = ema.iloc[-1] * 0.999, max(high[-1], ema.iloc[-1] * 1.01)
    t0 = 1_700_000_000_000 - n * STEP[interval]
    return [[t0 + i * STEP[interval], f"{close[i]:.6f}", f"{high[i]:.6f}", f"{low[i]:.6f}", f"{close[i]:.6f}",
             "1", t0 + (i + 1) * STEP[interval] - 1, "0", 1, "0", "0", "0"] for i in range(n)]


def append_quiet_bar(rows, interval):
    """追加一根窄幅 K 线（原来的 -1 变成刚收盘的 -2）。"""
    last = rows[-1]
    c = float(last[4])
    ts = int(last[0]) + STEP[interval]
    return rows + [[ts, f"{c:.6f}", f"{c * 1.00001:.6f}", f"{c * 0.99999:.6f}", f"{c:.6f}", "1", ts + STEP[interval] - 1,
                    "0", 1, "0", "0", "0"]]


def dataset(symbols, short_daily):
    modes = ["up", "down", "ema144", "ema169", "none", "none"]
    data = {}
    for si, sym in enumerate(symbols):
        for ii, iv in enumerate(["15m", "1h", "4h", "1d"]):
            n = 500
            if iv == "1d" and short_daily:
                n = [150, 200, 300, 500][si % 4]
            elif iv == "1d" and si % 5 == 0:
                n = 350
            data[(sym, iv)] = make_rows(si * 10 + ii, n, iv, modes[(si + ii) % len(modes)])
    return data


def fake_cfg(tmp: Path, **market_extra):
    def _load():
        base = {"common": {"state_dir": str(tmp / "state"), "log_dir": str(tmp / "logs"), "workers": 8,
                           "max_requests_per_sec": 0, "fail_alert": {"enabled": False}}}
        for m, kws in (("crypto", ["报警", "crypto"]), ("us_stock", ["报警", "警报", "美股"])):
            base[m] = {"source": "bitget", "keywords": kws, "round_budget_sec": 20,
                       "dingtalk": {"webhook": "https://x", "keyword": "", "secret": ""}, **market_extra}
        return base
    return _load


def run_new(mod, market, data, tmp, sender, fetch=None, **cfg_extra):
    with mock.patch.object(runner, "load_config", fake_cfg(tmp, **cfg_extra)), \
            mock.patch.object(runner, "send_dingtalk", sender):
        return runner.run_market(market, "crypto " if market == "crypto" else "美股", mod.SYMBOLS, mod.BOLL_INTERVALS,
                                 mod.EMA_INTERVALS, mod.detect, mod.DEFAULT_KEYWORDS,
                                 fetch_override=fetch or (lambda s, i, l: data[(s, i)]))


class Resp:
    def __init__(self, d):
        self._d = d

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


def run_original(path, name, data, is_us):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict("os.environ", {"CRYPTO_DINGTALK_WEBHOOK": "x", "US_STOCK_DINGTALK_WEBHOOK": "x"}):
        spec.loader.exec_module(mod)
    alerts = []

    def fake_send(msg):
        if "开机测试" not in msg:
            d = dict(line.split("：", 1) for line in msg.splitlines() if "：" in line)
            alerts.append((d["标的"], d["周期"], d["动作"]))
        return True

    def fake_sleep(sec):
        if sec == mod.SCAN_SLEEP_SECONDS:
            raise KeyboardInterrupt

    target = mod.HTTP_SESSION if is_us else mod.requests
    with mock.patch.object(target, "get", side_effect=lambda url, params=None, timeout=None:
                           Resp(data[(params["symbol"], params["interval"])])), \
            mock.patch.object(mod, "send_dingtalk", fake_send), mock.patch.object(mod.time, "sleep", fake_sleep), \
            mock.patch("builtins.print"):
        mod.main()
    return alerts


def main():
    t0 = time.time()
    # 1) 等价性：当前未收盘 K 线（pos=-1）的报警与原脚本逐条一致
    for market, mod, rel, short in (("crypto", crypto_new, "crypto_monitor/bot.py", False),
                                    ("us_stock", us_new, "us_stock_monitor/main.py", True)):
        data = dataset(mod.SYMBOLS, short)
        tmp = Path(tempfile.mkdtemp())
        s = run_new(mod, market, data, tmp, lambda *a: True)
        live = [(a[0], a[1], a[2]) for a in s["alerts"] if a[4] == -1]
        order = {(iv, sym): k for k, (iv, sym) in enumerate((iv, sym) for iv in dict.fromkeys(
            mod.BOLL_INTERVALS + mod.EMA_INTERVALS) for sym in mod.SYMBOLS)}
        live.sort(key=lambda a: order[(a[1], a[0])])
        if (ORIG / rel).is_file():
            orig = run_original(ORIG / rel, f"orig_{market}", data, market == "us_stock")
            assert live == orig, f"{market} 与原脚本不一致\n原 {orig}\n新 {live}"
            print(f"  {market}: 未收盘 K 线报警与 GitHub 原脚本逐条一致（{len(live)} 条）: OK")
        else:
            print(f"  {market}: 未找到原仓库，跳过等价性对比（{len(live)} 条）")
        sent2 = []
        run_new(mod, market, data, tmp, lambda m, *a: sent2.append(m) or True)
        assert not sent2, "同一批 K 线第二次运行出现重复推送"
    print("  同一批 K 线重复运行（模拟 cron 重启）：0 条重复推送: OK")

    # 2) 刚收盘补报 + 同 K 线不重复
    tmp = Path(tempfile.mkdtemp())
    sym, iv = "BTCUSDT", "15m"
    base = make_rows(7, 500, iv, "up")                       # 当前未收盘 K 线触碰布林上轨
    later = append_quiet_bar(base, iv)                        # 下一根开出后，该 K 线变成“刚收盘”
    quiet = {(s, i): make_rows(99, 500, i, "none") for s in crypto_new.SYMBOLS for i in ("15m", "1h", "4h", "1d")}
    d1, d2 = dict(quiet), dict(quiet)
    d1[(sym, iv)], d2[(sym, iv)] = base, later
    m1, m2 = [], []
    run_new(crypto_new, "crypto", d1, tmp, lambda m, *a: m1.append(m) or True)
    run_new(crypto_new, "crypto", d2, tmp, lambda m, *a: m2.append(m) or True)
    hit1 = [m for m in m1 if sym in m and "布林上轨" in m and f"周期：{iv}" in m]
    hit2 = [m for m in m2 if sym in m and "布林上轨" in m and f"周期：{iv}" in m]
    assert len(hit1) == 1 and "刚收盘补报" not in hit1[0], m1
    assert not hit2, f"盘中已推送过的 K 线收盘后被重复推送：{hit2}"
    print("  盘中已推送的 K 线收盘后不再重复推（去重键 symbol+interval+K线时间戳）: OK")

    tmp = Path(tempfile.mkdtemp())                           # 盘中漏检（定时延迟）→ 收盘后补报
    m3, m4 = [], []
    run_new(crypto_new, "crypto", d2, tmp, lambda m, *a: m3.append(m) or True)
    run_new(crypto_new, "crypto", d2, tmp, lambda m, *a: m4.append(m) or True)
    hit3 = [m for m in m3 if sym in m and "布林上轨" in m and f"周期：{iv}" in m]
    assert len(hit3) == 1 and "【刚收盘补报】" in hit3[0] and "已收盘" in hit3[0], m3
    assert not [m for m in m4 if sym in m and f"周期：{iv}" in m]
    print("  盘中漏掉的触碰在刚收盘后补报（标明「刚收盘补报」），且只补报一次: OK")
    print("    示例消息：" + hit3[0].replace("\n", " | "))

    # 3) 去重状态文件只在有新报警时变化；运行时信息分离
    af = tmp / "state" / "crypto_alerts.json"
    before = af.read_bytes()
    run_new(crypto_new, "crypto", d2, tmp, lambda *a: True)
    assert af.read_bytes() == before and (tmp / "state" / "crypto_runtime.json").is_file()
    print("  无新报警时 state/crypto_alerts.json 字节不变（Actions 不会提交），运行时信息另存 runtime.json: OK")

    # 4) 单标的超时不阻塞，整轮受时间预算约束
    tmp = Path(tempfile.mkdtemp())

    def slow(s, i, l):
        if s == "ETHUSDT":
            time.sleep(4)
        return quiet[(s, i)]
    t = time.time()
    r = run_new(crypto_new, "crypto", quiet, tmp, lambda *a: True, fetch=slow, round_budget_sec=1.5)
    el = time.time() - t
    assert r["timeout"] == 4 and r["ok"] == 44 and el < 3, (r, el)
    print(f"  单个标的卡住时只跳过该标的（超时 {r['timeout']} / 成功 {r['ok']}），整轮 {el:.1f}s 受预算约束: OK")

    # 5) HTTP 超时参数 + Bitget 合约列表过滤
    sess = mock.Mock()
    sess.get.return_value = mock.Mock(status_code=200, json=lambda: {"code": "00000", "data": [
        ["1700000000000", "1", "2", "0.5", "1.5", "9", "13"], ["1700000900000", "2", "3", "1", "2.5", "10", "25"]]})
    with mock.patch.object(datasource, "thread_session", return_value=sess), \
            mock.patch.object(datasource, "bitget_listed_symbols", return_value={"BTCUSDT"}):
        src = datasource.KlineSource("bitget", {}, lambda *_: None, rate_per_sec=0)
        rows = src.fetch("BTCUSDT", "15m")
        assert sess.get.call_args.kwargs["timeout"] == (5, 10)
        assert rows[1][0] == 1700000900000 and rows[1][6] == 1700000900000 + 900_000 - 1
        n_calls = sess.get.call_count
        try:
            src.fetch("RAYUSDT", "15m")
            raise AssertionError("未过滤")
        except datasource.SymbolUnsupported:
            assert sess.get.call_count == n_calls
    print("  HTTP timeout=(5,10)、Bitget K 线转币安格式、Bitget 不存在的标的不发请求直接跳过: OK")

    # 5b) 日线历史翻页：最新接口只给 90 根 → history-candles 向前补齐到 500 根，无重复、升序
    D = 86_400_000
    now_bar = 1_766_448_000_000
    all_ts = [now_bar - k * D for k in range(700)][::-1]          # 上线以来 700 根

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/candles"):
            sel = all_ts[-90:]
        else:
            end, start = params["endTime"], params.get("startTime", 0)
            sel = [t for t in all_ts if start <= t <= end][-params["limit"]:]
        data = [[str(t), "1", "2", "0.5", "1.5", "9", "13"] for t in sel]
        return mock.Mock(status_code=200, json=lambda d=data: {"code": "00000", "data": d})
    sess2 = mock.Mock()
    sess2.get.side_effect = fake_get
    with mock.patch.object(datasource, "thread_session", return_value=sess2), \
            mock.patch.object(datasource, "bitget_listed_symbols", return_value={"ETHUSDT"}):
        rows = datasource.KlineSource("bitget", {}, lambda *_: None, rate_per_sec=0).fetch("ETHUSDT", "1d", 500)
    ts_list = [r[0] for r in rows]
    assert len(rows) == 500 and ts_list == sorted(set(ts_list)) and ts_list[-1] == now_bar, (len(rows), ts_list[-3:])
    assert all(c.kwargs["timeout"] == (5, 10) for c in sess2.get.call_args_list)
    print(f"  日线历史翻页：最新接口 90 根 → 补齐 500 根（{sess2.get.call_count} 次请求，无重复、升序）: OK")

    # 6) 文件锁
    tmp = Path(tempfile.mkdtemp())
    hold = RunLock(tmp / "state" / "crypto.lock")
    assert hold.acquire()
    assert run_new(crypto_new, "crypto", quiet, tmp, lambda *a: True)["skipped"] == "locked"
    hold.release()
    print("  文件锁：上一轮未结束时本轮跳过: OK")
    print(f"全部通过 ✅（{time.time() - t0:.1f}s）")


if __name__ == "__main__":
    main()
