#!/usr/bin/env python3
"""Main proxy launcher. proxy_server.py must sit beside this file and must be
the per-instance copy whose SO_BINDTODEVICE device matches VPNGATE_DEV
(generate it from the AimiliVPN upstream proxy_server.py with sed, see
SKILL.md deployment steps). Port comes from VPNGATE_PROXY_PORT."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proxy_server

proxy_server.start_proxy_server("127.0.0.1", int(os.environ.get("VPNGATE_PROXY_PORT", "7929")))
