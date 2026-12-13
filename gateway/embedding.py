"""Provider-specific defaults for asymmetric NVIDIA embeddings."""

import re
from typing import Any


def is_embedqa(*identifiers: str) -> bool:
    """Recognize NVIDIA identifiers and CAI endpoint slugs with or without NV."""
    return any(re.search(r"embed[-_]?qa", item, re.IGNORECASE) for item in identifiers)


def apply_embedding_defaults(name: str, params: dict[str, Any], info: dict[str, Any]) -> None:
    """Keep the upstream model ID intact and express its mode in the request."""
    model = str(params.get("model") or "")
    api_base = str(params.get("api_base") or "")
    task = str(info.get("dashboard_task") or "").lower()
    engine = str(info.get("dashboard_serving_engine") or info.get("dashboard_backend_profile") or "").lower()
    if not model.startswith(("openai/", "custom_openai/")) or engine in {"vllm", "triton", "ollama", "workbench"}:
        return
    asymmetric = is_embedqa(model, api_base, name) or (engine == "nim" and "retriever" in model.lower())
    if not asymmetric and not (engine == "nim" and "embed" in f"{task} {model}".lower()):
        return
    params.setdefault("encoding_format", "float")
    if not asymmetric:
        return
    extra = dict(params.get("extra_body") or {})
    mode = info.get("dashboard_embedding_input_type")
    suffix = (re.search(r"-(query|passage)$", name, re.IGNORECASE) or
              re.search(r"-(query|passage)$", model, re.IGNORECASE))
    if "input_type" in params:
        extra.setdefault("input_type", params.pop("input_type"))
    extra.setdefault("input_type", mode if mode in {"query", "passage"} else
                     suffix.group(1).lower() if suffix else "query")
    params["extra_body"] = extra
