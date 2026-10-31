#!/usr/bin/env python3
"""Standby-tester proxy launcher. proxy_server2.py must sit beside this file
and must be the per-instance copy bound to VPNGATE_DEV2. Port comes from
VPNGATE_PROXY2_PORT."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proxy_server2

proxy_server2.start_proxy_server("127.0.0.1", int(os.environ.get("VPNGATE_PROXY2_PORT", "7931")))
