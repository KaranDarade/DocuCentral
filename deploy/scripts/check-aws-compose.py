#!/usr/bin/env python3
"""Validate rendered AWS staging Docker Compose overlay & CIDR safety.

Runs client-side via `docker compose config --format json` (no Docker daemon needed).

Usage:
    python3 deploy/scripts/check-aws-compose.py
    python3 deploy/scripts/check-aws-compose.py --vpc-cidr 172.31.0.0/16 \
        --subnet-cidr 172.31.16.0/20
    python3 deploy/scripts/check-aws-compose.py --check-host-routes
    python3 deploy/scripts/check-aws-compose.py --self-test
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
COMPOSE_FILES = [
    "-f",
    "docker-compose.yml",
    "-f",
    "docker-compose.staging.yml",
    "-f",
    "docker-compose.aws.yml",
]

EXPECTED_SERVICES = {"db", "backend", "worker", "frontend", "proxy"}
EXPECTED_MEMORY_MIB = {
    "db": 1536,
    "backend": 1536,
    "worker": 2048,
    "frontend": 768,
    "proxy": 256,
}
MAX_TOTAL_MEMORY_MIB = 6144
EXPECTED_EDGE_PROXY_SUBNET = ipaddress.ip_network("172.30.0.0/28")
EXPECTED_PROXY_IP = ipaddress.ip_address("172.30.0.2")
EXPECTED_TRUSTED_PROXY_CIDRS = '["172.30.0.2/32"]'
RESERVED_FORBIDDEN_NETS = (
    ("AWS Default VPC", ipaddress.ip_network("172.31.0.0/16")),
    ("loopback", ipaddress.ip_network("127.0.0.0/8")),
    ("link-local/IMDS", ipaddress.ip_network("169.254.0.0/16")),
)
LOWERCASE_BOOL_KEYS = {
    "DEBUG",
    "SESSION_COOKIE_SECURE",
    "TRUST_PROXY_HEADERS",
    "OUTBOUND_WEBHOOKS_ENABLED",
    "WEBHOOK_ALLOW_PRIVATE_IPS",
    "AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI",
}

ENV_KEYS_TO_SCRUB = {
    "APP_ENV",
    "DEBUG",
    "SECRET_KEY",
    "POSTGRES_PASSWORD",
    "APP_DB_PASSWORD",
    "WORKER_DB_PASSWORD",
    "MIGRATOR_DB_PASSWORD",
    "STAGING_DOMAIN",
    "CORS_ORIGINS",
    "FRONTEND_URL",
    "STORAGE_BACKEND",
    "S3_BUCKET",
    "S3_REGION",
    "S3_ENDPOINT_URL",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "EMAIL_PROVIDER",
    "AI_PROVIDER",
    "EMBEDDING_PROVIDER",
    "OUTBOUND_WEBHOOKS_ENABLED",
    "WEBHOOK_ALLOW_PRIVATE_IPS",
    "AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI",
    "SESSION_COOKIE_SECURE",
    "TRUST_PROXY_HEADERS",
    "TRUSTED_PROXY_CIDRS",
    "WORKER_MAX_CONCURRENT_JOBS",
    "DEV_OUTBOX_PROXY_SECRET",
    "DEV_OUTBOX_TRUSTED_CIDRS",
    "AWS_DOCKER_APP_SUBNET",
    "AWS_DB_IP",
    "AWS_BACKEND_IP",
    "AWS_BACKEND_EDGE_IP",
    "AWS_WORKER_IP",
    "AWS_FRONTEND_IP",
    "AWS_FRONTEND_EDGE_IP",
}


def _valid_aws_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS_TO_SCRUB}
    env.update(
        {
            "SECRET_KEY": secrets.token_urlsafe(36),
            "POSTGRES_PASSWORD": secrets.token_urlsafe(20),
            "APP_DB_PASSWORD": secrets.token_urlsafe(20),
            "WORKER_DB_PASSWORD": secrets.token_urlsafe(20),
            "MIGRATOR_DB_PASSWORD": secrets.token_urlsafe(20),
            "STAGING_DOMAIN": "docucentral-demo.duckdns.org",
            "CORS_ORIGINS": '["https://docucentral-demo.duckdns.org"]',
            "FRONTEND_URL": "https://docucentral-demo.duckdns.org",
            "STORAGE_BACKEND": "s3",
            "S3_BUCKET": "docucentral-staging-123456789012-ap-southeast-2",
            "S3_REGION": "ap-southeast-2",
            "EMAIL_PROVIDER": "console",
            "AI_PROVIDER": "deterministic",
            "EMBEDDING_PROVIDER": "deterministic",
        }
    )
    return env


def _parse_memory_bytes_to_mib(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return int(raw) // (1024 * 1024)
    text = str(raw).strip()
    if text.isdigit():
        return int(text) // (1024 * 1024)
    match = re.fullmatch(r"(\d+)\s*([KkMmGg])i?[Bb]?", text)
    if not match:
        raise ValueError(f"Unrecognized memory limit format: {raw!r}")
    value = int(match.group(1))
    unit = match.group(2).lower()
    if unit == "k":
        return value // 1024
    if unit == "m":
        return value
    if unit == "g":
        return value * 1024
    raise ValueError(f"Unsupported memory unit in: {raw!r}")


def _parse_duration_seconds(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw) / 1_000_000_000.0 if raw > 1_000_000 else float(raw)
    text = str(raw).strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s", text)
    if match:
        return float(match.group(1))
    match_m = re.fullmatch(r"(\d+(?:\.\d+)?)m(\d+(?:\.\d+)?)s", text)
    if match_m:
        return float(match_m.group(1)) * 60.0 + float(match_m.group(2))
    raise ValueError(f"Unrecognized duration format: {raw!r}")


def _read_host_routes() -> list[ipaddress.IPv4Network]:
    ip_bin = shutil.which("ip")
    if not ip_bin:
        raise RuntimeError("'ip' executable not found on PATH for --check-host-routes")
    proc = subprocess.run(  # noqa: S603
        [ip_bin, "-4", "route", "show"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to read host routes via 'ip -4 route show': {proc.stderr}")
    nets: list[ipaddress.IPv4Network] = []
    for line in proc.stdout.splitlines():
        token = line.strip().split(" ", 1)[0]
        if token in {"", "default"}:
            continue
        try:
            net = ipaddress.ip_network(token, strict=False)
            if isinstance(net, ipaddress.IPv4Network):
                nets.append(net)
        except ValueError:
            continue
    return nets


def _run_compose_config(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("'docker' executable not found on PATH")
    return subprocess.run(  # noqa: S603
        [docker_bin, "compose", *COMPOSE_FILES, "config", "--format", "json"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _check_ports_and_memory(services: dict[str, dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    for internal in ("db", "backend", "worker", "frontend"):
        svc_ports = services[internal].get("ports")
        if svc_ports:
            errors.append(f"Service '{internal}' must not publish host ports: {svc_ports}")
    proxy_ports = sorted(
        (int(p["published"]), int(p["target"])) for p in (services["proxy"].get("ports") or [])
    )
    if proxy_ports != [(80, 80), (443, 443)]:
        errors.append(f"Proxy must publish ONLY [(80, 80), (443, 443)], got {proxy_ports}")

    total_mib = 0
    for svc_name, expected_mib in EXPECTED_MEMORY_MIB.items():
        raw_mem = (
            ((services[svc_name].get("deploy") or {}).get("resources") or {})
            .get("limits", {})
            .get("memory")
        )
        if raw_mem is None:
            errors.append(f"Service '{svc_name}' is missing deploy.resources.limits.memory")
            continue
        actual_mib = _parse_memory_bytes_to_mib(raw_mem)
        total_mib += actual_mib
        if actual_mib != expected_mib:
            errors.append(
                f"Service '{svc_name}' memory limit {actual_mib} MiB != expected {expected_mib} MiB"
            )
    if total_mib > MAX_TOTAL_MEMORY_MIB:
        errors.append(
            f"Total container memory limit {total_mib} MiB exceeds {MAX_TOTAL_MEMORY_MIB} MiB"
        )
    return errors


def _check_env_and_health(
    services: dict[str, dict[str, Any]], *, expected_region: str
) -> list[str]:
    errors: list[str] = []
    start_period = (services["backend"].get("healthcheck") or {}).get("start_period")
    if start_period is None:
        errors.append("backend.healthcheck.start_period must be set (expected 30s)")
    else:
        sp_sec = _parse_duration_seconds(start_period)
        if sp_sec < 30.0:
            errors.append(f"backend.healthcheck.start_period {sp_sec}s < 30s")

    worker_env = dict(services["worker"].get("environment") or {})
    worker_conc = worker_env.get("WORKER_MAX_CONCURRENT_JOBS")
    if str(worker_conc) != "1":
        errors.append(f"worker WORKER_MAX_CONCURRENT_JOBS must be '1', got {worker_conc!r}")

    must_equal = {
        "APP_ENV": "production",
        "DEBUG": "false",
        "SESSION_COOKIE_SECURE": "true",
        "TRUST_PROXY_HEADERS": "true",
        "TRUSTED_PROXY_CIDRS": EXPECTED_TRUSTED_PROXY_CIDRS,
        "STORAGE_BACKEND": "s3",
        "S3_REGION": expected_region,
        "S3_ENDPOINT_URL": "",
        "S3_ACCESS_KEY_ID": "",
        "S3_SECRET_ACCESS_KEY": "",
        "OUTBOUND_WEBHOOKS_ENABLED": "false",
        "WEBHOOK_ALLOW_PRIVATE_IPS": "false",
        "AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI": "false",
        "AI_PROVIDER": "deterministic",
        "EMBEDDING_PROVIDER": "deterministic",
        "EMAIL_PROVIDER": "console",
        "DEV_OUTBOX_PROXY_SECRET": "",
        "DEV_OUTBOX_TRUSTED_CIDRS": "[]",
    }
    for svc_name in ("backend", "worker"):
        svc_env = dict(services[svc_name].get("environment") or {})
        for key, expected in must_equal.items():
            actual = str(svc_env.get(key, ""))
            if key in LOWERCASE_BOOL_KEYS:
                actual = actual.lower()
            if actual != expected:
                errors.append(f"{svc_name}.{key}={actual!r} != expected {expected!r}")
        if not str(svc_env.get("S3_BUCKET", "")).strip():
            errors.append(f"{svc_name}.S3_BUCKET must be non-empty")

    frontend_env = dict(services["frontend"].get("environment") or {})
    allowed_frontend_keys = {"BACKEND_INTERNAL_URL", "DEV_OUTBOX_PROXY_SECRET"}
    if (
        "BACKEND_INTERNAL_URL" not in frontend_env
        or not set(frontend_env.keys()).issubset(allowed_frontend_keys)
        or str(frontend_env.get("DEV_OUTBOX_PROXY_SECRET", "")) != ""
    ):
        errors.append(
            "frontend environment must contain only BACKEND_INTERNAL_URL and empty "
            f"DEV_OUTBOX_PROXY_SECRET, got {sorted(frontend_env)}"
        )
    return errors


def _check_networks(
    rendered: dict[str, Any],
    services: dict[str, dict[str, Any]],
    *,
    extra_forbidden_cidrs: list[str] | None,
    host_routes: list[ipaddress.IPv4Network] | None,
) -> list[str]:
    errors: list[str] = []
    networks = rendered.get("networks") or {}
    default_subnets = ((networks.get("default") or {}).get("ipam") or {}).get("config") or []
    edge_subnets = ((networks.get("edge_proxy") or {}).get("ipam") or {}).get("config") or []
    if len(default_subnets) != 1 or not default_subnets[0].get("subnet"):
        return ["networks.default must define exactly one explicit IPv4 subnet"]
    if len(edge_subnets) != 1 or not edge_subnets[0].get("subnet"):
        return ["networks.edge_proxy must define exactly one explicit IPv4 subnet"]

    default_net = ipaddress.ip_network(str(default_subnets[0]["subnet"]), strict=True)
    edge_net = ipaddress.ip_network(str(edge_subnets[0]["subnet"]), strict=True)
    if not isinstance(default_net, ipaddress.IPv4Network) or not isinstance(
        edge_net, ipaddress.IPv4Network
    ):
        return ["Only IPv4 subnets are supported for default and edge_proxy networks"]

    if edge_net != EXPECTED_EDGE_PROXY_SUBNET:
        errors.append(f"edge_proxy subnet {edge_net} != expected {EXPECTED_EDGE_PROXY_SUBNET}")
    if default_net.overlaps(edge_net):
        errors.append(f"default subnet {default_net} overlaps edge_proxy subnet {edge_net}")

    for label, forbidden in RESERVED_FORBIDDEN_NETS:
        if default_net.overlaps(forbidden):
            errors.append(f"default subnet {default_net} overlaps forbidden {label} ({forbidden})")
        if edge_net.overlaps(forbidden):
            errors.append(f"edge_proxy subnet {edge_net} overlaps forbidden {label} ({forbidden})")

    for raw_cidr in extra_forbidden_cidrs or []:
        cidr = ipaddress.ip_network(raw_cidr, strict=False)
        if isinstance(cidr, ipaddress.IPv4Network):
            if default_net.overlaps(cidr):
                errors.append(f"default subnet {default_net} overlaps forbidden CIDR {cidr}")
            if edge_net.overlaps(cidr):
                errors.append(f"edge_proxy subnet {edge_net} overlaps forbidden CIDR {cidr}")

    for route in host_routes or []:
        if default_net.overlaps(route):
            errors.append(f"default subnet {default_net} overlaps host route {route}")
        if edge_net.overlaps(route):
            errors.append(f"edge_proxy subnet {edge_net} overlaps host route {route}")

    seen_default_ips: dict[ipaddress.IPv4Address, str] = {}
    for svc_name in ("db", "backend", "worker", "frontend"):
        d_raw = ((services[svc_name].get("networks") or {}).get("default") or {}).get(
            "ipv4_address"
        )
        if not d_raw:
            errors.append(f"{svc_name} missing static ipv4_address on default network")
            continue
        d_ip = ipaddress.ip_address(str(d_raw))
        if not isinstance(d_ip, ipaddress.IPv4Address) or d_ip not in default_net:
            errors.append(f"{svc_name} default IP {d_ip} is outside {default_net}")
        elif d_ip in seen_default_ips:
            other = seen_default_ips[d_ip]
            errors.append(f"Duplicate default IP {d_ip} shared by {other} and {svc_name}")
        else:
            seen_default_ips[d_ip] = svc_name

    seen_edge_ips: dict[ipaddress.IPv4Address, str] = {}
    for svc_name in ("proxy", "backend", "frontend"):
        e_raw = ((services[svc_name].get("networks") or {}).get("edge_proxy") or {}).get(
            "ipv4_address"
        )
        if not e_raw:
            errors.append(f"{svc_name} missing static ipv4_address on edge_proxy network")
            continue
        e_ip = ipaddress.ip_address(str(e_raw))
        if not isinstance(e_ip, ipaddress.IPv4Address) or e_ip not in edge_net:
            errors.append(f"{svc_name} edge_proxy IP {e_ip} is outside {edge_net}")
        elif e_ip in seen_edge_ips:
            other = seen_edge_ips[e_ip]
            errors.append(f"Duplicate edge_proxy IP {e_ip} shared by {other} and {svc_name}")
        else:
            seen_edge_ips[e_ip] = svc_name
        if svc_name == "proxy" and e_ip != EXPECTED_PROXY_IP:
            errors.append(f"proxy edge_proxy IP {e_ip} != expected {EXPECTED_PROXY_IP}")

    return errors


def validate_rendered_config(
    rendered: dict[str, Any],
    *,
    extra_forbidden_cidrs: list[str] | None = None,
    host_routes: list[ipaddress.IPv4Network] | None = None,
    expected_region: str = "ap-southeast-2",
) -> list[str]:
    services: dict[str, dict[str, Any]] = rendered.get("services") or {}
    if set(services.keys()) != EXPECTED_SERVICES:
        return [f"Unexpected service set: {sorted(services.keys())}"]
    errors: list[str] = []
    errors.extend(_check_ports_and_memory(services))
    errors.extend(_check_env_and_health(services, expected_region=expected_region))
    errors.extend(
        _check_networks(
            rendered,
            services,
            extra_forbidden_cidrs=extra_forbidden_cidrs,
            host_routes=host_routes,
        )
    )
    return errors


def _run_self_tests() -> int:
    proc = _run_compose_config(_valid_aws_env())
    if proc.returncode != 0:
        print(f"FAIL: valid baseline compose failed: {proc.stderr}", file=sys.stderr)
        return 1
    base = json.loads(proc.stdout)
    base_errors = validate_rendered_config(base)
    if base_errors:
        print(f"FAIL: baseline unexpectedly invalid: {base_errors}", file=sys.stderr)
        return 1

    def _set_subnet(cfg: dict[str, Any], cidr: str) -> None:
        cfg["networks"]["default"]["ipam"]["config"][0]["subnet"] = cidr

    def _set_env(cfg: dict[str, Any], svc: str, key: str, val: str) -> None:
        cfg["services"][svc]["environment"][key] = val

    cases: list[tuple[str, Any]] = [
        ("overlapping default CIDR 172.31.0.0/24", lambda c: _set_subnet(c, "172.31.0.0/24")),
        (
            "non-empty S3_ACCESS_KEY_ID",
            lambda c: _set_env(c, "backend", "S3_ACCESS_KEY_ID", "AKIAFAKE"),
        ),
        (
            "worker concurrency 4",
            lambda c: _set_env(c, "worker", "WORKER_MAX_CONCURRENT_JOBS", "4"),
        ),
        (
            "OUTBOUND_WEBHOOKS_ENABLED true",
            lambda c: _set_env(c, "backend", "OUTBOUND_WEBHOOKS_ENABLED", "true"),
        ),
        ("wrong S3_REGION", lambda c: _set_env(c, "worker", "S3_REGION", "us-east-1")),
        ("extra frontend env var", lambda c: _set_env(c, "frontend", "SECRET_KEY", "leaked")),
        (
            "excessive memory limit",
            lambda c: c["services"]["db"]["deploy"]["resources"]["limits"].__setitem__(
                "memory", "2147483648"
            ),
        ),
        (
            "duplicate static IP",
            lambda c: c["services"]["worker"]["networks"]["default"].__setitem__(
                "ipv4_address", "10.250.0.10"
            ),
        ),
    ]
    for label, mutate in cases:
        mutated = json.loads(json.dumps(base))
        mutate(mutated)
        errs = validate_rendered_config(mutated)
        if not errs:
            print(f"FAIL: self-test case '{label}' was NOT rejected", file=sys.stderr)
            return 1
    print(json.dumps({"status": "ok", "self_tests_passed": len(cases)}, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate AWS staging Docker Compose overlay.")
    parser.add_argument(
        "--vpc-cidr",
        action="append",
        default=[],
        help="VPC CIDR to forbid overlapping with.",
    )
    parser.add_argument(
        "--subnet-cidr",
        action="append",
        default=[],
        help="Subnet CIDR to forbid overlapping with.",
    )
    parser.add_argument(
        "--region",
        default="ap-southeast-2",
        help="Expected AWS S3 region (default: ap-southeast-2).",
    )
    parser.add_argument(
        "--check-host-routes",
        action="store_true",
        help="Also fail if subnets overlap Linux ip -4 route show.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in negative validation tests.",
    )
    args = parser.parse_args()

    if args.self_test:
        return _run_self_tests()

    missing_bucket_env = _valid_aws_env()
    missing_bucket_env.pop("S3_BUCKET", None)
    missing_proc = _run_compose_config(missing_bucket_env)
    combined = missing_proc.stderr + missing_proc.stdout
    if missing_proc.returncode == 0 or "S3_BUCKET" not in combined:
        print(
            "FAIL: docker compose config did not fail closed when S3_BUCKET was omitted",
            file=sys.stderr,
        )
        return 1

    proc = _run_compose_config(_valid_aws_env())
    if proc.returncode != 0:
        print(f"FAIL: AWS compose config failed: {proc.stderr}", file=sys.stderr)
        return 1

    rendered = json.loads(proc.stdout)
    host_routes = _read_host_routes() if args.check_host_routes else None
    errors = validate_rendered_config(
        rendered,
        extra_forbidden_cidrs=[*args.vpc_cidr, *args.subnet_cidr],
        host_routes=host_routes,
        expected_region=args.region,
    )
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    default_subnet = rendered["networks"]["default"]["ipam"]["config"][0]["subnet"]
    edge_subnet = rendered["networks"]["edge_proxy"]["ipam"]["config"][0]["subnet"]
    print(
        json.dumps(
            {
                "status": "ok",
                "total_memory_mib": sum(EXPECTED_MEMORY_MIB.values()),
                "worker_max_concurrent_jobs": 1,
                "s3_region": args.region,
                "default_subnet": default_subnet,
                "edge_proxy_subnet": edge_subnet,
                "keyless_s3_iam_enforced": True,
                "webhooks_disabled": True,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
