"""Bug-9987: Prometheus scrape targets match the one-container local stack.

Before the fix ``monitoring/prometheus.yml`` scraped per-service hostnames
(``gateway:8080``, ``query-router:8000`` ...) that no longer exist since every
application service runs in the ``core`` container. Every gateway alert,
including the JDBC liveness alert, could therefore never fire.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

_REPO = Path(__file__).resolve().parents[4]
_PROMETHEUS = _REPO / "monitoring" / "prometheus.yml"
_MONITORING_COMPOSE = _REPO / "monitoring" / "docker-compose.yml"
_LAUNCH = _REPO / "tessallite" / "infra" / "core" / "launch.py"


def _core_ports() -> dict[str, int]:
    spec = importlib.util.spec_from_file_location("core_launch_for_test", _LAUNCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {name: int(svc["port"]) for name, svc in module.SERVICES.items()}


def _jobs() -> dict[str, dict]:
    config = yaml.safe_load(_PROMETHEUS.read_text(encoding="utf-8"))
    return {job["job_name"]: job for job in config["scrape_configs"]}


def test_every_application_service_is_scraped_on_core_at_its_launch_port():
    jobs = _jobs()
    for service, port in _core_ports().items():
        assert service in jobs, f"no scrape job for {service}"
        if service == "gateway":  # monitoring/prepare.py writes this target with its scheme
            continue
        targets = jobs[service]["static_configs"][0]["targets"]
        assert targets == [f"core:{port}"], (service, targets)


def test_gateway_target_is_mounted_and_https_uses_the_mounted_local_ca():
    gateway = _jobs()["gateway"]
    target_file, = gateway["file_sd_configs"][0]["files"]
    tls = gateway.get("tls_config") or {}
    assert tls.get("insecure_skip_verify") is not True
    ca_file = tls.get("ca_file")
    assert ca_file
    compose = yaml.safe_load(_MONITORING_COMPOSE.read_text(encoding="utf-8"))
    mounts = compose["services"]["prometheus"]["volumes"]
    assert next(m for m in mounts if isinstance(m, dict) and m.get("target") == target_file)["source"] == "./gateway_target.json"
    ca_mount = next(m for m in mounts if isinstance(m, dict) and m.get("target") == ca_file)
    assert ca_mount["type"] == "bind"
    assert ca_mount["read_only"] is True
    assert ca_mount["source"] == (
        "${TESSALLITE_MONITORING_CA_FILE:-../tessallite/infra/certs/tessallite-local-ca.crt}"
    )
