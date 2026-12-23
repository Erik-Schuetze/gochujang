"""Idempotent HTTPS client for the ingestion protocol.

* TLS certificates are verified against the system trust store.
* Redirects are never followed.
* Proxy environment variables are ignored (``http.client`` is used directly,
  not ``urllib.request``).
* ``GOCHUJANG_PUBLISH_CONNECT_ADDR`` changes only the TCP destination; SNI, the
  HTTP ``Host`` header and certificate verification still use the URL host.
"""

from __future__ import annotations

import http.client
import json
import random
import socket
import ssl
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

from .. import __version__
from .canonical import GENERATION_RE, SHA256_RE, canonical_bytes
from .config import PublishSettings

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
STREAM_CHUNK = 64 * 1024
USER_AGENT = f"gochujang-publish/{__version__}"


class IngestError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None,
                 code: str | None = None, request_id: str | None = None,
                 retryable: bool = False, retry_after: float | None = None,
                 body: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id
        self.retryable = retryable
        self.retry_after = retry_after
        self.body = body

    def as_dict(self) -> dict[str, Any]:
        return {"error": str(self), "code": self.code, "status": self.status,
                "request_id": self.request_id, "retryable": self.retryable}


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class IngestClient:
    def __init__(self, settings: PublishSettings):
        self.settings = settings

    # ------------------------------------------------------------- transport
    def _url_path(self, relative: str) -> str:
        base = self.settings.base_path
        if not relative:
            return base or "/"
        return (base or "") + "/" + relative.lstrip("/")

    def _connection(self) -> http.client.HTTPConnection:
        parsed = urlsplit(self.settings.url)
        host = parsed.hostname or ""
        port = self.settings.port
        target = self.settings.connect_addr or (host, port)
        timeout = self.settings.timeout_s
        raw = socket.create_connection(target, timeout=timeout)
        if parsed.scheme == "https":
            context = ssl.create_default_context()
            try:
                # SNI and certificate hostname verification use the URL host,
                # even when the TCP connection goes to a direct ingress IP.
                raw = context.wrap_socket(raw, server_hostname=host)
            except Exception:
                raw.close()
                raise
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = raw  # pre-connected (and TLS-wrapped when https)
        return conn

    # --------------------------------------------------------------- request
    def _single_request(self, method: str, relative: str, *,
                        body: bytes | None = None,
                        body_path: Any = None,
                        content_length: int | None = None,
                        content_type: str | None = None,
                        extra_headers: dict[str, str] | None = None,
                        expect_json: bool = True) -> Any:
        try:
            conn = self._connection()
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise IngestError(
                f"transport error: {type(exc).__name__}: {exc}",
                retryable=True) from exc
        try:
            conn.putrequest(method, self._url_path(relative),
                            skip_accept_encoding=True)
            conn.putheader("Authorization", f"Bearer {self.settings.token or ''}")
            conn.putheader("Accept", "application/json")
            conn.putheader("Connection", "close")
            conn.putheader("User-Agent", USER_AGENT)
            if content_type:
                conn.putheader("Content-Type", content_type)
            if content_length is not None:
                conn.putheader("Content-Length", str(content_length))
            for key, value in (extra_headers or {}).items():
                conn.putheader(key, value)
            conn.endheaders()
            if body is not None:
                conn.send(body)
            elif body_path is not None:
                sent = 0
                with open(body_path, "rb") as handle:
                    while True:
                        chunk = handle.read(STREAM_CHUNK)
                        if not chunk:
                            break
                        conn.send(chunk)
                        sent += len(chunk)
                if content_length is not None and sent != content_length:
                    raise IngestError(
                        f"upload source changed size while sending: "
                        f"expected {content_length}, read {sent}",
                        retryable=False)
            response = conn.getresponse()
            status = response.status
            headers = {key.lower(): value for key, value in response.getheaders()}
            payload = response.read()
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise IngestError(
                f"transport error: {type(exc).__name__}: {exc}",
                retryable=True) from exc
        finally:
            try:
                conn.close()
            except OSError:
                pass

        if 300 <= status < 400:
            raise IngestError(
                f"redirect not followed ({status})",
                status=status, code="redirect_not_allowed", retryable=False)
        if status >= 400:
            parsed_body: Any = None
            code = None
            message = f"ingest request failed with HTTP {status}"
            request_id = headers.get("x-request-id")
            if payload:
                try:
                    parsed_body = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    parsed_body = None
            if isinstance(parsed_body, dict):
                error = parsed_body.get("error")
                if isinstance(error, str):
                    code = error
                    message = str(parsed_body.get("message") or error)
                elif isinstance(error, dict):
                    code = error.get("code")
                    message = str(error.get("message") or message)
                request_id = (parsed_body.get("request_id") or request_id)
                if not code:
                    code = parsed_body.get("code")
            raise IngestError(
                message, status=status, code=code, request_id=request_id,
                retryable=status in RETRYABLE_STATUS,
                retry_after=_retry_after(headers.get("retry-after")),
                body=parsed_body)

        if not expect_json:
            return payload
        if not payload:
            return {}
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise IngestError("ingest response was not valid JSON",
                              status=status, code="invalid_response",
                              retryable=False) from exc

    def request(self, method: str, relative: str, **kwargs: Any) -> Any:
        attempts = max(1, int(self.settings.attempts))
        last: IngestError | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._single_request(method, relative, **kwargs)
            except IngestError as exc:
                last = exc
                if not exc.retryable or attempt >= attempts:
                    raise
                delay = min(300.0, float(2 ** (attempt - 1)))
                delay *= random.uniform(0.5, 1.5)
                if exc.retry_after is not None:
                    delay = max(delay, min(exc.retry_after, 300.0))
                time.sleep(delay)
        assert last is not None
        raise last

    # ------------------------------------------------------------- protocol
    def begin(self, manifest: dict[str, Any]) -> dict[str, Any]:
        result = self.request("POST", "/generations",
                              body=canonical_bytes(manifest),
                              content_length=len(canonical_bytes(manifest)),
                              content_type="application/json")
        return result if isinstance(result, dict) else {}

    def get_generation(self, generation_id: str) -> dict[str, Any] | None:
        if not GENERATION_RE.fullmatch(generation_id):
            raise IngestError("invalid generation id", code="invalid_generation_id")
        try:
            result = self.request("GET", f"/generations/{generation_id}")
        except IngestError as exc:
            if exc.status == 404:
                return None
            raise
        return result if isinstance(result, dict) else {}

    def upload_artifact(self, sha256: str, path: Any, size: int) -> dict[str, Any]:
        if not SHA256_RE.fullmatch(sha256):
            raise IngestError("invalid artifact hash", code="invalid_artifact_hash")
        result = self.request(
            "PUT", f"/artifacts/{sha256}", body_path=path,
            content_length=int(size), content_type="application/octet-stream",
            extra_headers={"X-Gochujang-Size": str(int(size))})
        return result if isinstance(result, dict) else {}

    def upload_snapshot(self, generation_id: str, path: Any,
                        size: int) -> dict[str, Any]:
        result = self.request(
            "PUT", f"/generations/{generation_id}/snapshot", body_path=path,
            content_length=int(size), content_type="application/octet-stream")
        return result if isinstance(result, dict) else {}

    def upload_status(self, generation_id: str, path: Any,
                      size: int) -> dict[str, Any]:
        result = self.request(
            "PUT", f"/generations/{generation_id}/status", body_path=path,
            content_length=int(size), content_type="application/json")
        return result if isinstance(result, dict) else {}

    def commit(self, generation_id: str) -> dict[str, Any]:
        if not GENERATION_RE.fullmatch(generation_id):
            raise IngestError("invalid generation id", code="invalid_generation_id")
        result = self.request("POST", f"/generations/{generation_id}/commit",
                              body=b"", content_length=0)
        return result if isinstance(result, dict) else {}

    def remote_status(self) -> dict[str, Any]:
        result = self.request("GET", "/status")
        return result if isinstance(result, dict) else {}

    def health(self) -> dict[str, Any]:
        result = self.request("GET", "/health")
        return result if isinstance(result, dict) else {}
