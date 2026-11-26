"""Streaming WebDAV staging and durable, narrowly scoped cleanup receipts."""

import sqlite3
import threading
import uuid
from contextlib import contextmanager

import httpx


class DavError(RuntimeError):
    pass


class CleanupJournal:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS objects (endpoint TEXT, name TEXT, "
                       "PRIMARY KEY(endpoint, name))")
            columns = {row[1] for row in db.execute("PRAGMA table_info(objects)")}
            if "deferred" not in columns:
                db.execute("ALTER TABLE objects ADD COLUMN deferred INTEGER NOT NULL DEFAULT 0")
        self._active = set()
        self._lock = threading.Lock()

    @contextmanager
    def connect(self):
        with sqlite3.connect(self.path, timeout=10) as db:
            yield db

    def add(self, endpoint, name):
        with self._lock, self.connect() as db:
            db.execute("INSERT OR IGNORE INTO objects(endpoint, name) VALUES (?, ?)",
                       (endpoint, name))
            self._active.add((endpoint, name))

    def release(self, endpoint, name):
        with self._lock:
            self._active.discard((endpoint, name))

    def remove(self, endpoint, name):
        with self.connect() as db:
            db.execute("DELETE FROM objects WHERE endpoint=? AND name=?", (endpoint, name))

    def defer(self, endpoint, name):
        with self.connect() as db:
            db.execute("UPDATE objects SET deferred=1 WHERE endpoint=? AND name=?",
                       (endpoint, name))

    def pending(self, include_deferred=True):
        with self._lock, self.connect() as db:
            query = "SELECT endpoint, name FROM objects"
            if not include_deferred:
                query += " WHERE deferred=0"
            return [row for row in db.execute(query)
                    if row not in self._active]


class WebDav:
    def __init__(self, endpoint, journal, client_factory=httpx.Client):
        self.endpoint = endpoint
        self.journal = journal
        self.client_factory = client_factory

    def client(self):
        return self.client_factory(
            auth=(self.endpoint.username, self.endpoint.password),
            timeout=httpx.Timeout(20, connect=8), follow_redirects=False, trust_env=False,
        )

    def url(self, name):
        if not name.startswith("stb-") or "/" in name or "\\" in name:
            raise ValueError("Not an application staging object")
        return self.endpoint.url.rstrip("/") + "/" + name

    def reserve(self):
        name = "stb-" + uuid.uuid4().hex
        self.journal.add(self.endpoint.url, name)
        return name

    def put(self, name, data, size):
        try:
            with self.client() as client:
                response = client.put(self.url(name), content=data,
                                      headers={"Content-Length": str(size)})
                if response.status_code not in {200, 201, 204}:
                    raise DavError(f"PUT HTTP {response.status_code}")
        except httpx.HTTPError as error:
            raise DavError(f"PUT {type(error).__name__}") from None

    def get(self, name, target, max_bytes, cancel):
        total = 0
        try:
            with self.client() as client, client.stream("GET", self.url(name)) as response:
                if response.status_code != 200:
                    raise DavError(f"GET HTTP {response.status_code}")
                with target.open("wb") as output:
                    for chunk in response.iter_bytes(65536):
                        if cancel.is_set():
                            raise DavError("cancelled")
                        total += len(chunk)
                        if total > max_bytes:
                            raise DavError("Download exceeds configured limit")
                        output.write(chunk)
        except httpx.HTTPError as error:
            raise DavError(f"GET {type(error).__name__}") from None
        return total

    def delete(self, name):
        try:
            with self.client() as client:
                response = client.delete(self.url(name))
                if response.status_code not in {200, 202, 204, 404, 410}:
                    return {"name": name, "deleted": False,
                            "error": f"DELETE HTTP {response.status_code}"}
                # 202 only promises processing; verify that the object is gone.
                if response.status_code == 202:
                    check = client.head(self.url(name))
                    if check.status_code not in {404, 410}:
                        return {"name": name, "deleted": False, "error": "DELETE pending"}
            self.journal.remove(self.endpoint.url, name)
            return {"name": name, "deleted": True}
        except httpx.HTTPError as error:
            return {"name": name, "deleted": False, "error": type(error).__name__}

    def finish(self, name):
        result = self.delete(name)
        self.journal.release(self.endpoint.url, name)
        return result
