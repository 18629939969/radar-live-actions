"""配置加载：radar_config.yaml + secrets.local.yaml（密钥）+ 环境变量覆盖。

优先级（高 → 低）：环境变量 > secrets.local.yaml > radar_config.yaml
环境变量：CRYPTO_DINGTALK_WEBHOOK / US_STOCK_DINGTALK_WEBHOOK / DINGTALK_WEBHOOK（通用回退）、
         DINGTALK_KEYWORD、DINGTALK_SECRET
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config() -> dict:
    cfg = _read_yaml(ROOT / "radar_config.yaml")
    sec = _read_yaml(ROOT / "secrets.local.yaml").get("dingtalk", {}) or {}
    common = cfg.setdefault("common", {})
    for key in ("state_dir", "log_dir"):
        p = Path(common.get(key, key.split("_")[0]))
        common[key] = str(p if p.is_absolute() else ROOT / p)

    base = {
        "webhook": (os.getenv("DINGTALK_WEBHOOK") or sec.get("webhook") or "").strip(),
        "keyword": (os.getenv("DINGTALK_KEYWORD") or sec.get("keyword") or "").strip(),
        "secret": (os.getenv("DINGTALK_SECRET") or sec.get("secret") or "").strip(),
    }
    for market, env in (("crypto", "CRYPTO_DINGTALK_WEBHOOK"), ("us_stock", "US_STOCK_DINGTALK_WEBHOOK")):
        override = sec.get(market, {}) or {}
        d = dict(base)
        for k in ("webhook", "keyword", "secret"):
            if (override.get(k) or "").strip():
                d[k] = override[k].strip()
        if os.getenv(env):
            d["webhook"] = os.getenv(env).strip()
        cfg.setdefault(market, {})["dingtalk"] = d
    return cfg
