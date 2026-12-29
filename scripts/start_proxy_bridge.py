# -*- coding: utf-8 -*-
"""Keep the SOCKS5 -> local HTTP CONNECT bridge running for one emulator run."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
from proxy_bridge import ProxyBridge


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=int(os.environ.get("SOCKS_BRIDGE_PORT", "0")))
    parser.add_argument("--host", default=os.environ.get("SOCKS_BRIDGE_HOST", "0.0.0.0"))
    parser.add_argument(
        "--proxy-url",
        default=(config.SOCKS5_PROXY_URL or config.PROXY_URL),
    )
    args = parser.parse_args()
    if not args.proxy_url:
        print("SOCKS5_PROXY_URL is empty; nothing to bridge", file=sys.stderr)
        return 2

    bridge = ProxyBridge.start(args.proxy_url, host=args.host, port=args.port)
    print(f"bridge running on 127.0.0.1:{bridge.port}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0
    finally:
        bridge.stop()


if __name__ == "__main__":
    raise SystemExit(main())
