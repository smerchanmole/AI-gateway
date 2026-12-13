"""Local credentials shared by the dashboard and the public inference edge."""

import json
import os
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile


def internal_proxy_key(runtime: Path, *, create: bool = False) -> str:
    """Create the loopback credential once, with atomic owner-only publication."""
    path = runtime / "litellm-internal.key"
    if create and not path.exists():
        with NamedTemporaryFile(mode="w", dir=runtime, delete=False) as file:
            temporary = Path(file.name)
            file.write(f"sk-ia-internal-{secrets.token_urlsafe(32)}\n")
        try:
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    key = path.read_text(encoding="utf-8").strip()
    if not key.startswith("sk-ia-internal-") or len(key) < 48:
        raise ValueError("Invalid internal LiteLLM credential")
    return key


def public_proxy_key(runtime: Path) -> str:
    """Read the OPTIONAL public credential, failing closed on invalid state."""
    try:
        state = json.loads((runtime / "gateway-access.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    if not isinstance(state, dict) or type(state.get("enabled")) is not bool:
        raise ValueError("Invalid gateway access state")
    if not state["enabled"]:
        return ""
    key = state.get("api_key")
    if not isinstance(key, str) or not key:
        raise ValueError("Public gateway credential is missing")
    return key
