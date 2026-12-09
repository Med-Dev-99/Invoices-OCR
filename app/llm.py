"""Small Ollama client: a streaming chat that can be cancelled, plus model listing and download."""
import http.client
import json
import socket
import threading
import time
from urllib.parse import urlsplit


class ModelServerDown(Exception):
    """The server could not be reached: try again later, the task is not at fault."""


class ModelMissing(Exception):
    """The model is not downloaded on the server."""


class ModelError(Exception):
    """The server answered with an error, or stopped answering mid-way."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class Cancelled(Exception):
    pass


class Call:
    """One request in flight. abort() closes its socket from another thread."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self._connection = None
        self._lock = threading.Lock()

    def attach(self, connection) -> None:
        with self._lock:
            self._connection = connection
            if self.cancelled.is_set():
                self._close()

    def abort(self) -> None:
        self.cancelled.set()
        with self._lock:
            self._close()

    def _close(self) -> None:
        sock = getattr(self._connection, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Ollama:
    def __init__(self, url: str, read_timeout: float) -> None:
        parts = urlsplit(url)
        self.host, self.port = parts.hostname, parts.port or 80
        self.read_timeout = read_timeout

    def _open(self, method: str, path: str, body=None, timeout: float = 10):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request(method, path, None if body is None else json.dumps(body).encode(),
                               {"Content-Type": "application/json"})
        except OSError as error:
            connection.close()
            raise ModelServerDown(f"{self.host}:{self.port}: {error}") from error
        return connection

    def _get(self, path: str, timeout: float = 5) -> dict:
        connection = self._open("GET", path, timeout=timeout)
        try:
            response = connection.getresponse()
            data = response.read()
        except OSError as error:
            raise ModelServerDown(str(error)) from error
        finally:
            connection.close()
        if response.status != 200:
            raise ModelError(f"{path}: HTTP {response.status}")
        return json.loads(data)

    def version(self) -> str:
        return self._get("/api/version").get("version", "?")

    def models(self) -> set:
        names = set()
        for model in self._get("/api/tags").get("models", []):
            names.add(model["name"])
            names.add(model["name"].removesuffix(":latest"))
        return names

    def loaded(self) -> list:
        return [{"name": model["name"], "size": model.get("size"), "expires_at": model.get("expires_at")}
                for model in self._get("/api/ps").get("models", [])]

    def pull(self, model: str, on_progress) -> None:
        connection = self._open("POST", "/api/pull", {"model": model, "stream": True}, timeout=600)
        try:
            response = connection.getresponse()
            if response.status != 200:
                raise ModelError(f"Download failed: HTTP {response.status} {response.read()[:200]!r}")
            for line in response:
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise ModelError(chunk["error"])
                if chunk.get("total"):
                    on_progress(chunk.get("completed", 0) / chunk["total"])
        except OSError as error:
            raise ModelError(f"Download interrupted: {error}") from error
        finally:
            connection.close()

    def chat(self, body: dict, call: Call, on_progress) -> dict:
        """Stream an answer, reporting the number of tokens written about once a second."""
        connection = self._open("POST", "/api/chat", {**body, "stream": True}, timeout=self.read_timeout)
        call.attach(connection)
        content, tokens, last, final = [], 0, 0.0, None
        try:
            response = connection.getresponse()
            if response.status == 404:
                raise ModelMissing(response.read().decode(errors="replace")[:300])
            if response.status != 200:
                raise ModelError(f"HTTP {response.status}: {response.read().decode(errors='replace')[:300]}")
            for line in response:
                if call.cancelled.is_set():
                    raise Cancelled()
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise ModelError(chunk["error"])
                piece = (chunk.get("message") or {}).get("content", "")
                if piece:
                    content.append(piece)
                    tokens += 1
                now = time.monotonic()
                if now - last >= 1:
                    on_progress(tokens)
                    last = now
                if chunk.get("done"):
                    final = chunk
                    break
        except (OSError, http.client.HTTPException, ValueError) as error:
            if call.cancelled.is_set():
                raise Cancelled() from error
            if isinstance(error, TimeoutError):
                raise ModelError(f"No answer from the model for {self.read_timeout:.0f} s",
                                 retryable=False) from error
            raise ModelError(f"Lost the connection to the model server: {error}") from error
        finally:
            connection.close()
        if call.cancelled.is_set():
            raise Cancelled()
        if final is None:
            raise ModelError("The model server ended the answer early")
        final["content"] = "".join(content)
        return final
