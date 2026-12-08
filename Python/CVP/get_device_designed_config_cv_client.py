#!/usr/bin/env python3
"""Fetch designed (intended) config for one device via Compliance."""

import argparse
import sys
from pathlib import Path
from urllib.parse import urlsplit

from cloudvision.compliance import ComplianceClient
from cloudvision.compliance.gen import compliancecheck_pb2 as pb2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True, help="e.g. www.arista.io or 192.0.2.10:443")
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--device-id", required=True, help="device serial number")
    parser.add_argument("--cert-file", type=Path, help="CA cert for on-prem TLS")
    parser.add_argument("-o", "--output", type=Path, help="write config here (default: stdout)")
    args = parser.parse_args()

    parsed = urlsplit(f"//{args.server}")
    port = parsed.port or 443
    host = parsed.hostname
    target = f"{host}:{port}" if ":" not in host else f"[{host}]:{port}"

    token = args.token_file.read_text().strip()
    cert = args.cert_file.read_bytes() if args.cert_file else None

    with ComplianceClient(target, token, cert=cert) as client:
        result = client.get_config(args.device_id, config_type=pb2.DESIGNED_CONFIG)

    # Compliance may stream validation warnings (e.g. EVPN/MLAG) alongside config.
    # Those are not fatal; only fail when there is no config body to return.
    if result["errors"]:
        print(*result["errors"], sep="\n", file=sys.stderr)

    text = result["config"]
    if not text:
        if result["errors"]:
            sys.exit(1)
        print("No designed config returned for this device.", file=sys.stderr)
        sys.exit(1)

    if args.output:
        args.output.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()