#!/usr/bin/env python3
"""Fetch a device's designated configuration from CVaaS telemetry.

The config is read from the ``cvp`` dataset at the key
``<device-id>Config_0`` under
``/config/designedConfig/config/ids/<device-id>``. The device ID is resolved
from the Inventory Device resource unless ``--config-id`` is supplied.

Install dependencies with:

    python3 -m pip install requests 'cloudvision>=1.35.0'

Usage::

    export CVAAS_TOKEN="<service-account-token>"
    python3 CVP/get_cvaas_device_config.py \
        --host www.cv-prod-na-northeast1-b.arista.io \
        --device dc1-leaf1 \
        --output dc1-leaf1-designed.cfg
"""

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import requests

try:
    from cloudvision.Connector.grpc_client import GRPCClient, create_query
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: install CloudVision's Python client with "
        "python3 -m pip install 'cloudvision>=1.35.0'"
    ) from exc


INVENTORY_DEVICE_ENDPOINT = "/api/resources/inventory/v1/Device/all"
DESIGNED_CONFIG_PATH_PREFIX = ("config", "designedConfig", "config", "ids")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Fetch a device's designated configuration from CVaaS telemetry"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("CVAAS_HOST"),
        required=not os.environ.get("CVAAS_HOST"),
        help="CVaaS hostname (or CVAAS_HOST)",
    )
    parser.add_argument("--device", required=True, help="Exact device hostname")
    parser.add_argument(
        "--config-id",
        help="Override the telemetry config ID (defaults to Inventory Device deviceId)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("CVAAS_TOKEN"),
        help="CVaaS service account token (prefer the CVAAS_TOKEN environment variable)",
    )
    parser.add_argument(
        "--output", "-o", type=Path, help="Write the designed configuration to a file"
    )
    args = parser.parse_args()
    if not args.token:
        parser.error("set CVAAS_TOKEN or provide --token")
    return args


def decode_json_stream(text):
    """Decode a JSON document or a stream of adjacent JSON objects."""
    text = text.strip()
    if not text:
        return []
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        values = []
        position = 0
        while position < len(text):
            while position < len(text) and text[position].isspace():
                position += 1
            if position == len(text):
                break
            value, position = decoder.raw_decode(text, position)
            values.append(value)
        return values


def resource_records(value):
    """Unwrap CloudVision resource streaming responses into model records."""
    if isinstance(value, list):
        return [record for item in value for record in resource_records(item)]
    if not isinstance(value, dict):
        return []
    if isinstance(value.get("result"), (dict, list)):
        return resource_records(value["result"])
    if "key" in value:
        return [value]
    if isinstance(value.get("value"), (dict, list)):
        return resource_records(value["value"])
    for field in ("data", "resources"):
        if isinstance(value.get(field), (dict, list)):
            return resource_records(value[field])
    records = []
    for nested in value.values():
        if isinstance(nested, (dict, list)):
            records.extend(resource_records(nested))
    return records


def scalar_string(value):
    """Unwrap a string scalar, including a protobuf wrapper object."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "value" in value:
        return scalar_string(value["value"])
    return None


def direct_field(value, names):
    """Get a direct object field, matching JSON camelCase or snake_case."""
    if not isinstance(value, Mapping):
        return None
    for field, child in value.items():
        if str(field).casefold() in names:
            return scalar_string(child)
    return None


def resolve_device_id(host, token, device_name):
    """Resolve a hostname to Inventory Device key.deviceId."""
    response = requests.get(
        f"https://{host}{INVENTORY_DEVICE_ENDPOINT}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=60,
    )
    response.raise_for_status()
    devices = resource_records(decode_json_stream(response.text))
    matches = []
    for record in devices:
        device = record.get("value", record) if isinstance(record, dict) else record
        hostname = direct_field(device, {"hostname"})
        if hostname and hostname.casefold() == device_name.casefold():
            matches.append(device)

    if not matches:
        raise RuntimeError(
            f"No Inventory Device resource matched hostname {device_name!r} "
            f"among {len(devices)} returned records"
        )
    if len(matches) > 1:
        raise RuntimeError(f"More than one Inventory Device resource matched {device_name!r}")

    device_id = direct_field(matches[0].get("key", {}), {"deviceid", "device_id"})
    if not device_id:
        raise RuntimeError(
            f"Inventory Device resource for {device_name!r} has no key.deviceId"
        )
    return device_id


def extract_configuration(value):
    """Extract config text from telemetry values and their response wrappers."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        if all(isinstance(item, str) for item in value):
            return "\n".join(value)
        for item in value:
            config = extract_configuration(item)
            if config is not None:
                return config
    elif isinstance(value, Mapping):
        preferred_fields = (
            "designedConfig",
            "designedConfiguration",
            "configuration",
            "config",
            "contents",
            "output",
            "data",
            "value",
        )
        for field in preferred_fields:
            for name, candidate in value.items():
                if str(name).casefold() == field.casefold():
                    config = extract_configuration(candidate)
                    if config is not None:
                        return config
        for nested in value.values():
            if isinstance(nested, (Mapping, list, tuple)):
                config = extract_configuration(nested)
                if config is not None:
                    return config
    return None


def fetch_designed_config(host, token, device_id):
    """Read the assembled designed config from the analytics dataset."""
    from cloudvision.Connector.grpc_client import GRPCClient, create_query

    target = host if ":" in host else f"{host}:443"
    path = [*DESIGNED_CONFIG_PATH_PREFIX, device_id]
    config_key = f"{device_id}Config_0"
    query = create_query([(path, [config_key])], "cvp")
    values = []
    with GRPCClient(target, tokenValue=token) as client:
        for batch in client.get([query], timeout=60):
            for notification in batch.get("notifications", []):
                updates = notification.get("updates", {})
                if isinstance(updates, Mapping):
                    candidates = updates.values()
                else:
                    candidates = (updates,)
                for candidate in candidates:
                    config = extract_configuration(candidate)
                    if config is not None:
                        values.append(config)

    distinct_values = list(dict.fromkeys(values))
    if not distinct_values:
        raise RuntimeError(
            "The telemetry query returned no configuration at "
            f"cvp/{'/'.join(path)}/{config_key}; check the config ID and "
            "telemetry read access"
        )
    if len(distinct_values) > 1:
        raise RuntimeError(
            "The telemetry query returned multiple different config values; "
            "refusing to choose one"
        )
    config = distinct_values[0]
    if not config.strip():
        raise RuntimeError("CVaaS returned an empty designed configuration")
    return config if config.endswith("\n") else config + "\n"


def main():
    args = parse_args()
    host = args.host.removeprefix("https://").removeprefix("http://").rstrip("/")
    try:
        device_id = args.config_id or resolve_device_id(host, args.token, args.device)
        config = fetch_designed_config(host, args.token, device_id)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(config, encoding="utf-8")
            print(f"Wrote designed configuration for {args.device} to {args.output}")
        else:
            sys.stdout.write(config)
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except Exception as exc:
        error_text = str(exc)
        lowered_error = error_text.casefold()
        if "unauthenticated" in lowered_error or "not authenticated" in lowered_error:
            print(
                "CVaaS rejected the telemetry authentication; verify the service "
                f"account token and telemetry access: {error_text}",
                file=sys.stderr,
            )
        elif "forbidden" in lowered_error or "not authorized" in lowered_error:
            print(
                "CVaaS denied this telemetry query; verify the service account's "
                f"telemetry read access: {error_text}",
                file=sys.stderr,
            )
        else:
            print(f"CVaaS request failed: {error_text}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
