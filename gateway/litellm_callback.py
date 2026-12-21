"""Observability callback executed inside the LiteLLM process.

Un callback debe ser tolerante a fallos: observar nunca puede impedir que el
modelo responda. Las funciones auxiliares aceptan datos incompletos porque cada
proveedor y cada tipo de petición puede aportar metadatos ligeramente distintos.
"""

from __future__ import annotations

import os
import asyncio
import json
import socket
import ssl
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import urllib.request
from zoneinfo import ZoneInfo

from litellm.integrations.custom_logger import CustomLogger
import litellm
from fastapi import HTTPException

from gateway.log_store import daily_log_path, insert_log
from gateway.monetization import budget_exhausted


def _root() -> Path:
    """Recover the project root injected by the parent process at startup."""

    return Path(os.environ.get("IA_GATEWAY_ROOT", Path.cwd()))


def _runtime_dir() -> Path:
    """Read the isolated runtime for a draft probe, or the live runtime."""
    override = os.environ.get("IA_GATEWAY_RUNTIME_DIR")
    return Path(override) if override else _root() / "runtime"


def _configure_private_ca() -> None:
    """Make LiteLLM's OpenAI/aiohttp client trust private certificate authorities.

    LiteLLM 1.83 crea el cliente OpenAI compartido sin trasladar el
    ``ssl_verify`` del deployment. Instalar aquí un contexto global conserva
    las CA públicas, añade todos los bundles Cloudera y mantiene verificación de
    cadena, fecha y hostname. Sólo relajamos X509_STRICT para PKI privadas
    antiguas que no publican Authority Key Identifier.
    """

    bundles = sorted((_root() / "runtime" / "cloudera-ca").glob("*.pem"))
    if not bundles:
        return
    context = ssl.create_default_context()
    loaded = False
    for bundle in bundles:
        try:
            context.load_verify_locations(cafile=str(bundle))
            loaded = True
        except (OSError, ssl.SSLError):
            continue
    if not loaded:
        return
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        context.verify_flags &= ~strict
    litellm.ssl_verify = context


_configure_private_ca()


def _log_path(start: Any) -> Path:
    """Assign the call to the daily file corresponding to its start time."""

    day = start.astimezone(ZoneInfo("Europe/Madrid")).date() if isinstance(start, datetime) else None
    return daily_log_path(_runtime_dir(), day)


def _model(kwargs: dict[str, Any]) -> str:
    """Prefer the public alias (``model_group``) to the provider identifier."""
    metadata = (kwargs.get("litellm_params") or {}).get("metadata") or {}
    return str(
        metadata.get("dashboard_model_alias")
        or metadata.get("model_group")
        or metadata.get("user_api_key_model")
        or kwargs.get("model")
        or "desconocido"
    )


def _duration_ms(start: Any, end: Any) -> int | None:
    """Return whole milliseconds or ``None`` when valid clocks are unavailable."""

    if isinstance(start, datetime) and isinstance(end, datetime):
        return round((end - start).total_seconds() * 1000)
    return None


def _metadata(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Merge call metadata and the standard payload, giving the latter priority."""
    params_metadata = (kwargs.get("litellm_params") or {}).get("metadata") or {}
    standard = kwargs.get("standard_logging_object") or {}
    if hasattr(standard, "model_dump"):
        standard = standard.model_dump()
    standard_metadata = standard.get("metadata", {}) if isinstance(standard, dict) else {}
    return {**params_metadata, **standard_metadata}


def _origin_ip(kwargs: dict[str, Any]) -> str | None:
    """Prefer the IP preserved by our proxy over LiteLLM's local hop."""
    metadata = _metadata(kwargs)
    raw_headers = metadata.get("headers") or {}
    headers = {str(key).lower(): value for key, value in raw_headers.items()}
    value = (headers.get("x-ia-gateway-client-ip") or
             headers.get("x-envoy-external-address") or
             headers.get("x-forwarded-for") or
             headers.get("x-real-ip") or
             metadata.get("requester_ip_address") or metadata.get("client_ip"))
    return str(value).split(",", 1)[0].strip() if value else None


def _provider_ip(kwargs: dict[str, Any]) -> str | None:
    """Resolve the endpoint's effective IPv4 address; DNS balancing may change it."""
    params = kwargs.get("litellm_params") or {}
    api_base = params.get("api_base") or kwargs.get("api_base")
    model = str(kwargs.get("model") or "")
    if not api_base and model.startswith("openai/"):
        api_base = "https://api.openai.com"
    if not api_base:
        return None
    host = urlparse(str(api_base)).hostname
    if not host:
        return None
    try:
        addresses = socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        return addresses[0][4][0] if addresses else host
    except OSError:
        return host


def _started_at(start: Any) -> str | None:
    """Convert LiteLLM's host-local naive timestamps to explicit UTC."""

    return start.astimezone(timezone.utc).isoformat() if isinstance(start, datetime) else None


def _ttft_ms(kwargs: dict[str, Any], start: Any, end: Any) -> int | None:
    """Calculate time to first token; for non-streaming it may equal total time."""
    first = kwargs.get("completion_start_time") or end
    return _duration_ms(start, first)


def _details(kwargs: dict[str, Any], start: Any, end: Any) -> dict[str, Any]:
    """Group common metadata so successful and failed calls share one schema."""

    guardrail = _metadata(kwargs).get("dashboard_guardrail") or {}
    return {
        "started_at": _started_at(start),
        "origin_ip": _origin_ip(kwargs),
        "provider_ip": _provider_ip(kwargs),
        "ttft_ms": _ttft_ms(kwargs, start, end),
        "guardrail_status": guardrail.get("status"),
        "guardrail_reason": guardrail.get("reason"),
        "parameters": _metadata(kwargs).get("dashboard_effective_parameters"),
    }


def _guardrail_settings() -> dict[str, Any]:
    """Read the runtime copy; an invalid file safely disables the filter."""

    try:
        return json.loads((_runtime_dir() / "dashboard_settings.json").read_text(encoding="utf-8")).get("guardrail", {})
    except (OSError, ValueError, TypeError):
        return {}


def _runtime_settings() -> dict[str, Any]:
    """Read dynamic rules; a failure must never prevent inference."""

    try:
        value = json.loads((_runtime_dir() / "dashboard_settings.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


_NON_LOGGED_PARAMETERS = {
    "api_base", "api_key", "authorization", "headers", "input", "messages",
    "metadata", "model", "prompt", "request_timeout",
}


def _merge_parameters(target: dict[str, Any], configured: dict[str, Any], overwrite: bool) -> None:
    """Merge parameters, including nested dictionaries such as ``extra_body``."""

    for key, value in configured.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_parameters(target[key], value, overwrite)
        elif overwrite or key not in target:
            target[key] = value


def _effective_parameters(data: dict[str, Any]) -> dict[str, Any]:
    """Return inference options only, never content or credentials."""

    return {
        str(key): value for key, value in data.items()
        if str(key).lower() not in _NON_LOGGED_PARAMETERS and not str(key).startswith("litellm_")
    }


def _provider_model(alias: str) -> str | None:
    """Resolve a public alias to Cloudera's strict model identifier."""
    try:
        settings = json.loads((_runtime_dir() / "dashboard_settings.json").read_text(encoding="utf-8"))
        value = (settings.get("provider_models") or {}).get(alias)
        return str(value) if value else None
    except (OSError, ValueError, TypeError):
        return None


def _provider_api_key(alias: str) -> str | None:
    """Read the latest token associated with a Cloudera alias from SQLite."""

    try:
        settings = json.loads(
            (_runtime_dir() / "dashboard_settings.json").read_text(encoding="utf-8")
        )
        variable_name = (settings.get("provider_api_key_env") or {}).get(alias)
        if not variable_name:
            return None
        from gateway.cloudera import ClouderaCatalog

        value = ClouderaCatalog(_root() / "runtime").environment().get(str(variable_name))
        return None if value == ClouderaCatalog.PUBLIC_APP_NO_AUTH else value
    except (OSError, ValueError, TypeError):
        return None


def _classify_with_guardrail(settings: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify content through an Ollama or OpenAI-compatible guardrail.

    El adaptador llama directamente al endpoint para evitar recursión a través
    del propio proxy. Las credenciales Cloudera se leen de SQLite en cada
    petición, igual que para el modelo principal.
    """

    protocol = str(settings.get("protocol") or "ollama")
    api_base = str(settings["api_base"]).rstrip("/")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    provider_model = str(settings["provider_model"])
    if protocol == "openai":
        endpoint = api_base if api_base.endswith("/chat/completions") else f"{api_base}/chat/completions"
        token = _provider_api_key(str(settings.get("model") or ""))
        if not token and settings.get("api_key_env"):
            token = os.environ.get(str(settings["api_key_env"]))
        if token:
            headers["Authorization"] = f"Bearer {token}"
        provider_model = provider_model.removeprefix("openai/")
    else:
        endpoint = f"{api_base}/api/chat"
        provider_model = provider_model.removeprefix("ollama/")
    body = json.dumps({"model": provider_model, "messages": messages, "stream": False}).encode()
    request = urllib.request.Request(endpoint, data=body, headers=headers)
    try:
        if budget_exhausted(_runtime_dir(), str(settings.get("model") or "")):
            return {"status": "unavailable", "reason": "insufficient_credit: presupuesto del guardrail agotado"}
        with urllib.request.urlopen(request, timeout=float(settings.get("timeout", 8))) as response:
            payload = json.load(response)
        if protocol == "openai":
            choices = payload.get("choices") or []
            content = str((choices[0].get("message") or {}).get("content", "") if choices else "").strip()
        else:
            content = str(payload.get("message", {}).get("content", "")).strip()
        first = content.lower().splitlines()[0] if content else ""
        verdict = {"status": "warning" if first.startswith("unsafe") else "safe",
                   "reason": content or "Sin explicación del guardrail"}
        usage = payload.get("usage")
        if protocol == "ollama" and "prompt_eval_count" in payload:
            usage = {"prompt_tokens": payload["prompt_eval_count"], "completion_tokens": payload.get("eval_count", 0)}
        if isinstance(usage, dict):
            verdict["usage"] = usage
        return verdict
    except Exception as exc:  # La seguridad en modo aviso jamás debe bloquear el modelo principal.
        return {"status": "unavailable", "reason": f"Guardrail no disponible: {exc}"}


class DashboardLogger(CustomLogger):
    """LiteLLM-to-SQLite adapter with one schema for successes and failures."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data: dict, call_type):
        """Classify input and adapt Cloudera aliases before calling the provider.

        En modo permisivo el veredicto se adjunta a metadatos y la llamada
        continúa. En modo restringido un resultado inseguro o no disponible
        levanta una excepción antes de consumir el modelo principal.
        """

        runtime = _runtime_settings()
        settings = runtime.get("guardrail") or {}
        target = str(data.get("model") or "")
        if await asyncio.to_thread(budget_exhausted, _runtime_dir(), target):
            raise HTTPException(402, f"insufficient_credit: presupuesto agotado para {target}")
        parameter_settings = (runtime.get("model_parameters") or {}).get(target) or {}
        configured = parameter_settings.get("configured") or {}
        _merge_parameters(data, configured, parameter_settings.get("policy") == "model_wins")
        metadata = dict(data.get("metadata") or {})
        metadata["dashboard_budget_checked"] = target
        metadata["dashboard_effective_parameters"] = _effective_parameters(data)
        metadata["dashboard_parameter_policy"] = parameter_settings.get("policy", "caller_wins")
        data["metadata"] = metadata
        provider_model = _provider_model(target)
        messages = data.get("messages")
        if provider_model:
            metadata["dashboard_model_alias"] = target
            data["metadata"] = metadata
            api_key = _provider_api_key(target)
            if api_key:
                data["api_key"] = api_key
            else:
                # Public Workbench Apps deliberately remove a key that may
                # still be cached by LiteLLM from an earlier private setting.
                data.pop("api_key", None)
        excluded = {str(name) for name in (settings.get("excluded_models") or [])}
        embedding_call = "embedding" in str(call_type).lower()
        periodic_probe = metadata.get("dashboard_probe") == "periodic"
        if (not settings.get("enabled") or not settings.get("provider_model") or
                not isinstance(messages, list) or target == settings.get("model") or
                target in excluded or embedding_call or periodic_probe):
            if provider_model:
                data["model"] = provider_model
            return data
        guardrail_started = datetime.now().astimezone()
        verdict = await asyncio.to_thread(_classify_with_guardrail, settings, messages)
        guardrail_ended = datetime.now().astimezone()
        insert_log(_log_path(guardrail_started), str(settings.get("model")),
                   "error" if verdict["status"] == "unavailable" else "success",
                   _duration_ms(guardrail_started, guardrail_ended), {"messages": messages}, verdict,
                   verdict["reason"] if verdict["status"] == "unavailable" else None,
                   started_at=_started_at(guardrail_started),
                   origin_ip=_origin_ip({"litellm_params": {"metadata": data.get("metadata") or {}}}),
                   provider_ip=_provider_ip({"api_base": settings.get("api_base")}),
                   ttft_ms=_duration_ms(guardrail_started, guardrail_ended),
                   guardrail_status=verdict["status"], guardrail_reason=verdict["reason"],
                   parameters={"stream": False})
        metadata = dict(data.get("metadata") or {})
        metadata["dashboard_guardrail"] = verdict
        data["metadata"] = metadata
        if settings.get("policy") == "block" and verdict["status"] in {"warning", "unavailable"}:
            raise ValueError(f"Petición bloqueada por el guardrail restringido: {verdict['reason']}")
        if provider_model:
            data["model"] = provider_model
        return data

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """Check the selected model again when LiteLLM routes to a fallback."""
        metadata = kwargs.get("metadata") or kwargs.get("litellm_metadata") or {}
        target = metadata.get("model_group")
        if target and target != metadata.get("dashboard_budget_checked"):
            if await asyncio.to_thread(budget_exhausted, _runtime_dir(), str(target)):
                raise HTTPException(402, f"insufficient_credit: presupuesto agotado para {target}")
        return None

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        """Normalize and persist a successful response without blocking the client."""

        # Older LiteLLM paths may hand callbacks the final delta separately
        # from the assembled completion (including reasoning and usage).
        for key in ("async_complete_streaming_response", "complete_streaming_response"):
            assembled = kwargs.get(key)
            if assembled is not None:
                response_obj = assembled
                break
        insert_log(_log_path(start_time), _model(kwargs), "success",
                   _duration_ms(start_time, end_time), {"messages": kwargs.get("messages"), "input": kwargs.get("input")},
                   response_obj, **_details(kwargs, start_time, end_time))

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        """Keep the same failure schema so KPIs remain directly comparable."""

        error = str(kwargs.get("exception") or response_obj or "Error desconocido")
        insert_log(_log_path(start_time), _model(kwargs), "error",
                   _duration_ms(start_time, end_time), {"messages": kwargs.get("messages"), "input": kwargs.get("input")},
                   response_obj, error, **_details(kwargs, start_time, end_time))


# LiteLLM imports this instance by the name configured in active_config.yaml.
dashboard_logger = DashboardLogger()
