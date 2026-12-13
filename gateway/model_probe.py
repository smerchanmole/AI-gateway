"""Inference probes with the production LiteLLM config builder and adapter."""

from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from typing import Any

import httpx
import yaml

from gateway.core import GatewayManager


_probe_slots = BoundedSemaphore(2)


class ProbeRejected(RuntimeError):
    def __init__(self, response: httpx.Response) -> None:
        self.status = response.status_code
        super().__init__(f"LiteLLM rechazó la prueba (HTTP {self.status}): {response.text[:1500]}")


def run_probe(manager: GatewayManager, config: dict[str, Any], route: str,
              payload: dict[str, Any] | None, timeout: float) -> tuple[int, Any]:
    """Run one private proxy without touching live config, routing or traffic logs."""
    with _probe_slots, TemporaryDirectory(prefix="model-probe-", dir=manager.runtime_dir) as directory:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        probe = GatewayManager(manager.root, probe_runtime=Path(directory), port=port)
        probe.credential_runtime = manager.credential_runtime
        probe.source_config.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        try:
            probe.start()
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.request(
                    "GET" if payload is None else "POST", f"http://127.0.0.1:{port}{route}",
                    headers={"Authorization": f"Bearer {probe.litellm_api_key()}"},
                    json=payload,
                )
            if response.is_error:
                raise ProbeRejected(response)
            if not response.content and payload is None:
                return response.status_code, None
            try:
                return response.status_code, response.json()
            except ValueError as exc:
                raise RuntimeError("LiteLLM respondió, pero no devolvió JSON válido") from exc
        except (httpx.RequestError, OSError) as exc:
            raise RuntimeError(f"No se pudo completar la prueba en LiteLLM: {exc}") from exc
        finally:
            probe.stop()
