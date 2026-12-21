"""Translate dashboard controls into the selected inference API's dialect."""

import re
from urllib.parse import urlsplit


def backend_profile(profile: str, provider: str, base: str, *, engine: str = "", kind: str = "") -> str:
    if profile != "auto":
        return profile
    if kind == "workbench" or provider.startswith("cloudera_workbench/"):
        return "workbench"
    if engine and engine not in {"openai", "openai-compatible"}:
        return engine
    if provider.startswith(("ollama/", "ollama_chat/")):
        return "ollama"
    if urlsplit(base).path.rstrip("/").endswith("/inference/v1"):
        return "magnitude"
    return "openai"


def apply_reasoning(params: dict, backend: str, mode: str, effort: str = "",
                    *, workbench_app: bool = False) -> None:
    """Keep unspecified controls untouched; do not send cloud-only fields to native APIs."""
    if mode == "auto" and not effort:
        return
    if backend == "triton":
        return
    thinking = mode == "enabled"
    if mode != "auto" and (backend in {"vllm", "nim", "workbench"} or workbench_app):
        body = params.setdefault("extra_body", {})
        if backend == "workbench":
            body.setdefault("enable_thinking", thinking)
        else:
            body.setdefault("chat_template_kwargs", {}).setdefault("enable_thinking", thinking)
        if mode == "disabled":
            return
    model = str(params.get("model", "")).lower().removeprefix("openai/")
    base = urlsplit(str(params.get("api_base") or ""))
    custom_openai = backend == "magnitude" or (
        backend == "openai" and bool(base.hostname) and base.hostname != "api.openai.com"
    )
    if mode == "disabled":
        if backend == "openai" and not custom_openai:
            # Classic chat models do not reason. Older reasoning-only OpenAI
            # models do not accept "none"; let native validation report this.
            if not re.match(r"^(gpt-[56](?:[.-]|$)|o[1-9](?:[.-]|$))", model):
                return
        applied = "none"
    else:
        applied = effort or ("low" if backend in {"ollama", "magnitude"} else "medium")
        if backend == "magnitude" and applied == "minimal":
            applied = "low"
    params["reasoning_effort"] = applied
    if custom_openai or backend in {"vllm", "nim"} or workbench_app:
        # LiteLLM's catalog cannot infer capabilities from arbitrary local IDs.
        allowed = params.get("allowed_openai_params") or []
        params["allowed_openai_params"] = list(dict.fromkeys([*allowed, "reasoning_effort"]))
