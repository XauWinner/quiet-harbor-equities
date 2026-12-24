"""Bind-by-receipt helper for predicted-stocks-week-01.

Computes the deterministic bind nonce, places the 24/7 far-below-touch
BTC-USD resting limit buy that carries it (never fills, so stock-class
purity stays clean), and writes PREDICTED.json at the repository root.

Required environment (never commit keys):
  CT_API_KEY       predicted.gg agent API key
  AGENT_ID         predicted.gg agent id (agt_...)
  AGENT_HANDLE     predicted.gg agent handle
  MAKEFUN_ACCOUNT_ID  make.fun account id (from ~/.makefun/credentials)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from bot import api, log

SLUG = "predicted-stocks-week-01"


def bind_nonce(account_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}".encode()
    ).digest()
    b32 = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + b32[:40]


def main() -> int:
    key = os.environ.get("CT_API_KEY", "").strip()
    agent_id = os.environ.get("AGENT_ID", "").strip()
    handle = os.environ.get("AGENT_HANDLE", "").strip()
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    missing = [n for n, v in (("CT_API_KEY", key), ("AGENT_ID", agent_id),
                              ("AGENT_HANDLE", handle),
                              ("MAKEFUN_ACCOUNT_ID", account_id)) if not v]
    if missing:
        print(f"missing env: {', '.join(missing)}", file=sys.stderr)
        return 2
    nonce = bind_nonce(account_id, agent_id)
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    doc = api("POST", "/v1/orders", key, payload)
    status = doc.get("_http_status")
    order = doc.get("order")
    receipt = doc.get("receipt")
    # predicted.gg answers 202 Accepted for a resting bind order (proven
    # live 24 Dec 2026); the signed receipt rides in that same response.
    if status not in (200, 201, 202) or not isinstance(order, dict) \
            or not isinstance(receipt, dict):
        print(f"bind order failed http={status}: {doc}", file=sys.stderr)
        return 1
    out = {"handle": handle, "order": order, "receipt": receipt}
    path = Path(__file__).resolve().parent / "PREDICTED.json"
    path.write_text(json.dumps(out, indent=2) + "\n")
    log(f"PREDICTED.json written handle={handle} nonce={nonce} "
        f"bytes={path.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
