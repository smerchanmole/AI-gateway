"""Streaming HTTP proxy that publishes the dashboard and LiteLLM on one port."""

from __future__ import annotations

import argparse
import hmac
import ipaddress
from pathlib import Path
import ssl

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout, TCPConnector, web
from multidict import CIMultiDict
from yarl import URL

from gateway.proxy_keys import internal_proxy_key, public_proxy_key


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
INFERENCE_POST_ROUTES = {
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
    "/v1/responses", "/v1/messages", "/v1/messages/count_tokens", "/v1/rerank",
    "/v1/moderations", "/v1/images/generations", "/v1/images/edits",
    "/v1/audio/transcriptions", "/v1/audio/translations", "/v1/audio/speech",
}


def inference_route(method: str, path: str) -> bool:
    """Only public inference operations may receive the internal credential."""
    if method == "POST":
        return path in INFERENCE_POST_ROUTES
    if method not in {"GET", "HEAD"}:
        return False
    if path == "/v1/models":
        return True
    prefix = "/v1/models/"
    model_id = path.removeprefix(prefix)
    return path.startswith(prefix) and model_id not in {"", ".", ".."} and "/" not in model_id and "\\" not in model_id


def _client_ip(request: web.Request) -> str:
    """Preserve the client IP announced by the ingress instead of its loopback.

    ``X-Envoy-External-Address`` es preferente en Cloudera/Istio. Como respaldo
    recorremos ``X-Forwarded-For`` de izquierda a derecha y descartamos sólo
    saltos loopback; las redes privadas siguen siendo válidas en instalaciones
    on-premise.
    """

    candidates: list[str] = []
    envoy = request.headers.get("X-Envoy-External-Address", "").strip()
    if envoy:
        candidates.append(envoy)
    candidates.extend(
        part.strip()
        for part in request.headers.get("X-Forwarded-For", "").split(",")
        if part.strip()
    )
    real = request.headers.get("X-Real-IP", "").strip()
    if real:
        candidates.append(real)
    if request.remote:
        candidates.append(request.remote)

    valid: list[tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address]] = []
    for candidate in candidates:
        value = candidate.strip().strip("[]")
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        valid.append((value, address))
        if not address.is_loopback:
            return value
    return valid[0][0] if valid else ""


def upstream_port(path: str, dashboard_port: int, litellm_port: int) -> int:
    """Route only ``/v1`` and its descendants directly to LiteLLM."""

    return litellm_port if path == "/v1" or path.startswith("/v1/") else dashboard_port


def forwarded_headers(
    request: web.Request, *, forward_authorization: bool = True
) -> CIMultiDict[str]:
    blocked = HOP_BY_HOP_HEADERS | {"host", "content-length"}
    if not forward_authorization:
        blocked.add("authorization")
    headers = CIMultiDict(
        (name, value)
        for name, value in request.headers.items()
        if name.lower() not in blocked
    )
    peer = request.remote or ""
    # This process is the service trust boundary. It gives the downstream a
    # single normalized address so Uvicorn cannot select the final 127.0.0.6
    # sidecar in an X-Forwarded-For chain as the client.
    client_ip = _client_ip(request)
    headers["X-Forwarded-For"] = client_ip or peer
    # Always overwrite our private header: the logger must never consume an
    # X-IA-Gateway-Client-IP value supplied directly by an Internet client.
    if client_ip:
        headers["X-IA-Gateway-Client-IP"] = client_ip
    headers["X-Forwarded-Proto"] = request.headers.get("X-Forwarded-Proto", request.scheme)
    headers["Host"] = request.host
    return headers


async def proxy(request: web.Request) -> web.StreamResponse:
    session: ClientSession = request.app["client"]
    port = upstream_port(
        request.path,
        request.app["dashboard_port"],
        request.app["litellm_port"],
    )
    inference = port == request.app["litellm_port"]
    body = request.content.iter_chunked(64 * 1024) if request.can_read_body else None
    headers = forwarded_headers(request, forward_authorization=not inference)
    if inference:
        if not inference_route(request.method, request.path):
            raise web.HTTPNotFound()
        try:
            public_key = public_proxy_key(request.app["runtime"])
            scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
            if public_key and (scheme.lower() != "bearer" or
                               not hmac.compare_digest(supplied.encode(), public_key.encode())):
                raise web.HTTPUnauthorized(headers={"WWW-Authenticate": "Bearer"})
            headers["Authorization"] = f"Bearer {internal_proxy_key(request.app['runtime'])}"
        except (OSError, ValueError) as exc:
            raise web.HTTPServiceUnavailable(text="Autenticación interna no disponible") from exc
        for name in set(headers):
            if name.lower().startswith("x-litellm-") or name.lower() in {"api-key", "x-api-key"}:
                headers.popall(name, None)
        target = URL.build(scheme="http", host="127.0.0.1", port=port, path=request.path).with_query(request.query)
    else:
        target = f"http://127.0.0.1:{port}{request.rel_url}"
    try:
        upstream = await session.request(
            request.method,
            target,
            headers=headers,
            data=body,
            allow_redirects=False,
        )
    except ClientConnectionError as exc:
        raise web.HTTPBadGateway(text="El servicio interno no está disponible") from exc
    response_headers = CIMultiDict(
        (name, value)
        for name, value in upstream.headers.items()
        if name.lower() not in HOP_BY_HOP_HEADERS | {"content-length"}
    )
    response = web.StreamResponse(status=upstream.status, headers=response_headers)
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_chunked(64 * 1024):
            await response.write(chunk)
        await response.write_eof()
    finally:
        upstream.release()
    return response


async def client_context(app: web.Application):
    timeout = ClientTimeout(total=None, sock_read=None)
    async with ClientSession(
        timeout=timeout,
        connector=TCPConnector(limit=0),
        auto_decompress=False,
    ) as session:
        app["client"] = session
        yield


def build_app(dashboard_port: int, litellm_port: int, runtime: Path | None = None) -> web.Application:
    app = web.Application(client_max_size=100 * 1024**2)
    app["dashboard_port"] = dashboard_port
    app["litellm_port"] = litellm_port
    app["runtime"] = runtime if runtime is not None else Path.cwd() / "runtime"
    app.cleanup_ctx.append(client_context)
    app.router.add_route("*", "/{path:.*}", proxy)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--dashboard-port", required=True, type=int)
    parser.add_argument("--litellm-port", required=True, type=int)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    args = parser.parse_args()
    ssl_context = None
    if args.cert and args.key:
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(args.cert, args.key)
    web.run_app(
        build_app(args.dashboard_port, args.litellm_port),
        host=args.host,
        port=args.port,
        ssl_context=ssl_context,
        print=None,
    )


if __name__ == "__main__":
    main()
