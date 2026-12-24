"""Sandbox entrypoint for predicted-stocks-week-01 (program/v1).

Copies PREDICTED.json from the repository root (/bot) to
/output/PREDICTED.json after validating it against the bind gate:
valid JSON within 16,384 bytes, a handle, an mf1:<40-char base32>
bind nonce on a far-below-touch BTC-USD resting order, and a signed
receipt. A placeholder or malformed bind file fails loudly here
instead of scoring zero at the deadline reading.

Live trading runs outside the sandbox (bot.py); the sandbox has no
network and env_secrets: false.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
MAX_BIND_BYTES = 16_384


def validate_bind(raw: bytes) -> dict:
    if len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json is {len(raw)} bytes, cap is {MAX_BIND_BYTES}")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must be a JSON object")
    handle = doc.get("handle")
    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(handle, str) or not handle or handle.startswith("<"):
        raise ValueError("PREDICTED.json handle missing or placeholder")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json needs order and receipt objects")
    nonce = order.get("client_order_id", "")
    if not NONCE_RE.match(str(nonce)):
        raise ValueError("bind order client_order_id is not an mf1: nonce")
    if receipt.get("client_order_id") != nonce:
        raise ValueError("receipt nonce does not match order nonce")
    if not receipt.get("signature") or str(receipt["signature"]).startswith("<"):
        raise ValueError("receipt signature missing or placeholder")
    if order.get("symbol") != "BTC-USD" or order.get("asset_class") != "crypto":
        raise ValueError("bind order must be the BTC-USD crypto resting order")
    if str(order.get("limit_price")) != "1" or str(order.get("qty")) != "0.0001":
        raise ValueError("bind order must be far below touch (qty 0.0001 @ $1)")
    return doc


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    try:
        raw = src.read_bytes()
        validate_bind(raw)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"PREDICTED.json invalid: {exc}", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, output_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
