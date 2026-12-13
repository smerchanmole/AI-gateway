"""Optional Cloudera service discovery without exposing credentials to the browser."""

from __future__ import annotations

import hashlib
import base64
import json
import os
import re
import ssl
import sqlite3
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from datetime import datetime, timezone
from gateway.embedding import is_embedqa


class ClouderaCatalog:
    """Local repository and HTTP adapter for the Cloudera catalog.

    Esta clase concentra tres responsabilidades que comparten las mismas
    credenciales: CRUD de conexiones, descubrimiento/prueba de endpoints y
    renovación de tokens. La frontera es deliberada: el resto de la aplicación
    sólo recibe estructuras saneadas y variables de entorno temporales.
    """

    SECRET_FIELDS = {"token", "workload_password", "cdp_private_key", "tls_ca_pem", "workbench_api_key"}
    TLS_VERIFICATION_MODES = {"system", "custom_ca", "disabled"}
    PUBLIC_APP_NO_AUTH = "__IA_GATEWAY_PUBLIC_APP_NO_AUTH__"
    CAI_RUNTIME_COMPATIBILITY = {
        "1.5.5_sp2": {"7.1.9_sp1", "7.3.1"},
        "1.5.5_sp2_chf1": {"7.1.9_sp1", "7.3.1", "7.3.2"},
        "1.5.5_sp3": {"7.1.9_sp2", "7.3.1", "7.3.2"},
    }
    CAI_VERSION_LABELS = {
        "1.5.5_sp2": "1.5.5 SP2",
        "1.5.5_sp2_chf1": "1.5.5 SP2 CHF1",
        "1.5.5_sp3": "1.5.5 SP3",
    }
    RUNTIME_VERSION_LABELS = {
        "7.1.9_sp1": "7.1.9 SP1",
        "7.1.9_sp2": "7.1.9 SP2",
        "7.3.1": "7.3.1",
        "7.3.2": "7.3.2",
        "legacy": "heredada",
        "7.3.2_plus": "7.3.2+ (heredada)",
    }

    @staticmethod
    def _endpoint_profile(endpoint: dict[str, Any]) -> dict[str, Any]:
        """Distinguish protocol, engine, and contract without conflating them.

        ``api_standard=openai`` describe el contrato HTTP, no demuestra que el
        servidor sea vLLM. Damos prioridad a metadatos explícitos y usamos URL
        y familia de modelo únicamente como fallback auditable.
        """

        url = str(endpoint.get("url") or "")
        model_name = str(endpoint.get("model_name") or endpoint.get("modelName") or "")
        task = str(endpoint.get("task") or "")
        api_standard = str(endpoint.get("api_standard") or endpoint.get("apiStandard") or "")
        explicit_fields = (
            "engine", "runtime", "runtime_name", "runtimeName", "serving_engine",
            "servingEngine", "inference_server", "inferenceServer", "model_server",
            "modelServer", "framework", "backend",
        )
        explicit = " ".join(str(endpoint.get(field) or "") for field in explicit_fields).lower()
        runtime_metadata = json.dumps(endpoint.get("runtime_info") or {}, ensure_ascii=False,
                                      default=str).lower()
        all_metadata = json.dumps(endpoint, ensure_ascii=False, default=str).lower()
        lowered_url = url.lower()
        lowered_model = model_name.lower()

        if "triton" in explicit:
            engine, source = "triton", "metadata"
        elif "vllm" in explicit:
            engine, source = "vllm", "metadata"
        elif re.search(r"(^|[^a-z])nim([^a-z]|$)", explicit):
            engine, source = "nim", "metadata"
        elif re.search(r"(^|[^a-z])nim([^a-z]|$)", runtime_metadata):
            engine, source = "nim", "metadata"
        elif "vllm" in runtime_metadata:
            engine, source = "vllm", "metadata"
        elif "triton" in runtime_metadata:
            engine, source = "triton", "metadata"
        elif "/v2/models/" in lowered_url or "triton" in all_metadata:
            engine, source = "triton", "url" if "/v2/models/" in lowered_url else "metadata"
        elif "vllm" in all_metadata:
            engine, source = "vllm", "metadata"
        elif re.search(r"(^|[^a-z])nim([^a-z]|$)", all_metadata):
            engine, source = "nim", "metadata"
        elif is_embedqa(lowered_model, lowered_url) or "nv-rerankqa" in lowered_model:
            engine, source = "nim", "model"
        elif "openai" in api_standard.lower() or "/v1" in lowered_url:
            engine, source = "openai-compatible", "protocol"
        else:
            engine, source = "unknown", "unknown"

        searchable = f"{task} {model_name} {url}".lower()
        if "embed" in searchable:
            task_family = "embedding"
        elif "rerank" in searchable:
            task_family = "reranking"
        elif any(marker in searchable for marker in ("generation", "chat", "completion")):
            task_family = "generation"
        else:
            task_family = "inference"

        canonical_model = re.sub(r"-(query|passage)$", "", model_name, flags=re.IGNORECASE)
        asymmetric_embedding = (
            task_family == "embedding"
            and engine == "nim"
            and (is_embedqa(canonical_model, lowered_url) or "retriever" in canonical_model.lower())
        )
        return {
            "serving_engine": engine,
            "runtime_backend": ("triton" if engine == "nim" and "triton" in all_metadata else engine),
            "engine_source": source,
            "task_family": task_family,
            "canonical_model_name": canonical_model or model_name,
            "requires_input_type": asymmetric_embedding,
            "embedding_input_types": ["query", "passage"] if asymmetric_embedding else [],
        }

    @staticmethod
    def _normalize_renewal_url(value: str) -> str:
        """Accept either a normal URL or a Markdown link copied from documentation."""

        candidate = str(value or "").strip()
        markdown = re.fullmatch(r"\[[^\]]+\]\((https?://[^)]+)\)", candidate)
        if markdown:
            candidate = markdown.group(1).strip()
        candidate = candidate.strip("<>").rstrip("/")
        if not candidate:
            return ""
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RuntimeError("La URL de renovación debe ser una URL HTTP o HTTPS válida")
        # IAM retains the historical ``altus`` hostname for the us-west-1
        # Control Plane. The symmetrical name under ``cdp.cloudera.com`` looks
        # plausible but has no DNS record and causes NameResolutionError.
        if (parsed.hostname or "").lower() == "iamapi.us-west-1.cdp.cloudera.com":
            parsed = parsed._replace(netloc="iamapi.us-west-1.altus.cloudera.com")
            candidate = urllib.parse.urlunparse(parsed)
        return candidate

    @classmethod
    def _validate_renewal_url(cls, value: str, platform: str, onpremise_version: str) -> str:
        """Prevent console and HTML page URLs from being mistaken for credential APIs."""

        normalized = cls._normalize_renewal_url(value)
        if not normalized:
            return ""
        parsed = urllib.parse.urlparse(normalized)
        path = parsed.path.rstrip("/").lower()
        hostname = (parsed.hostname or "").lower()
        if platform == "cloud":
            if hostname.startswith(("console.", "console-", "consoles.")):
                raise RuntimeError("La URL de tokens Cloud debe ser el API IAM, no la consola CDP")
            return normalized
        if "token-generation" in path or path.endswith(".html"):
            target = ("el origen de Management Console/Control Plane" if onpremise_version != "legacy"
                      else "la URL del API Knox terminada en /token")
            raise RuntimeError(f"Has pegado la página web Token Generation. Usa {target}")
        if onpremise_version != "legacy":
            # In modern Private Cloud the CDP CLI signs against Control Plane
            # IAM. Its ``pvcapipath`` extension adds ``/api/v1``; retaining
            # another path here would duplicate it.
            if path not in {"", "/api", "/api/v1"}:
                raise RuntimeError(
                    "Para renovar CDP_TOKEN usa el origen de Management Console/Control Plane, sin rutas de Knox"
                )
            return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
        elif not path.endswith("/token"):
            raise RuntimeError("La URL de tokens Knox debe ser el endpoint completo terminado en /token")
        return normalized

    @classmethod
    def _validate_onpremise_profile(cls, platform: str, kind: str, cai_version: str,
                                    runtime_version: str, auth_mode: str,
                                    credential_type: str) -> None:
        """Validate only new CAI profiles while keeping legacy records readable."""

        if platform != "onpremise" or kind != "inference" or runtime_version in {"legacy", "7.3.2_plus"}:
            return
        if cai_version not in cls.CAI_RUNTIME_COMPATIBILITY:
            raise RuntimeError("Selecciona una versión válida de Cloudera AI 1.5.5")
        if runtime_version not in cls.CAI_RUNTIME_COMPATIBILITY[cai_version]:
            raise RuntimeError(
                f"{cls.CAI_VERSION_LABELS[cai_version]} no figura como compatible con Runtime "
                f"{cls.RUNTIME_VERSION_LABELS.get(runtime_version, runtime_version)} en la matriz oficial"
            )
        if auth_mode not in {"manual", "ums_auto"}:
            raise RuntimeError("Selecciona credencial existente o CDP_TOKEN automático")
        if credential_type not in {"cdp_token", "knox_api_key"}:
            raise RuntimeError("Selecciona CDP_TOKEN o Knox API key")
        if (auth_mode == "manual" and credential_type == "knox_api_key"
                and not (cai_version == "1.5.5_sp3"
                         and runtime_version in {"7.1.9_sp2", "7.3.2"})):
            raise RuntimeError(
                "Knox API key sólo está certificada para CAI 1.5.5 SP3 con Runtime 7.1.9 SP2 o 7.3.2"
            )

    def __init__(self, runtime_dir: Path) -> None:
        """Locate the private SQLite store and migrate legacy JSON when present."""

        self.path = runtime_dir / "cloudera.sqlite3"
        self.legacy_path = runtime_dir / "cloudera-connections.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._renewal_lock = threading.RLock()
        self._initialize_store()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def _initialize_store(self) -> None:
        """Create SQLite and import the former JSON catalog exactly once."""

        with self._renewal_lock, self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS catalog_state (
                id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                )"""
            )
            os.chmod(self.path, 0o600)
            exists = connection.execute("SELECT 1 FROM catalog_state WHERE id=1").fetchone()
            if exists:
                return
            initial: dict[str, Any] = {"connections": [], "model_tokens": {}}
            try:
                legacy = json.loads(self.legacy_path.read_text(encoding="utf-8"))
                if isinstance(legacy, dict):
                    initial = legacy
            except (OSError, ValueError):
                pass
            connection.execute(
                "INSERT INTO catalog_state(id,payload) VALUES(1,?)",
                (json.dumps(initial, ensure_ascii=False),),
            )

    def _read(self) -> dict[str, Any]:
        """Read the catalog document within a short SQLite transaction."""

        try:
            with self._renewal_lock, self._connect() as connection:
                row = connection.execute("SELECT payload FROM catalog_state WHERE id=1").fetchone()
            data = json.loads(row[0]) if row else {}
            return data if isinstance(data, dict) else {"connections": [], "model_tokens": {}}
        except (OSError, ValueError, sqlite3.Error):
            return {"connections": [], "model_tokens": {}}

    def _write(self, data: dict[str, Any]) -> None:
        """Update the catalog atomically and restrict permissions to its owner."""

        payload = json.dumps(data, ensure_ascii=False)
        with self._renewal_lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO catalog_state(id,payload,updated_at)
                VALUES(1,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,
                updated_at=excluded.updated_at""",
                (payload,),
            )
        os.chmod(self.path, 0o600)

    @staticmethod
    def _id(kind: str, url: str) -> str:
        """Create a stable ID without storing a second copy of the URL."""

        return hashlib.sha256(f"{kind}:{url.rstrip('/')}".encode()).hexdigest()[:12]

    @staticmethod
    def _normalize_workbench_app_url(value: str) -> str:
        """Return the exact OpenAI chat endpoint exposed by a Workbench App.

        Older UI flows could append the classic Workbench ``/model`` route and
        then append the OpenAI route again. Keeping this repair in the catalog
        also makes already-saved connections usable without recreation.
        """

        parsed = urllib.parse.urlparse(str(value or "").strip())
        path = parsed.path.rstrip("/")
        marker = "/v1/chat/completions"
        if marker in path:
            # The first complete OpenAI route is authoritative; anything after
            # it is an accidental suffix such as /model/v1/chat/completions.
            path = f"{path.split(marker, 1)[0]}{marker}"
        elif path.endswith("/v1"):
            path = f"{path}/chat/completions"
        elif path.endswith("/model"):
            path = f"{path[:-len('/model')]}{marker}"
        elif not path.endswith("/chat/completions"):
            path = f"{path}{marker}" if path else marker
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))

    @staticmethod
    def _token_metadata(token: str) -> dict[str, Any]:
        """Read declared JWT dates without mistaking parsing for cryptographic verification."""
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            expiration = int(claims["exp"])
            return {"token_expires_at": datetime.fromtimestamp(expiration, timezone.utc).isoformat(),
                    "token_expired": expiration <= datetime.now(timezone.utc).timestamp()}
        except (IndexError, KeyError, ValueError, TypeError, json.JSONDecodeError):
            return {"token_expires_at": None, "token_expired": False}

    @classmethod
    def _connection_token_metadata(cls, connection: dict[str, Any]) -> dict[str, Any]:
        """Use ``exp`` or, when absent, the expiry declared by issuer or operator."""

        metadata = cls._token_metadata(str(connection.get("token") or ""))
        if metadata.get("token_expires_at") or not connection.get("token_expire_at"):
            return metadata
        declared = connection["token_expire_at"]
        try:
            if isinstance(declared, (int, float)) or str(declared).isdigit():
                timestamp = float(declared)
                if timestamp > 10_000_000_000:
                    timestamp /= 1000
                expiration = datetime.fromtimestamp(timestamp, timezone.utc)
            else:
                expiration = datetime.fromisoformat(str(declared).replace("Z", "+00:00"))
                if expiration.tzinfo is None:
                    expiration = expiration.replace(tzinfo=timezone.utc)
            return {"token_expires_at": expiration.astimezone(timezone.utc).isoformat(),
                    "token_expired": expiration.timestamp() <= datetime.now(timezone.utc).timestamp()}
        except (OverflowError, OSError, TypeError, ValueError):
            return metadata

    @staticmethod
    def _normalize_declared_expiry(value: str) -> str:
        """Normalize the administrative expiry date of an opaque API key."""

        candidate = str(value or "").strip()
        if not candidate:
            return ""
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
                expiration = datetime.fromisoformat(candidate).replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc,
                )
            else:
                expiration = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
                if expiration.tzinfo is None:
                    expiration = expiration.replace(tzinfo=timezone.utc)
            if expiration.timestamp() <= datetime.now(timezone.utc).timestamp():
                raise RuntimeError("La fecha de caducidad administrativa debe estar en el futuro")
            return expiration.astimezone(timezone.utc).isoformat()
        except ValueError as exc:
            raise RuntimeError("La fecha de caducidad administrativa no es válida") from exc

    @classmethod
    def _validate_tls_settings(cls, mode: str, ca_pem: str) -> tuple[str, str]:
        """Validate TLS policy and an optional PEM bundle before persisting it."""

        normalized_mode = str(mode or "system").strip().lower()
        if normalized_mode not in cls.TLS_VERIFICATION_MODES:
            raise RuntimeError("Selecciona una política válida de verificación TLS")
        normalized_pem = str(ca_pem or "").strip()
        if normalized_mode != "custom_ca":
            return normalized_mode, ""
        if not normalized_pem:
            raise RuntimeError("Pega el certificado raíz/intermedio en formato PEM para usar una CA privada")
        if len(normalized_pem.encode("utf-8")) > 262_144:
            raise RuntimeError("El bundle de CA no puede superar 256 KB")
        certificates = re.findall(
            r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
            normalized_pem,
            flags=re.DOTALL,
        )
        if not certificates:
            raise RuntimeError("El bundle no contiene ningún certificado PEM válido")
        try:
            for certificate in certificates:
                ssl.PEM_cert_to_DER_cert(certificate)
        except ValueError as exc:
            raise RuntimeError("El bundle contiene un certificado PEM no válido") from exc
        return normalized_mode, "\n".join(certificates) + "\n"

    def _ca_bundle_path(self, connection_id: str) -> Path:
        """Return a stable private path for the bundle used by the CDP CLI."""

        ca_dir = self.path.parent / "cloudera-ca"
        ca_dir.mkdir(parents=True, exist_ok=True)
        return ca_dir / f"{connection_id}.pem"

    def _write_ca_bundle(self, connection: dict[str, Any]) -> Path:
        """Materialize the PEM immediately before invoking the CDP CLI."""

        ca_path = self._ca_bundle_path(str(connection["id"]))
        ca_path.write_text(str(connection.get("tls_ca_pem") or ""), encoding="utf-8")
        os.chmod(ca_path, 0o600)
        return ca_path

    def tls_verification_for(self, api_key_reference: str = "", url: str = "",
                             as_context: bool = False) -> bool | str | ssl.SSLContext | None:
        """Resolve TLS policy from a ``CLOUDERA_*`` reference or its URL.

        Devuelve ``None`` para conservar el comportamiento normal, ``False``
        para el modo diagnóstico y un contexto/ruta PEM para una CA privada.
        """

        reference = str(api_key_reference or "").removeprefix("os.environ/")
        hostname = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
        selected = None
        for connection in self._read().get("connections", []):
            connection_id = str(connection.get("id") or "")
            expected_prefix = f"CLOUDERA_{connection_id.upper()}_"
            connection_host = (urllib.parse.urlparse(str(connection.get("url") or "")).hostname or "").lower()
            if (reference and reference.startswith(expected_prefix)) or (
                hostname and connection_host and
                (hostname == connection_host or hostname == f"modelservice.{connection_host}")
            ):
                selected = connection
                break
        if not selected:
            return None
        mode = str(selected.get("tls_verification") or "system")
        if mode == "disabled":
            return False
        if mode != "custom_ca":
            return None
        if as_context:
            return self._tls_context(selected)
        return str(self._write_ca_bundle(selected))

    @staticmethod
    def _tls_context(connection: dict[str, Any]) -> ssl.SSLContext | None:
        """Build the TLS context shared by catalog calls and probes.

        Los certificados de algunos Private Cloud antiguos no incluyen AKI.
        Para una CA proporcionada explícitamente relajamos sólo X509_STRICT;
        la cadena, fechas y hostname continúan verificándose.
        """

        mode = str(connection.get("tls_verification") or "system")
        if mode == "system":
            return None
        if mode == "disabled":
            return ssl._create_unverified_context()
        context = ssl.create_default_context()
        context.load_verify_locations(cadata=str(connection.get("tls_ca_pem") or ""))
        strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
        if strict_flag:
            context.verify_flags &= ~strict_flag
        return context

    @classmethod
    def _urlopen(cls, request: urllib.request.Request, connection: dict[str, Any],
                 timeout: int = 20):
        """Open HTTPS with connection-scoped TLS policy without changing global state."""

        context = cls._tls_context(connection)
        if context is None:
            return urllib.request.urlopen(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout, context=context)

    def connections(self) -> list[dict[str, Any]]:
        """Return the public connection view with secret-presence indicators."""

        result = []
        for item in self._read().get("connections", []):
            public_item = dict(item)
            if item.get("kind") == "workbench_app":
                public_item["url"] = self._normalize_workbench_app_url(str(item.get("url") or ""))
            metadata = self._connection_token_metadata(item) if item.get("token") else {
                "token_expires_at": None, "token_expired": False,
            }
            renewal_ready = self._renewal_ready(item)
            version = self._onpremise_version(item)
            renewal_due_at = None
            rotation_due_at = None
            if metadata.get("token_expires_at"):
                expiration = datetime.fromisoformat(str(metadata["token_expires_at"]))
                action_due_at = datetime.fromtimestamp(
                    expiration.timestamp() - self._renewal_lead_seconds(item, str(metadata["token_expires_at"])),
                    timezone.utc,
                ).isoformat()
                if renewal_ready:
                    renewal_due_at = action_due_at
                else:
                    rotation_due_at = action_due_at
            if not item.get("token"):
                lifecycle = "missing"
            elif metadata.get("token_expires_at") and renewal_ready:
                lifecycle = "renewable"
            elif metadata.get("token_expires_at"):
                lifecycle = "expiring_manual"
            elif (item.get("platform", "cloud") == "onpremise"
                  and (item.get("credential_type") == "knox_api_key"
                       or version == "7.3.2_plus")):
                lifecycle = "long_lived_unverified"
            else:
                lifecycle = "expiry_unknown"
            result.append({"platform": "cloud", "probe_interval_minutes": 5,
                           "onpremise_version": version,
                           "runtime_version_label": self.RUNTIME_VERSION_LABELS.get(version, version),
                           "cai_version": item.get("cai_version", "1.5.5_sp3"),
                           "cai_version_label": self.CAI_VERSION_LABELS.get(
                               str(item.get("cai_version") or "1.5.5_sp3"),
                               str(item.get("cai_version") or ""),
                           ),
                           "onpremise_auth_mode": item.get("onpremise_auth_mode", ""),
                           "credential_type": item.get("credential_type", "cdp_token"),
                           **{k: v for k, v in public_item.items() if k not in self.SECRET_FIELDS}} |
                          {"has_token": bool(item.get("token")),
                           "has_workload_password": bool(item.get("workload_password")),
                           "has_cdp_private_key": bool(item.get("cdp_private_key")),
                           "has_workbench_api_key": bool(item.get("workbench_api_key")),
                           "has_tls_ca": bool(item.get("tls_ca_pem")),
                           "renewal_ready": renewal_ready,
                           "renewal_supported": renewal_ready,
                           "renewal_due_at": renewal_due_at,
                           "rotation_due_at": rotation_due_at,
                           "credential_lifecycle": lifecycle} | metadata)
        return result

    @staticmethod
    def _onpremise_version(connection: dict[str, Any]) -> str:
        """Migrate old connections by inferring v2 when the URL already declares it."""

        configured = str(connection.get("onpremise_version") or "").strip()
        if configured in {"7.1.9_sp1", "7.1.9_sp2", "7.3.1", "7.3.2", "7.3.2_plus", "legacy"}:
            return configured
        return "7.3.2_plus" if "/api/v2/" in str(connection.get("renewal_url") or "") else "legacy"

    @staticmethod
    def _renewal_ready(connection: dict[str, Any]) -> bool:
        """Report whether enough data exists to generate or renew the token."""

        if not str(connection.get("renewal_url") or "").strip():
            return False
        if connection.get("platform", "cloud") == "cloud":
            return bool(connection.get("cdp_access_key_id") and connection.get("cdp_private_key"))
        if ClouderaCatalog._onpremise_version(connection) != "legacy":
            # AI Inference accepts the UMS CDP_TOKEN. In Private Cloud it is
            # obtained unattended by signing Control Plane IAM with an access
            # key; it does not depend on an SSO cookie or Basic Authentication.
            return bool(connection.get("kind") == "inference"
                        and connection.get("cdp_access_key_id")
                        and connection.get("cdp_private_key"))
        return bool(connection.get("workload_user") and connection.get("workload_password"))

    @classmethod
    def _uses_iam_renewal(cls, connection: dict[str, Any]) -> bool:
        """Distinguish signed IAM from legacy Knox Basic issuance."""

        return (connection.get("platform", "cloud") == "cloud"
                or (connection.get("platform") == "onpremise"
                    and cls._onpremise_version(connection) != "legacy"
                    and connection.get("kind") == "inference"))

    @classmethod
    def _renewal_lead_seconds(cls, connection: dict[str, Any], expires_at: str) -> float:
        """Calculate an early window without causing continuous renewals.

        El valor configurable se limita a un cuarto de la vida del token. Así
        un UMS JWT de una hora se rota unos 15 minutos antes y una credencial
        renovable de 90 días puede rotarse hasta siete días antes.
        """

        try:
            configured = int(os.environ.get("CDP_RENEWAL_LEAD_SECONDS", "604800"))
        except ValueError:
            configured = 604800
        configured = max(60, min(2_592_000, configured))
        expiration = datetime.fromisoformat(expires_at).timestamp()
        issued_at: float | None = None
        token = str(connection.get("token") or "")
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            if claims.get("iat") is not None:
                issued_at = float(claims["iat"])
        except (IndexError, ValueError, TypeError, json.JSONDecodeError):
            pass
        if issued_at is None and connection.get("token_renewed_at"):
            try:
                issued_at = datetime.fromisoformat(
                    str(connection["token_renewed_at"]).replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                pass
        if issued_at is None or issued_at >= expiration:
            return float(min(configured, 600))
        return float(min(configured, max(60, (expiration - issued_at) * 0.25)))

    def save_connection(self, name: str, kind: str, url: str, token: str = "", platform: str = "cloud",
                        probe_interval_minutes: int = 5, workload_user: str = "", workload_password: str = "",
                        cdp_access_key_id: str = "", cdp_private_key: str = "", renewal_url: str = "",
                        workload_name: str = "DE", onpremise_version: str = "legacy",
                        credential_expires_at: str = "", cai_version: str = "1.5.5_sp3",
                        onpremise_auth_mode: str = "", credential_type: str = "cdp_token",
                        tls_verification: str = "system", tls_ca_pem: str = "",
                        workbench_mode: str = "catalog", workbench_model_type: str = "chat",
                        workbench_input_type: str = "passage",
                        workbench_api_key: str = "",
                        workbench_app_model: str = "",
                        workbench_app_auth_mode: str = "public") -> dict[str, Any]:
        """Create a connection after validating type, platform, URL, and JWT.

        Una URL completa de endpoint se reduce a esquema+dominio porque las
        APIs de descubrimiento viven en ese origen. Un campo secreto vacío
        conserva el valor anterior, lo que permite editar sin exponerlo.
        """

        if kind not in {"inference", "workbench", "workbench_app"}: raise RuntimeError("Tipo de conexión Cloudera no válido")
        if platform not in {"cloud", "onpremise"}: raise RuntimeError("La instalación debe ser Cloud u On-premise")
        if workbench_mode not in {"catalog", "direct"}:
            raise RuntimeError("Selecciona catálogo API v2 o endpoint directo para Workbench")
        if workbench_model_type not in {"chat", "embedding"}:
            raise RuntimeError("El contrato Workbench debe ser chat o embeddings")
        if workbench_input_type not in {"query", "passage"}:
            raise RuntimeError("El tipo de entrada de embeddings debe ser query o passage")
        if workbench_app_auth_mode not in {"public", "bearer"}:
            raise RuntimeError("La autenticación de Workbench App debe ser pública o Bearer")
        if onpremise_version not in {*self.RUNTIME_VERSION_LABELS}:
            raise RuntimeError("Selecciona una versión válida de Runtime on-premise")
        new_inference_profile = (platform == "onpremise" and kind == "inference"
                                 and onpremise_version not in {"legacy", "7.3.2_plus"})
        auth_mode = onpremise_auth_mode or (
            "ums_auto" if new_inference_profile and (renewal_url or cdp_access_key_id or cdp_private_key) else "manual"
        )
        self._validate_onpremise_profile(
            platform, kind, cai_version, onpremise_version, auth_mode, credential_type,
        )
        if not 1 <= probe_interval_minutes <= 1440: raise RuntimeError("El intervalo debe estar entre 1 y 1440 minutos")
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc: raise RuntimeError("La URL Cloudera no es válida")
        if parsed.hostname and parsed.hostname.lower().startswith(("console.", "console-", "consoles.")):
            raise RuntimeError("Has pegado la URL de la consola CDP. Abre el servicio y usa su URL de endpoints")
        pasted_access_key = urllib.parse.parse_qs(parsed.query).get("accessKey", [""])[0].strip()
        effective_token = token.strip() or (pasted_access_key if kind == "workbench" and workbench_mode == "direct" else "")
        if kind == "workbench_app" and workbench_app_auth_mode == "public":
            effective_token = ""
        # Catalog discovery needs only its origin. A direct Model Service
        # connection keeps /model but strips accessKey from the public URL.
        normalized = f"{parsed.scheme}://{parsed.netloc}"
        if kind == "workbench" and workbench_mode == "direct":
            normalized = f"{normalized}{parsed.path.rstrip('/') or '/model'}"
            if not normalized.endswith("/model"):
                normalized = f"{normalized}/model"
        elif kind == "workbench_app":
            normalized = self._normalize_workbench_app_url(url)
        metadata = self._token_metadata(effective_token) if effective_token else {}
        if metadata.get("token_expired"):
            raise RuntimeError(f"El JWT está caducado desde {metadata['token_expires_at']}. Genera uno nuevo en Cloudera")
        declared_expiry = self._normalize_declared_expiry(credential_expires_at)
        identity_url = normalized
        if kind == "workbench" and workbench_mode == "direct" and effective_token:
            identity_url = f"{normalized}:{hashlib.sha256(effective_token.encode()).hexdigest()}"
        data = self._read(); connection_id = self._id(kind, identity_url)
        previous = next((item for item in data.get("connections", []) if item.get("id") == connection_id), {})
        previous_mode = str(previous.get("onpremise_auth_mode") or auth_mode)
        same_auth_context = (previous.get("kind", kind) == kind and
                             previous.get("platform", platform) == platform and
                             (not new_inference_profile or previous_mode == auth_mode) and
                             (kind != "workbench" or previous.get("workbench_mode", workbench_mode) == workbench_mode))
        requested_tls_mode = str(tls_verification or "system").strip().lower()
        candidate_ca_pem = (tls_ca_pem or
                            (previous.get("tls_ca_pem", "")
                             if requested_tls_mode == "custom_ca" and same_auth_context else ""))
        effective_tls_mode, effective_ca_pem = self._validate_tls_settings(
            requested_tls_mode, candidate_ca_pem,
        )
        manual_modern_workbench = kind in {"workbench", "workbench_app"}
        manual_inference = new_inference_profile and auth_mode == "manual"
        renewal_candidate = ("" if manual_modern_workbench or manual_inference else
                             renewal_url or (previous.get("renewal_url", "") if same_auth_context else ""))
        effective_renewal_url = self._validate_renewal_url(
            renewal_candidate, platform, onpremise_version,
        )
        iam_credentials_allowed = (platform == "cloud" or
            (platform == "onpremise" and onpremise_version != "legacy" and kind == "inference"
             and (not new_inference_profile or auth_mode == "ums_auto")))
        entry = {"id": connection_id, "name": name.strip() or parsed.netloc, "kind": kind, "url": normalized,
                 "platform": platform, "probe_interval_minutes": probe_interval_minutes,
                 "onpremise_version": onpremise_version,
                 "cai_version": cai_version,
                 "onpremise_auth_mode": auth_mode if new_inference_profile else "",
                 "credential_type": credential_type if new_inference_profile else "cdp_token",
                 "token": ("" if kind == "workbench_app" and workbench_app_auth_mode == "public"
                           else effective_token or (previous.get("token", "") if same_auth_context else "")),
                 "workload_user": ((workload_user.strip() or (previous.get("workload_user", "") if same_auth_context else ""))
                                   if platform == "onpremise" and onpremise_version == "legacy" else ""),
                 "workload_password": ((workload_password or (previous.get("workload_password", "") if same_auth_context else ""))
                                       if platform == "onpremise" and onpremise_version == "legacy" else ""),
                 "cdp_access_key_id": ((cdp_access_key_id.strip() or (previous.get("cdp_access_key_id", "") if same_auth_context else ""))
                                       if iam_credentials_allowed else ""),
                 "cdp_private_key": ((cdp_private_key.strip() or (previous.get("cdp_private_key", "") if same_auth_context else ""))
                                     if iam_credentials_allowed else ""),
                 "renewal_url": effective_renewal_url,
                 "workload_name": workload_name.strip() or previous.get("workload_name", "DE"),
                 "tls_verification": effective_tls_mode,
                 "tls_ca_pem": effective_ca_pem,
                 "workbench_mode": workbench_mode if kind == "workbench" else "catalog",
                 "workbench_model_type": workbench_model_type if kind == "workbench" else "chat",
                 "workbench_input_type": workbench_input_type if kind == "workbench" else "passage",
                 "workbench_api_key": ((workbench_api_key.strip() or previous.get("workbench_api_key", ""))
                                       if kind == "workbench" and workbench_mode == "direct" else ""),
                 "workbench_app_model": (workbench_app_model.strip() if kind == "workbench_app" else ""),
                 "workbench_app_auth_mode": (workbench_app_auth_mode if kind == "workbench_app" else "public"),
                 "token_expire_at": ("" if kind == "workbench_app" and workbench_app_auth_mode == "public"
                    else declared_expiry or (previous.get("token_expire_at", "") if not effective_token else ""))}
        if kind == "workbench" and workbench_mode == "direct" and not entry["token"]:
            raise RuntimeError("Pega el accessKey del modelo o una URL /model?accessKey=…")
        if kind == "workbench_app" and not entry["workbench_app_model"]:
            raise RuntimeError("Indica el identificador de modelo que espera la Workbench App")
        if (kind == "workbench_app" and workbench_app_auth_mode == "bearer"
                and not entry["token"]):
            raise RuntimeError("Introduce la API key Bearer de la Workbench App")
        if new_inference_profile and auth_mode == "manual" and not entry["token"]:
            raise RuntimeError("Pega un CDP_TOKEN o una Knox API key para usar la opción de credencial existente")
        if new_inference_profile and auth_mode == "ums_auto" and not all((
            entry["renewal_url"], entry["cdp_access_key_id"], entry["cdp_private_key"],
        )):
            raise RuntimeError(
                "Para generar CDP_TOKEN automáticamente completa la URL de Management Console, "
                "CDP_ACCESS_KEY_ID y CDP_PRIVATE_KEY"
            )
        data["connections"] = [item for item in data.get("connections", []) if item.get("id") != connection_id] + [entry]
        self._write(data)
        return next(item for item in self.connections() if item["id"] == connection_id)

    def delete_connection(self, connection_id: str) -> None:
        """Delete a connection and all of its model-specific credentials."""

        data = self._read()
        data["connections"] = [item for item in data.get("connections", []) if item.get("id") != connection_id]
        data["model_tokens"] = {k: v for k, v in data.get("model_tokens", {}).items() if not k.startswith(f"{connection_id}:")}
        self._write(data)
        try:
            self._ca_bundle_path(connection_id).unlink()
        except FileNotFoundError:
            pass

    def update_connection(self, connection_id: str, name: str, kind: str, url: str, token: str = "",
                          platform: str = "cloud", probe_interval_minutes: int = 5, workload_user: str = "",
                          workload_password: str = "", cdp_access_key_id: str = "", cdp_private_key: str = "",
                          renewal_url: str = "", workload_name: str = "DE",
                          onpremise_version: str = "legacy", credential_expires_at: str = "",
                          cai_version: str = "1.5.5_sp3", onpremise_auth_mode: str = "",
                          credential_type: str = "cdp_token", tls_verification: str = "system",
                          tls_ca_pem: str = "", workbench_mode: str = "catalog",
                          workbench_model_type: str = "chat",
                          workbench_input_type: str = "passage",
                          workbench_api_key: str = "",
                          workbench_app_model: str = "",
                          workbench_app_auth_mode: str = "public") -> dict[str, Any]:
        """Edit a connection while preserving secrets when fields remain unchanged."""
        if kind not in {"inference", "workbench", "workbench_app"}: raise RuntimeError("Tipo de conexión Cloudera no válido")
        data = self._read()
        previous = next((item for item in data.get("connections", []) if item.get("id") == connection_id), None)
        if not previous:
            if not token.strip() and not (kind == "workbench_app" and workbench_app_auth_mode == "public"):
                raise RuntimeError("La conexión que estabas editando ya no existe. Cancela la edición o pega de nuevo la credencial para recrearla")
            return self.save_connection(name, kind, url, token, platform, probe_interval_minutes, workload_user,
                                        workload_password, cdp_access_key_id, cdp_private_key, renewal_url,
                                        workload_name, onpremise_version, credential_expires_at, cai_version,
                                        onpremise_auth_mode, credential_type, tls_verification, tls_ca_pem,
                                        workbench_mode, workbench_model_type, workbench_input_type,
                                        workbench_api_key, workbench_app_model,
                                        workbench_app_auth_mode)
        if platform not in {"cloud", "onpremise"}: raise RuntimeError("La instalación debe ser Cloud u On-premise")
        if workbench_mode not in {"catalog", "direct"}:
            raise RuntimeError("Selecciona catálogo API v2 o endpoint directo para Workbench")
        if workbench_model_type not in {"chat", "embedding"}:
            raise RuntimeError("El contrato Workbench debe ser chat o embeddings")
        if workbench_input_type not in {"query", "passage"}:
            raise RuntimeError("El tipo de entrada de embeddings debe ser query o passage")
        if workbench_app_auth_mode not in {"public", "bearer"}:
            raise RuntimeError("La autenticación de Workbench App debe ser pública o Bearer")
        if onpremise_version not in {*self.RUNTIME_VERSION_LABELS}:
            raise RuntimeError("Selecciona una versión válida de Runtime on-premise")
        new_inference_profile = (platform == "onpremise" and kind == "inference"
                                 and onpremise_version not in {"legacy", "7.3.2_plus"})
        auth_mode = onpremise_auth_mode or (
            "ums_auto" if new_inference_profile and (renewal_url or cdp_access_key_id or cdp_private_key) else "manual"
        )
        self._validate_onpremise_profile(
            platform, kind, cai_version, onpremise_version, auth_mode, credential_type,
        )
        if not 1 <= probe_interval_minutes <= 1440: raise RuntimeError("El intervalo debe estar entre 1 y 1440 minutos")
        # Reuse validation/normalization, then migrate model credentials if a
        # URL change produces a new connection identifier.
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc: raise RuntimeError("La URL Cloudera no es válida")
        if parsed.hostname and parsed.hostname.lower().startswith(("console.", "console-", "consoles.")):
            raise RuntimeError("Has pegado la URL de la consola CDP. Abre el servicio y usa su URL de endpoints")
        pasted_access_key = urllib.parse.parse_qs(parsed.query).get("accessKey", [""])[0].strip()
        effective_token = token.strip() or pasted_access_key or (
            str(previous.get("token") or "")
            if ((kind == "workbench" and workbench_mode == "direct"
                 and previous.get("workbench_mode") == "direct")
                or kind == "workbench_app") else ""
        )
        if kind == "workbench_app" and workbench_app_auth_mode == "public":
            effective_token = ""
        normalized = f"{parsed.scheme}://{parsed.netloc}"
        if kind == "workbench" and workbench_mode == "direct":
            normalized = f"{normalized}{parsed.path.rstrip('/') or '/model'}"
            if not normalized.endswith("/model"):
                normalized = f"{normalized}/model"
        elif kind == "workbench_app":
            normalized = self._normalize_workbench_app_url(url)
        metadata = self._token_metadata(effective_token) if effective_token else {}
        if metadata.get("token_expired"):
            raise RuntimeError(f"El JWT está caducado desde {metadata['token_expires_at']}. Genera uno nuevo en Cloudera")
        declared_expiry = self._normalize_declared_expiry(credential_expires_at)
        identity_url = normalized
        if kind == "workbench" and workbench_mode == "direct" and effective_token:
            identity_url = f"{normalized}:{hashlib.sha256(effective_token.encode()).hexdigest()}"
        same_endpoint_identity = (
            previous.get("kind") == kind
            and previous.get("url") == normalized
            and previous.get("workbench_mode", "catalog") == workbench_mode
        )
        # Rotating a secret must not rename the environment variable already
        # referenced by configured LiteLLM models.
        new_id = connection_id if same_endpoint_identity else self._id(kind, identity_url)
        previous_mode = str(previous.get("onpremise_auth_mode") or auth_mode)
        same_auth_context = (previous.get("kind") == kind and
                             previous.get("platform", "cloud") == platform and
                             (not new_inference_profile or previous_mode == auth_mode) and
                             (kind != "workbench" or previous.get("workbench_mode", "catalog") == workbench_mode))
        requested_tls_mode = str(tls_verification or "system").strip().lower()
        candidate_ca_pem = (tls_ca_pem or
                            (previous.get("tls_ca_pem", "")
                             if requested_tls_mode == "custom_ca" and same_auth_context else ""))
        effective_tls_mode, effective_ca_pem = self._validate_tls_settings(
            requested_tls_mode, candidate_ca_pem,
        )
        manual_modern_workbench = kind in {"workbench", "workbench_app"}
        manual_inference = new_inference_profile and auth_mode == "manual"
        renewal_candidate = ("" if manual_modern_workbench or manual_inference else
                             renewal_url or (previous.get("renewal_url", "") if same_auth_context else ""))
        effective_renewal_url = self._validate_renewal_url(
            renewal_candidate, platform, onpremise_version,
        )
        iam_credentials_allowed = (platform == "cloud" or
            (platform == "onpremise" and onpremise_version != "legacy" and kind == "inference"
             and (not new_inference_profile or auth_mode == "ums_auto")))
        entry = {"id": new_id, "name": name.strip() or parsed.netloc, "kind": kind, "url": normalized,
                 "platform": platform, "probe_interval_minutes": probe_interval_minutes,
                 "onpremise_version": onpremise_version,
                 "cai_version": cai_version,
                 "onpremise_auth_mode": auth_mode if new_inference_profile else "",
                 "credential_type": credential_type if new_inference_profile else "cdp_token",
                 "token": ("" if kind == "workbench_app" and workbench_app_auth_mode == "public"
                           else effective_token or (previous.get("token", "") if same_auth_context else "")),
                 "workload_user": ((workload_user.strip() or (previous.get("workload_user", "") if same_auth_context else ""))
                                   if platform == "onpremise" and onpremise_version == "legacy" else ""),
                 "workload_password": ((workload_password or (previous.get("workload_password", "") if same_auth_context else ""))
                                       if platform == "onpremise" and onpremise_version == "legacy" else ""),
                 "cdp_access_key_id": ((cdp_access_key_id.strip() or (previous.get("cdp_access_key_id", "") if same_auth_context else ""))
                                       if iam_credentials_allowed else ""),
                 "cdp_private_key": ((cdp_private_key.strip() or (previous.get("cdp_private_key", "") if same_auth_context else ""))
                                     if iam_credentials_allowed else ""),
                 "renewal_url": effective_renewal_url,
                 "workload_name": workload_name.strip() or previous.get("workload_name", "DE"),
                 "tls_verification": effective_tls_mode,
                 "tls_ca_pem": effective_ca_pem,
                 "workbench_mode": workbench_mode if kind == "workbench" else "catalog",
                 "workbench_model_type": workbench_model_type if kind == "workbench" else "chat",
                 "workbench_input_type": workbench_input_type if kind == "workbench" else "passage",
                 "workbench_api_key": ((workbench_api_key.strip() or previous.get("workbench_api_key", ""))
                                       if kind == "workbench" and workbench_mode == "direct" else ""),
                 "workbench_app_model": ((workbench_app_model.strip() or previous.get("workbench_app_model", ""))
                                         if kind == "workbench_app" else ""),
                 "workbench_app_auth_mode": (workbench_app_auth_mode if kind == "workbench_app" else "public"),
                 "token_expire_at": ("" if kind == "workbench_app" and workbench_app_auth_mode == "public"
                    else declared_expiry or
                    (previous.get("token_expire_at", "") if not token.strip() and not pasted_access_key else ""))}
        if kind == "workbench" and workbench_mode == "direct" and not entry["token"]:
            raise RuntimeError("Pega el accessKey del modelo o una URL /model?accessKey=…")
        if kind == "workbench_app" and not entry["workbench_app_model"]:
            raise RuntimeError("Indica el identificador de modelo que espera la Workbench App")
        if (kind == "workbench_app" and workbench_app_auth_mode == "bearer"
                and not entry["token"]):
            raise RuntimeError("Introduce la API key Bearer de la Workbench App")
        if new_inference_profile and auth_mode == "manual" and not entry["token"]:
            raise RuntimeError("Pega un CDP_TOKEN o una Knox API key para usar la opción de credencial existente")
        if new_inference_profile and auth_mode == "ums_auto" and not all((
            entry["renewal_url"], entry["cdp_access_key_id"], entry["cdp_private_key"],
        )):
            raise RuntimeError(
                "Para generar CDP_TOKEN automáticamente completa la URL de Management Console, "
                "CDP_ACCESS_KEY_ID y CDP_PRIVATE_KEY"
            )
        data["connections"] = [item for item in data.get("connections", []) if item.get("id") not in {connection_id, new_id}] + [entry]
        migrated = {}
        for key, value in data.get("model_tokens", {}).items():
            migrated[f"{new_id}:{key.split(':', 1)[1]}" if key.startswith(f"{connection_id}:") else key] = value
        data["model_tokens"] = migrated
        self._write(data)
        if new_id != connection_id:
            try:
                self._ca_bundle_path(connection_id).unlink()
            except FileNotFoundError:
                pass
        return next(item for item in self.connections() if item["id"] == new_id)

    def save_model_token(self, connection_id: str, external_id: str, token: str) -> str:
        """Associate a token with an endpoint and return its environment variable."""

        if not self._connection_record(connection_id): raise KeyError(connection_id)
        metadata = self._token_metadata(token.strip())
        if metadata.get("token_expired"):
            raise RuntimeError(f"El JWT del modelo ya está caducado desde {metadata['token_expires_at']}")
        data = self._read(); key = f"{connection_id}:{external_id}"
        data.setdefault("model_tokens", {})[key] = token.strip(); self._write(data)
        return self.environment_name(connection_id, external_id)

    def _connection_record(self, connection_id: str) -> dict[str, Any] | None:
        """Find the private record without requiring its credential to be valid."""

        return next((item for item in self._read().get("connections", []) if item.get("id") == connection_id), None)

    def model_credential(self, connection_id: str, external_id: str) -> tuple[str, str, dict[str, Any]]:
        """Resolve precedence: model token first, shared connection token second."""

        data = self._read(); specific = data.get("model_tokens", {}).get(f"{connection_id}:{external_id}")
        connection = next((item for item in data.get("connections", []) if item.get("id") == connection_id), None)
        if not connection: raise KeyError(connection_id)
        specific_metadata = self._token_metadata(specific) if specific else {}
        # An expired model-specific credential must not invalidate a connection
        # CDP_TOKEN that the supervisor keeps renewed.
        use_specific = bool(specific and not specific_metadata.get("token_expired"))
        token = specific if use_specific else connection.get("token", "")
        if not token and connection.get("kind") == "workbench_app":
            return "", "Sin autenticación", {"token_expires_at": None, "token_expired": False}
        if not token: raise RuntimeError("No hay credencial disponible para realizar la prueba")
        if use_specific:
            source = "Token del modelo"
        elif connection.get("kind") == "workbench" and connection.get("workbench_mode") == "direct":
            source = "accessKey del modelo Workbench"
        elif connection.get("kind") == "workbench":
            source = "API key de Workbench"
        elif connection.get("kind") == "workbench_app":
            source = "API key de Workbench App"
        elif specific:
            source = "CDP token de la conexión (fallback; token del modelo caducado)"
        else:
            source = "CDP token de la conexión"
        metadata = (specific_metadata if use_specific else self._connection_token_metadata(connection))
        return token, source, metadata

    def model_token_status(self, connection_id: str, external_id: str) -> dict[str, Any]:
        """Convert a private credential into UI-safe state."""

        try:
            _token, source, metadata = self.model_credential(connection_id, external_id)
            return {"credential_source": source, "credential_available": True, **metadata}
        except RuntimeError:
            return {"credential_source": None, "credential_available": False,
                    "token_expires_at": None, "token_expired": False}

    def renew_token(self, connection_id: str, force: bool = False) -> dict[str, Any]:
        """Generate or renew a token and replace the credential atomically."""
        data = self._read()
        connection = next((item for item in data.get("connections", []) if item.get("id") == connection_id), None)
        if not connection: raise KeyError(connection_id)
        token_missing = not str(connection.get("token") or "").strip()
        metadata = self._connection_token_metadata(connection)
        expires_at = metadata.get("token_expires_at")
        if token_missing and not force and not self._renewal_ready(connection):
            return {"renewed": False, "generated": False,
                    "message": "Falta el CDP token o completar los datos de generación", **metadata}
        if not token_missing and not expires_at and not force:
            return {"renewed": False, "message": "La credencial no declara caducidad", **metadata}
        if expires_at and not force:
            remaining = datetime.fromisoformat(expires_at).timestamp() - datetime.now(timezone.utc).timestamp()
            lead = self._renewal_lead_seconds(connection, expires_at)
            if remaining > lead:
                due_at = datetime.fromtimestamp(
                    datetime.fromisoformat(expires_at).timestamp() - lead, timezone.utc,
                ).isoformat()
                return {"renewed": False, "message": "El token todavía no ha entrado en su ventana de renovación",
                        "renewal_due_at": due_at, **metadata}
        renewal_url = self._normalize_renewal_url(connection.get("renewal_url", ""))
        if not renewal_url:
            raise RuntimeError("Configura la URL de renovación de esta conexión")
        # Also repair records created by older versions that stored a literal
        # Markdown link instead of its destination.
        if renewal_url != connection.get("renewal_url"):
            connection["renewal_url"] = renewal_url
            self._write(data)
        operation_message = ("Generando el CDP token inicial…" if token_missing else
                             "Token caducado o próximo a caducar, generando de nuevo…")
        connection.update({"renewal_state": "renewing",
                           "renewal_message": operation_message,
                           "renewal_last_attempt": datetime.now(timezone.utc).isoformat()})
        self._write(data)
        if self._uses_iam_renewal(connection):
            access_key = connection.get("cdp_access_key_id", "")
            private_key = connection.get("cdp_private_key", "")
            if not access_key or not private_key:
                raise RuntimeError("Para renovar por IAM se necesitan CDP_ACCESS_KEY_ID y CDP_PRIVATE_KEY")
            executable = self.path.parent.parent / ".venv" / "bin" / "cdp"
            if not executable.exists():
                raise RuntimeError("No está instalado CDP CLI. Ejecuta de nuevo la instalación de requirements.txt")
            env = os.environ.copy()
            env.update({"CDP_ACCESS_KEY_ID": access_key, "CDP_PRIVATE_KEY": private_key})
            try:
                timeout = max(10, min(300, int(os.environ.get("CDP_RENEWAL_TIMEOUT_SECONDS", "60"))))
            except ValueError:
                timeout = 60
            try:
                form_factor = "private" if connection.get("platform") == "onpremise" else "public"
                command = [str(executable)]
                tls_mode = str(connection.get("tls_verification") or "system")
                if tls_mode == "custom_ca":
                    command.extend(["--ca-bundle", str(self._write_ca_bundle(connection))])
                elif tls_mode == "disabled":
                    command.append("--no-verify-tls")
                command.extend(["--endpoint-url", renewal_url,
                    "--form-factor", form_factor, "iam",
                    "generate-workload-auth-token", "--workload-name", connection.get("workload_name") or "DE"])
                completed = subprocess.run(command,
                    capture_output=True, text=True, timeout=timeout, env=env)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"CDP CLI no respondió en {timeout} segundos. Comprueba que la WebApp tenga "
                    f"salida HTTPS hacia {urllib.parse.urlparse(renewal_url).hostname}"
                ) from exc
            if completed.returncode:
                detail = completed.stderr.strip()[-500:]
                if "CERTIFICATE_VERIFY_FAILED" in detail or "unable to get local issuer certificate" in detail:
                    if str(connection.get("tls_verification") or "system") == "custom_ca":
                        raise RuntimeError(
                            "No se pudo validar el certificado del Control Plane con la CA configurada. "
                            "Comprueba que el PEM incluya la CA raíz y las intermedias, y que el certificado "
                            "sea válido para el hostname."
                        )
                    raise RuntimeError(
                        "El contenedor de IA Gateway no confía en el certificado del Control Plane. "
                        "Edita la conexión y selecciona «CA privada (PEM)»; aceptar el certificado "
                        "en el navegador del PC no lo instala dentro de la WebApp."
                    )
                raise RuntimeError(f"CDP CLI no pudo renovar el token: {detail}")
            try: payload = json.loads(completed.stdout)
            except ValueError as exc: raise RuntimeError("CDP CLI devolvió una respuesta no válida") from exc
            token = payload.get("token")
            declared_expiry = payload.get("expireAt")
        else:
            user, password = connection.get("workload_user", ""), connection.get("workload_password", "")
            if not user or not password:
                raise RuntimeError("Para On-premise se necesitan WORKLOAD-USER y WORKLOAD-PASS")
            basic = base64.b64encode(f"{user}:{password}".encode()).decode()
            request = urllib.request.Request(renewal_url, method="GET",
                headers={"Authorization": f"Basic {basic}", "Accept": "application/json"})
            try:
                with self._urlopen(request, connection, timeout=20) as response: payload = json.load(response)
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"Knox rechazó la renovación con HTTP {exc.code}") from exc
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"No se pudo renovar mediante Knox: {exc}") from exc
            token = payload.get("access_token")
            declared_expiry = None
        if not token: raise RuntimeError("La respuesta de renovación no contiene ningún token")
        connection["token"] = token
        connection["token_renewed_at"] = datetime.now(timezone.utc).isoformat()
        connection["renewal_state"] = "ok"
        connection["renewal_message"] = ("Token inicial generado correctamente" if token_missing else
                                         "Token renovado correctamente")
        if declared_expiry: connection["token_expire_at"] = declared_expiry
        self._write(data)
        fresh = self._connection_token_metadata(connection)
        return {"renewed": True, "generated": token_missing,
                "message": ("Token generado y guardado" if token_missing else "Token renovado y guardado"), **fresh,
                "declared_expire_at": declared_expiry}

    def record_renewal_error(self, connection_id: str, message: str) -> None:
        """Persist a generation or renewal failure so it remains visible in the UI."""

        with self._renewal_lock:
            data = self._read()
            connection = next(
                (item for item in data.get("connections", []) if item.get("id") == connection_id),
                None,
            )
            if connection:
                connection.update({
                    "renewal_state": "error",
                    "renewal_message": message,
                    "renewal_next_retry": "Dentro de 1 minuto",
                })
                self._write(data)

    def renew_due_tokens(self) -> list[dict[str, Any]]:
        """Generate missing tokens and renew those approaching expiry."""
        results = []
        with self._renewal_lock:
            for connection in list(self._read().get("connections", [])):
                try:
                    result = self.renew_token(connection["id"], force=False)
                    if result.get("renewed"):
                        results.append({"connection_id": connection["id"], **result})
                except RuntimeError as exc:
                    self.record_renewal_error(str(connection.get("id")), str(exc))
                    results.append({"connection_id": connection.get("id"), "renewed": False, "error": str(exc)})
        return results

    def probe_model(self, connection_id: str, external_id: str, url: str, protocol: str,
                    model_name: str = "", task: str = "", has_chat_template: bool = True,
                    serving_engine: str = "", requires_input_type: bool = False) -> dict[str, Any]:
        """Run minimal inference against the exact URL published by Cloudera.

        Un endpoint OpenAI de Cloudera no está obligado a exponer ``/models``.
        La única prueba concluyente es usar el contrato y la URL anunciados por
        ``listEndpoints``/``describeEndpoint``; limitamos la salida a un token.
        """
        connection = self._probe_connection(connection_id, url)
        token, source, metadata = self.model_credential(connection_id, external_id)
        if metadata.get("token_expired"):
            return {"ok": False, "reachable": False, "credential_source": source, **metadata,
                    "message": "La credencial está caducada; no se envió ninguna petición"}
        target = url.rstrip("/")
        payload = None
        method = "GET"
        if protocol == "openai":
            method = "POST"
            normalized_task = task.lower()
            if "embed" in normalized_task:
                if not target.endswith("/embeddings"):
                    target = f"{target}/embeddings"
                payload = {"model": model_name or external_id, "input": ["health check"]}
                if serving_engine == "nim" and requires_input_type:
                    payload["model"] = re.sub(r"-(query|passage)$", "", str(payload["model"]),
                                              flags=re.IGNORECASE)
                    payload["input_type"] = "query"
            elif has_chat_template:
                if not target.endswith("/chat/completions"):
                    target = f"{target}/chat/completions"
                payload = {"model": model_name or external_id,
                           "messages": [{"role": "user", "content": "Responde solo OK"}],
                           "max_tokens": 1, "temperature": 0, "stream": False}
            else:
                if not target.endswith("/completions"):
                    target = f"{target}/completions"
                payload = {"model": model_name or external_id, "prompt": "OK", "max_tokens": 1}
        elif protocol == "workbench":
            method = "POST"
            if "embed" in task.lower():
                payload = {"request": {
                    "input": ["health check"],
                    "input_type": str(connection.get("workbench_input_type") or "query"),
                    "normalize": True,
                    "batch_size": 1,
                }}
            else:
                payload = {"request": {
                    "messages": [{"role": "user", "content": "Responde solo OK"}],
                    "max_tokens": 1,
                    "temperature": 0,
                    "enable_thinking": False,
                    "reasoning_effort": "low",
                }}
        elif "/v2/models/" in target:
            # In OIP the published URL already ends in /infer. A real probe needs
            # the model's tensor schema, so use standard readiness rather than
            # pretending to perform valid inference.
            target = f"{target.split('/v2/models/', 1)[0]}/v2/health/ready"
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if protocol == "workbench" and connection.get("workbench_mode") == "direct":
            if payload is not None:
                payload["accessKey"] = token
                body = json.dumps(payload).encode()
            if connection.get("workbench_api_key"):
                headers["Authorization"] = f"Bearer {connection['workbench_api_key']}"
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(target, data=body, method=method, headers=headers)
        started = datetime.now(timezone.utc)
        try:
            with self._urlopen(request, connection, timeout=20) as response:
                code = response.status
            contract = ("nim-embedding-query" if payload and payload.get("input_type") == "query"
                        else ("triton-readiness" if "/v2/health/ready" in target else protocol))
            return {"ok": 200 <= code < 300, "reachable": True, "http_status": code,
                    "latency_ms": round((datetime.now(timezone.utc) - started).total_seconds() * 1000),
                    "credential_source": source, **metadata,
                    "probe_url": target, "probe_contract": contract,
                    "message": ("El modelo respondió a una inferencia mínima" if payload is not None
                                else "El endpoint de readiness respondió correctamente")}
        except urllib.error.HTTPError as exc:
            authenticated = exc.code not in {401, 403}
            try:
                raw_detail = exc.read().decode(errors="replace")[:500]
                parsed_detail = json.loads(raw_detail)
                error_detail = str(parsed_detail.get("message") or parsed_detail.get("error") or raw_detail)
            except (AttributeError, ValueError, TypeError):
                error_detail = ""
            format_message = "El endpoint rechazó el contrato de prueba"
            if error_detail:
                format_message = f"{format_message}: {error_detail}"
            return {"ok": False, "reachable": True, "http_status": exc.code,
                    "latency_ms": round((datetime.now(timezone.utc) - started).total_seconds() * 1000),
                    "credential_source": source, "probe_url": target, **metadata,
                    "message": ("Credencial rechazada o sin permiso de acceso" if not authenticated else format_message)}
        except OSError as exc:
            return {"ok": False, "reachable": False, "http_status": None, "credential_source": source,
                    "probe_url": target, **metadata, "message": f"No se pudo conectar con el endpoint: {exc}"}

    def _probe_connection(self, connection_id: str, url: str) -> dict[str, Any]:
        connection = self._connection_record(connection_id)
        if not connection:
            raise KeyError(connection_id)
        endpoint = urllib.parse.urlparse(url)
        connection_host = urllib.parse.urlparse(connection["url"]).hostname
        allowed_hosts = {connection_host, f"modelservice.{connection_host}" if connection_host else None}
        if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in allowed_hosts or endpoint.username is not None:
            raise RuntimeError("La URL del modelo no pertenece a la conexión Cloudera seleccionada")
        return connection

    def probe_model_context(self, connection_id: str, external_id: str, url: str) -> dict[str, Any]:
        """Return discovery probe options without exposing provider credentials."""
        connection = self._probe_connection(connection_id, url)
        token, source, metadata = self.model_credential(connection_id, external_id)
        kind = str(connection["kind"])
        if kind == "workbench_app":
            variable = self.workbench_app_environment_name(connection_id) if token else ""
        elif source == "Token del modelo":
            variable = self.environment_name(connection_id, external_id)
        else:
            variable = self.connection_environment_name(connection_id)
        return {**metadata, "credential_source": source, "api_key_env": variable, "kind": kind,
                "workbench_input_type": connection.get("workbench_input_type") or "query"}

    @staticmethod
    def environment_name(connection_id: str, external_id: str) -> str:
        """Build a deterministic environment name for a model-specific token."""

        safe = re.sub(r"[^A-Z0-9]+", "_", external_id.upper()).strip("_")[:35]
        return f"CLOUDERA_{connection_id.upper()}_{safe}_TOKEN"

    @staticmethod
    def connection_environment_name(connection_id: str) -> str:
        """Build the environment name shared by a connection's models."""

        return f"CLOUDERA_{connection_id.upper()}_CDP_TOKEN"

    @staticmethod
    def workbench_app_environment_name(connection_id: str) -> str:
        """Name an optional app credential without presenting it as a CDP token."""

        return f"CLOUDERA_{connection_id.upper()}_APP_API_KEY"

    def environment(self) -> dict[str, str]:
        """Materialize secrets only in the LiteLLM subprocess environment."""

        data = self._read()
        result = {}
        for item in data.get("connections", []):
            if not item.get("id"):
                continue
            if item.get("kind") == "workbench_app" and not item.get("token"):
                # A previously authenticated model can retain this environment
                # reference in config.yaml after the connection becomes public.
                # The non-secret marker satisfies startup validation; the
                # callback removes api_key before every provider request.
                result[self.workbench_app_environment_name(item["id"])] = self.PUBLIC_APP_NO_AUTH
                continue
            if not item.get("token"):
                continue
            value = item["token"]
            if item.get("kind") == "workbench" and item.get("workbench_mode") == "direct":
                value = json.dumps({
                    "access_key": item["token"],
                    "authorization": item.get("workbench_api_key", ""),
                }, ensure_ascii=False)
            variable = (self.workbench_app_environment_name(item["id"])
                        if item.get("kind") == "workbench_app"
                        else self.connection_environment_name(item["id"]))
            result[variable] = value
        connections = {item.get("id"): item for item in data.get("connections", [])}
        for key, token in data.get("model_tokens", {}).items():
            connection_id, external_id = key.split(":", 1)
            effective = token
            if self._token_metadata(token).get("token_expired"):
                connection = connections.get(connection_id) or {}
                fallback = str(connection.get("token") or "")
                if fallback and not self._connection_token_metadata(connection).get("token_expired"):
                    effective = fallback
            result[self.environment_name(connection_id, external_id)] = effective
        return result

    def _connection(self, connection_id: str) -> dict[str, Any]:
        """Return an API-ready connection or explain credential/expiry failure."""

        connection = next((item for item in self._read().get("connections", []) if item.get("id") == connection_id), None)
        if not connection: raise KeyError(connection_id)
        if connection.get("kind") == "workbench_app":
            connection = dict(connection)
            connection["url"] = self._normalize_workbench_app_url(str(connection.get("url") or ""))
        if not connection.get("token") and connection.get("kind") == "workbench_app":
            return connection
        if not connection.get("token"):
            if connection.get("kind") == "workbench" and connection.get("workbench_mode") == "direct":
                raise RuntimeError("Añade el accessKey del modelo Workbench antes de preparar el endpoint")
            raise RuntimeError("Añade el CDP/API token antes de descubrir modelos")
        metadata = self._connection_token_metadata(connection)
        if metadata.get("token_expired"):
            raise RuntimeError(f"El JWT de esta conexión caducó en {metadata['token_expires_at']}. Edítala y pega un token nuevo")
        return connection

    def _request(self, url: str, token: str, method: str = "GET",
                 payload: dict[str, Any] | None = None,
                 connection: dict[str, Any] | None = None) -> Any:
        """Small JSON client that translates HTTP failures into actionable messages."""

        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(url, data=body, method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self._urlopen(request, connection or {}, timeout=20) as response: return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            if exc.code in {401, 403}:
                message = "Credencial rechazada o sin permisos para listar endpoints"
            elif exc.code == 404:
                message = "Ruta API no encontrada. Comprueba que la URL contiene sólo el dominio de la instancia"
            else:
                message = f"Cloudera respondió HTTP {exc.code}"
            raise RuntimeError(f"{message}. Detalle: {detail or 'sin cuerpo de respuesta'}") from exc
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"No se pudo consultar Cloudera: {exc}") from exc

    @staticmethod
    def _items(payload: Any, *keys: str) -> list[dict[str, Any]]:
        """Normalize direct lists or collections wrapped by different APIs."""

        if isinstance(payload, list): return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            for key in keys:
                if isinstance(payload.get(key), list): return payload[key]
        return []

    def discover(self, connection_id: str) -> list[dict[str, Any]]:
        """Discover AI Inference endpoints or Workbench deployments.

        El resultado común incluye URL, estado, protocolo, modelo interno y
        credencial efectiva. Así JavaScript no necesita conocer las diferencias
        entre ``listEndpoints`` y el árbol proyectos→modelos→deployments.
        """

        connection = self._connection(connection_id)
        if connection["kind"] == "workbench_app":
            external_id = f"app-{connection_id}"
            model_name = str(connection.get("workbench_app_model") or "").strip()
            token_status = self.model_token_status(connection_id, external_id)
            return [{
                "connection_id": connection_id,
                "source": "Cloudera AI Workbench App",
                "external_id": external_id,
                "name": model_name,
                "model_name": model_name,
                "canonical_model_name": model_name,
                "url": connection["url"],
                "url_source": "endpoint OpenAI de la Workbench App",
                "state": "configurado",
                "protocol": "openai",
                "task": "generation",
                "task_family": "generation",
                "serving_engine": "openai-compatible",
                "runtime_backend": "workbench-app",
                "has_chat_template": True,
                "supports_streaming": True,
                "has_model_token": False,
                "api_key_env": (self.workbench_app_environment_name(connection_id)
                                if connection.get("token") else ""),
                **token_status,
            }]
        if connection["kind"] == "inference":
            try:
                payload = self._request(
                    f"{connection['url']}/api/v1alpha1/listEndpoints", connection["token"],
                    "POST", {"namespace": "serving-default"}, connection,
                )
            except RuntimeError as exc:
                if (connection.get("platform") == "onpremise"
                        and (connection.get("credential_type") == "knox_api_key"
                             or self._onpremise_version(connection) == "7.3.2_plus")
                        and "Credencial rechazada" in str(exc)):
                    raise RuntimeError(
                        f"{exc}. Si has pegado una Knox API key, comprueba que sea el valor completo y que "
                        "un administrador haya configurado cdp-preauth en el Knox del Data Lake y refrescado "
                        "las configuraciones obsoletas de Knox"
                    ) from exc
                raise
            endpoints = self._items(payload, "endpoints", "items")
            discovered = []
            for item in endpoints:
                external_id = str(item.get("name") or item.get("id"))
                detail: dict[str, Any] = {}
                try:
                    described = self._request(f"{connection['url']}/api/v1alpha1/describeEndpoint",
                        connection["token"], "POST",
                        {"namespace": item.get("namespace") or "serving-default", "name": external_id},
                        connection)
                    if isinstance(described, dict): detail = described
                except RuntimeError:
                    # listEndpoints already contains essential fields and must
                    # remain useful even when detail access is not permitted.
                    pass
                merged = {**item, **detail}
                profile = self._endpoint_profile(merged)
                api_standard = str(merged.get("api_standard") or merged.get("apiStandard") or "").lower()
                endpoint_url = str(merged.get("url") or "")
                task = str(merged.get("task") or profile["task_family"])
                chat_value = merged.get("has_chat_template", merged.get("hasChatTemplate"))
                has_chat_template = (bool(chat_value) if chat_value is not None else
                                     endpoint_url.rstrip("/").endswith("/v1") and "embed" not in task.lower())
                # CAII does not use the exact literal "openai" consistently
                # across versions. Text NIMs can also be identified by their /v1
                # base or chat template. OIP publishes /v2/infer.
                openai_protocol = (
                    "openai" in api_standard
                    or endpoint_url.rstrip("/").endswith("/v1")
                    or "/openai/v1" in endpoint_url.lower()
                    or has_chat_template
                    or ("generation" in task.lower() and "/v2/models/" not in endpoint_url.lower())
                )
                protocol = "openai" if openai_protocol else "open-inference"
                conditions = merged.get("conditions") if isinstance(merged.get("conditions"), list) else []
                discovered.append({"connection_id": connection_id, "source": "Cloudera AI Inference",
                    "external_id": external_id, "name": external_id,
                    "url": endpoint_url, "state": merged.get("state") or merged.get("status") or "desconocido",
                    "protocol": protocol, "api_standard": api_standard or "desconocido",
                    "model_name": merged.get("model_name") or merged.get("modelName") or external_id,
                    "task": task, "has_chat_template": has_chat_template,
                    "replica_count": merged.get("replica_count"), "conditions": conditions,
                    "url_source": "describeEndpoint" if detail.get("url") else "listEndpoints",
                    "has_model_token": f"{connection_id}:{external_id}" in self._read().get("model_tokens", {}),
                    "api_key_env": (self.environment_name(connection_id, external_id)
                                    if f"{connection_id}:{external_id}" in self._read().get("model_tokens", {})
                                    else self.connection_environment_name(connection_id)),
                    **profile, **self.model_token_status(connection_id, external_id)})
            return discovered
        if connection.get("workbench_mode") == "direct":
            model_type = str(connection.get("workbench_model_type") or "chat")
            input_type = str(connection.get("workbench_input_type") or "passage")
            external_id = f"direct-{connection_id}"
            model_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(connection.get("name") or external_id)).strip("-")
            is_embedding = model_type == "embedding"
            return [{
                "connection_id": connection_id,
                "source": "Cloudera AI Workbench",
                "external_id": external_id,
                "name": model_name or external_id,
                "model_name": model_name or external_id,
                "url": connection["url"],
                "url_source": "endpoint directo de Model Service",
                "state": "configurado",
                "protocol": "workbench",
                "workbench_mode": "direct",
                "task": "embedding" if is_embedding else "generation",
                "task_family": "embedding" if is_embedding else "generation",
                "serving_engine": "workbench",
                "runtime_backend": "workbench",
                "has_chat_template": not is_embedding,
                "requires_input_type": is_embedding,
                "embedding_input_types": ["query", "passage"] if is_embedding else [],
                "default_input_type": input_type if is_embedding else "",
                "has_model_token": False,
                "api_key_env": self.connection_environment_name(connection_id),
                **self.model_token_status(connection_id, external_id),
            }]
        projects = self._items(self._request(
            f"{connection['url']}/api/v2/projects?page_size=100", connection["token"],
            connection=connection,
        ), "projects", "items")
        discovered = []
        parsed_base = urllib.parse.urlparse(connection["url"])
        modelservice_host = (parsed_base.hostname if (parsed_base.hostname or "").startswith("modelservice.")
                             else f"modelservice.{parsed_base.hostname}")
        if parsed_base.port:
            modelservice_host = f"{modelservice_host}:{parsed_base.port}"
        for project in projects[:50]:
            project_id = str(project.get("id") or "")
            if not project_id: continue
            models = self._items(self._request(
                f"{connection['url']}/api/v2/projects/{project_id}/models?page_size=100",
                connection["token"], connection=connection,
            ), "models", "items")
            for item in models:
                external_id = str(item.get("id") or item.get("name"))
                access_key = str(item.get("access_key") or item.get("accessKey") or "")
                endpoint_url = (urllib.parse.urlunparse((parsed_base.scheme, modelservice_host, "/model", "",
                                urllib.parse.urlencode({"accessKey": access_key}), "")) if access_key else "")
                deployments = []
                try:
                    build_payload = self._request(
                        f"{connection['url']}/api/v2/projects/{project_id}/models/{external_id}/builds?page_size=100",
                        connection["token"], connection=connection)
                    builds = self._items(build_payload, "builds", "items")
                    for build in builds:
                        build_id = str(build.get("id") or "")
                        if not build_id:
                            continue
                        deployment_payload = self._request(
                            f"{connection['url']}/api/v2/projects/{project_id}/models/{external_id}/builds/{build_id}/deployments?page_size=100",
                            connection["token"], connection=connection)
                        deployments.extend(self._items(deployment_payload, "deployments", "items"))
                except RuntimeError:
                    deployments = []
                candidates = deployments or [item.get("latest_deployment") or item]
                for deployment in candidates:
                    if not isinstance(deployment, dict): continue
                    discovered.append({"connection_id": connection_id, "source": "Cloudera AI Workbench", "project": project.get("name") or project_id,
                        "external_id": external_id, "deployment_id": deployment.get("id"), "name": item.get("name") or external_id,
                        "url": deployment.get("endpoint_url") or deployment.get("url") or deployment.get("model_endpoint") or item.get("endpoint_url") or item.get("url") or endpoint_url,
                        "url_source": ("API de Cloudera" if deployment.get("endpoint_url") or deployment.get("url") or deployment.get("model_endpoint") or item.get("endpoint_url") or item.get("url")
                                       else "access key del modelo Workbench" if endpoint_url else "API de Cloudera"),
                        "state": deployment.get("status") or item.get("status") or "detectado",
                        "protocol": "workbench", "has_model_token": f"{connection_id}:{external_id}" in self._read().get("model_tokens", {}),
                        "api_key_env": (self.environment_name(connection_id, external_id)
                                        if f"{connection_id}:{external_id}" in self._read().get("model_tokens", {})
                                        else self.connection_environment_name(connection_id)),
                        **self.model_token_status(connection_id, external_id)})
        return discovered
