"""Usage plugin: requests, tokens and time per client over a time span.

Two sources:
* log  - read-only: Ollama's request log (journal). Gives client IP, path, status and
         duration, no tokens or model. Always safe, changes nothing.
* proxy - optional metering proxy (LAI_PROXY_ENABLED=1) on its own port. Clients that
         point at it are counted with model and tokens. Off by default; clients are
         moved one at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import shlex
import sqlite3
import time
from collections import deque

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..context import Context, Hours, User, ctx, current_user, web_client
from ..db import SET_SETTING
from . import Plugin

GIN_RE = re.compile(
    r"\[GIN\]\s+(\d{4}/\d{2}/\d{2})\s+-\s+(\d{2}:\d{2}:\d{2})\s+\|\s+(\d{3})\s+\|\s+([\d.µnmsh]+)\s+\|\s+([\w.:\[\]%-]+)\s+\|\s+(\w+)\s+\"([^\"]+)\""
)
NOISE_PATHS = {"/api/ps", "/api/tags", "/api/version", "/", "/api/show", "/v1/models"}
DUR_RE = re.compile(r"([\d.]+)(h|ms|µs|us|ns|m|s)")
_UNIT_MS = {"h": 3600000, "m": 60000, "s": 1000, "ms": 1, "µs": 0.001, "us": 0.001, "ns": 0.000001}

log = logging.getLogger("lokaleai.usage")


def parse_duration_ms(text: str) -> float:
    return round(sum(float(v) * _UNIT_MS[u] for v, u in DUR_RE.findall(text)), 3)


def _local_time(text: str, after: float) -> float:
    """A local time from the log, which has no time zone. When the clock goes back, one hour comes twice: the log is
    in order, so it is the first one that is not before `after` (the line before it)."""
    wall = time.strptime(text, "%Y/%m/%d %H:%M:%S")
    both = {time.mktime((*wall[:8], dst)) for dst in (0, 1)}
    fits = sorted(t for t in both if time.localtime(t)[:6] == wall[:6])
    if not fits:  # an hour that does not exist (the clock went forward)
        return time.mktime((*wall[:8], -1))
    return next((t for t in fits if t >= after - 5), fits[-1])


def parse_gin(line: str, after: float = 0) -> dict | None:
    m = GIN_RE.search(line)
    if not m:
        return None
    date, clock, status, dur, ip, method, path = m.groups()
    ts = _local_time(f"{date} {clock}", after)
    return {"ts": ts, "status": int(status), "duration_ms": parse_duration_ms(dur), "ip": ip, "method": method, "path": path}


def client_name(clients: dict, ip: str, header: str | None = None) -> str:
    """Name from the configured client list. X-Client-Name is only used when it is one of those names,
    so a client cannot invent new ones. It is a label, not proof: a client can still use another configured name."""
    names = clients or {}
    if header:
        h = "".join(ch for ch in header if ch.isprintable()).strip()[:64]
        if h and h in set(names.values()):
            return h
    return names.get(ip) or ip


_TOK_RE = {
    k: re.compile(rf'"{k}"\s*:\s*(\d+)') for k in ("prompt_eval_count", "eval_count", "prompt_tokens", "completion_tokens")
}


def extract_tokens(tail: str) -> tuple[int | None, int | None]:
    """Find token counts in the last JSON object(s) of an Ollama or OpenAI-style response.

    A long non-streamed answer may arrive as one JSON object whose start is no longer in the tail:
    then the counters are picked out of the text directly (they come last in the object)."""
    got = _extract_tokens_json(tail)
    if got != (None, None):
        return got

    def last(key: str) -> int | None:
        hits = _TOK_RE[key].findall(tail)
        return int(hits[-1]) if hits else None

    if last("eval_count") is not None or last("prompt_eval_count") is not None:
        return last("prompt_eval_count"), last("eval_count")
    return last("prompt_tokens"), last("completion_tokens")


def _extract_tokens_json(tail: str) -> tuple[int | None, int | None]:
    for line in reversed(tail.strip().splitlines()):
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if "eval_count" in obj or "prompt_eval_count" in obj:
            return obj.get("prompt_eval_count"), obj.get("eval_count")
        usage = obj.get("usage")
        if isinstance(usage, dict):
            return usage.get("prompt_tokens"), usage.get("completion_tokens")
    return None, None


FIELDS = ("ts", "client", "source", "model", "endpoint", "status", "duration_ms", "prompt_tokens", "completion_tokens")


LOG_TIMEOUT_S = 20
LOG_ROWS = 20000  # per round
LOG_WINDOW_S = 7 * 86400  # after a longer stop, older lines are left alone
PROXY_ENDED = 20000  # requests of the proxy that are remembered; older ones are looked up in the database


def remember_proxied(c: Context, endpoint: str, ended: float) -> None:
    """Remember a request of the proxy, so the log reader does not take its line for an app on this machine."""
    c.state.setdefault("proxy_ended", deque(maxlen=PROXY_ENDED)).append((endpoint, ended))


def _was_proxied(proxied: dict[str, list[float]], ev: dict) -> bool:
    """Whether this line in Ollama's log is a request of the proxy (same endpoint, ended at the same moment; the log
    has whole seconds). Each one counts once, so an app that calls Ollama itself at that moment is still counted."""
    ends = proxied.get(ev["path"].split("?", 1)[0]) or []
    near = min(ends, key=lambda t: abs(t - ev["ts"] - 0.5), default=None)
    if near is None or abs(near - ev["ts"] - 0.5) > 2:
        return False
    ends.remove(near)
    return True


def record_many(c: Context, rows: list[dict], log_read_to: tuple[float, list[str]] | None = None) -> None:
    """Store requests in one transaction (one disk write for a whole round of log lines), together with how far the
    log was read (the moment, and the lines of that second): when the app stops in between, no line is counted twice."""
    if not rows and log_read_to is None:
        return
    with c.db.transaction() as tx:
        tx.executemany(
            f"INSERT INTO requests({','.join(FIELDS)}) VALUES({','.join('?' * len(FIELDS))})",
            [tuple(row.get(f) for f in FIELDS) for row in rows],
        )
        if log_read_to is not None:
            for key, value in zip(("usage.log_since", "usage.log_last"), log_read_to, strict=True):
                tx.execute(SET_SETTING, (key, json.dumps(value)))


def record(c: Context, **row) -> None:
    record_many(c, [row])


# Not passed on. A browser sends the cookies of this address along, whatever the port: those are not for Ollama.
HOP_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "keep-alive", "x-client-name", "x-lai-proxy-key",
               "cookie", "set-cookie"}  # fmt: skip
# What metered clients may use when management is not allowed: an allow-list, so a new or oddly spelled
# Ollama endpoint is refused rather than passed on.
CLIENT_PATHS = ("api/generate", "api/chat", "api/embed", "api/embeddings", "api/tags", "api/show", "api/ps",
                "api/version", "v1")  # fmt: skip
# Ollama endpoints that change what is on disk: refused through the proxy unless LAI_PROXY_ALLOW_MANAGE=1.
MANAGE_PATHS = ("api/pull", "api/push", "api/create", "api/copy", "api/delete", "api/blobs")
NO_TRACK = ("api/pull", "api/push", "api/create", "api/blobs")
TAIL_BYTES = 256 * 1024
BODY_PEEK = 1024 * 1024  # bodies up to this size are read to find the model; larger ones are streamed


def _norm_path(path: str) -> str:
    """Collapse "//", "." and ".." so "api//pull" or "x/../api/pull" cannot slip past the prefix checks."""
    parts: list[str] = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


def _is(path: str, prefixes: tuple[str, ...]) -> bool:
    p = _norm_path(path).lower()
    return any(p == x or p.startswith(x + "/") for x in prefixes)


MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"\\]{1,200})"')
SNIFF = 64 * 1024
CLIENT_GONE = 499  # the client hung up before the end (the number nginx uses)


class _Sniffer:
    """Passes a large body on while it arrives, and keeps its start and end: that is where clients put the model name.
    (A quote inside a text is escaped in JSON, so words in a prompt never look like the field.)"""

    def __init__(self, request: Request):
        self.request, self.head, self.tail = request, bytearray(), bytearray()

    async def __aiter__(self):
        async for chunk in self.request.stream():
            if len(self.head) < SNIFF:
                self.head += chunk[: SNIFF - len(self.head)]
            self.tail += chunk[-SNIFF:]
            del self.tail[:-SNIFF]
            yield chunk

    def model(self) -> str | None:
        hit = MODEL_RE.search(self.head)
        hits = [hit] if hit else list(MODEL_RE.finditer(self.tail))
        return hits[-1][1].decode(errors="replace") if hits else None


def full_name(model) -> str | None:
    """The model name with its tag, as Ollama lists it."""
    if not isinstance(model, str) or not model or len(model) > 200:
        return None
    return model if ":" in model.rsplit("/", 1)[-1] else model + ":latest"


def build_proxy(c: Context, plugin: UsagePlugin) -> FastAPI:
    """ASGI app that forwards everything to Ollama and records usage."""
    proxy = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    counting: set[asyncio.Task] = set()
    upstream = web_client(base_url=c.settings.ollama_url, timeout=httpx.Timeout(None, connect=10))

    @proxy.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
    async def forward(path: str, request: Request):
        key = c.settings.proxy_key
        if key:
            auth = request.headers.get("authorization", "")
            given = request.headers.get("x-lai-proxy-key") or (auth[7:] if auth.lower().startswith("bearer ") else "")
            # Headers are read as latin-1. Letters outside ASCII come in as UTF-8 (curl) or as latin-1 (a browser, Python).
            if not any(secrets.compare_digest(given.encode(enc), key.encode()) for enc in ("latin-1", "utf-8")):
                return JSONResponse({"error": "HomeNeuron metering proxy: key required"}, status_code=401)
        # The path is already percent-decoded once; a "%" left over (e.g. api%252Fpull) would be decoded again
        # upstream and could reach another endpoint than the one checked here.
        if "%" in path or "\\" in path:
            return JSONResponse({"error": "refused by HomeNeuron metering proxy (encoded path)"}, status_code=400)
        path = _norm_path(path)  # forward exactly the path that was checked
        if not c.settings.proxy_allow_manage and (_is(path, MANAGE_PATHS) or not (path == "" or _is(path, CLIENT_PATHS))):
            return JSONResponse({"error": "refused by HomeNeuron metering proxy (LAI_PROXY_ALLOW_MANAGE=0)"}, status_code=403)
        try:
            size = max(int(request.headers.get("content-length") or 0), 0)
        except ValueError:
            return JSONResponse({"error": "bad Content-Length"}, status_code=400)
        model = sniff = None
        if size and size > BODY_PEEK or _is(path, ("api/blobs",)):
            content = sniff = _Sniffer(request)  # large uploads pass through without being held in memory
        else:
            content = await request.body()
            if content[:1] == b"{":
                try:
                    model = json.loads(content).get("model")
                except (ValueError, AttributeError):
                    pass
        # Ask Ollama for an uncompressed answer: the bytes are passed on as they are and the tail is parsed.
        drop = HOP_HEADERS | {"accept-encoding"} | ({"authorization"} if key else set())
        headers = {k: v for k, v in request.headers.items() if k.lower() not in drop} | {"accept-encoding": "identity"}
        ip = request.client.host if request.client else "?"
        name = client_name(plugin.config(c).get("clients") or {}, ip, request.headers.get("x-client-name"))
        start = time.time()
        req = upstream.build_request(request.method, "/" + path, params=request.query_params, headers=headers, content=content)
        track = request.method == "POST" and not _is(path, NO_TRACK)

        async def count(status: int, tokens: tuple[int | None, int | None] = (None, None)) -> None:
            ended = time.time()
            if not track:
                remember_proxied(c, "/" + path, ended)  # not counted, but Ollama logs it
                return
            row = {
                "ts": start,
                "client": name,
                "source": "proxy",
                "model": full_name(sniff.model() if sniff else model),
                "endpoint": "/" + path,
                "status": status,
                "duration_ms": round((ended - start) * 1000, 1),
                "prompt_tokens": tokens[0],
                "completion_tokens": tokens[1],
            }
            try:
                await asyncio.to_thread(record_many, c, [row])
            except sqlite3.Error as exc:
                log.warning("request not counted: %s", exc)
            else:
                remember_proxied(c, "/" + path, ended)

        send = asyncio.create_task(upstream.send(req, stream=True))
        try:
            # Ollama only answers when the first word is there. A client that gives up before that: stop the work too.
            while not (await asyncio.wait({send}, timeout=1))[0]:
                if sniff is None and await request.is_disconnected():
                    await count(CLIENT_GONE)
                    return Response(status_code=CLIENT_GONE)
            res = send.result()
        except httpx.HTTPError as exc:
            await count(502)
            return JSONResponse({"error": f"Ollama not reachable ({type(exc).__name__})"}, status_code=502)
        finally:
            send.cancel()
        tail = bytearray()

        async def stream():
            status = CLIENT_GONE  # until the whole answer went through
            try:
                async for chunk in res.aiter_raw():
                    if track:
                        tail.extend(chunk)
                        if len(tail) > TAIL_BYTES:
                            del tail[: len(tail) - TAIL_BYTES]
                    yield chunk
                status = res.status_code
            except httpx.HTTPError:
                status = 502
                raise
            finally:
                # As a task of its own: when the client hangs up, this generator is cancelled at its next await.
                counted = asyncio.create_task(count(status, extract_tokens(bytes(tail).decode(errors="replace"))))
                counting.add(counted)
                counted.add_done_callback(counting.discard)
                await res.aclose()
                await asyncio.shield(counted)

        out_headers = {k: v for k, v in res.headers.items() if k.lower() not in HOP_HEADERS}
        if request.method == "HEAD":
            await res.aclose()
            return Response(status_code=res.status_code, headers=out_headers)
        return StreamingResponse(stream(), status_code=res.status_code, headers=out_headers)

    proxy.state.upstream = upstream
    return proxy


class UsagePlugin(Plugin):
    id = "usage"
    version = "0.1.0"
    order = 40
    interval = 30
    name = {"en": "Usage", "nl": "Gebruik"}
    description = {
        "en": "Requests, tokens and time per client over a chosen period.",
        "nl": "Requests, tokens en tijd per client over een gekozen periode.",
    }
    settings_schema = [
        {
            "key": "clients",
            "type": "json",
            "shape": "map",
            "default": {},
            "label": {
                "en": 'Client names per IP: {"10.0.0.5": "HomeCloud-X"}',
                "nl": 'Clientnamen per IP: {"10.0.0.5": "HomeCloud-X"}',
            },
        },
        {
            "key": "read_log",
            "type": "bool",
            "default": True,
            "label": {"en": "Read Ollama's request log (read-only)", "nl": "Ollama-requestlog lezen (alleen lezen)"},
        },
    ]
    i18n = {
        "en": {
            "per_client": "Per client",
            "client": "Client",
            "requests": "Requests",
            "tokens_in": "Tokens in",
            "tokens_out": "Tokens out",
            "avg_time": "Avg. time",
            "gpu_time": "Total time",
            "models": "Models",
            "chart_req": "Requests per client",
            "chart_tok": "Tokens per client",
            "proxy_off": "Metering proxy is off: tokens and models are only counted for clients that use the proxy.",
            "proxy_off_short": "metering proxy off",
            "proxy_on": "Metering proxy listens on port",
            "proxy_error": (
                "The metering proxy is switched on but does not run: port {port} is used by another program. "
                "Choose another one with LAI_PROXY_PORT in /etc/lokale-ai.env and restart HomeNeuron."
            ),
            "proxy_error_listen": (
                "The metering proxy is switched on but does not run: it cannot listen on the address in LAI_PROXY_HOST "
                "(port {port}). Check it in /etc/lokale-ai.env and restart HomeNeuron."
            ),
            "source": "Source",
            "src_log": "log",
            "src_proxy": "proxy",
            "clients": "Clients",
        },
        "nl": {
            "per_client": "Per client",
            "client": "Client",
            "requests": "Requests",
            "tokens_in": "Tokens in",
            "tokens_out": "Tokens uit",
            "avg_time": "Gem. tijd",
            "gpu_time": "Totale tijd",
            "models": "Modellen",
            "chart_req": "Requests per client",
            "chart_tok": "Tokens per client",
            "proxy_off": "Meetproxy staat uit: tokens en modellen worden alleen geteld voor clients die de proxy gebruiken.",
            "proxy_off_short": "meetproxy uit",
            "proxy_on": "Meetproxy luistert op poort",
            "proxy_error": (
                "De meetproxy staat aan maar draait niet: poort {port} is in gebruik door een ander programma. "
                "Kies een andere met LAI_PROXY_PORT in /etc/lokale-ai.env en herstart HomeNeuron."
            ),
            "proxy_error_listen": (
                "De meetproxy staat aan maar draait niet: hij kan niet luisteren op het adres in LAI_PROXY_HOST "
                "(poort {port}). Kijk het na in /etc/lokale-ai.env en herstart HomeNeuron."
            ),
            "source": "Bron",
            "src_log": "log",
            "src_proxy": "proxy",
            "clients": "Clients",
        },
    }

    async def collect(self, c: Context) -> None:
        cfg = self.config(c)
        if not cfg.get("read_log"):
            return
        stored = c.db.get_setting("usage.log_since")
        now = time.time()
        since = now - 3600 if stored is None else max(stored, now - LOG_WINDOW_S)
        proxied = await asyncio.to_thread(self._proxied, c, since) if c.settings.proxy_enabled else None
        try:
            proc = await asyncio.create_subprocess_exec(
                *shlex.split(c.settings.ollama_log_cmd),
                "--since",
                f"@{int(since)}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=1024 * 1024,
            )
        except (OSError, ValueError):
            return
        # After a restart: the lines of the last second that was read, which the log gives again.
        last_lines = c.db.get_setting("usage.log_last") or []
        seen = set(c.state.get("usage_seen") or last_lines)
        new_seen: deque[tuple[float, str]] = deque(maxlen=2000)
        newest, rows, answered = since, [], False

        async def read() -> None:
            nonlocal newest, answered
            while len(rows) < LOG_ROWS:
                try:
                    raw = await proc.stdout.readline()
                except ValueError:  # one line longer than the limit
                    continue
                if not raw:
                    return
                answered = True
                line = raw.decode(errors="replace")
                ev = parse_gin(line, newest)
                if not ev or ev["ts"] < int(since):
                    continue
                if proxied is not None and ev["ts"] > now - 3:
                    return  # the proxy may still be writing this one down: next round
                key = line.strip()
                new_seen.append((ev["ts"], key))
                newest = max(newest, ev["ts"])
                if key in seen or ev["path"] in NOISE_PATHS or ev["method"] in {"HEAD", "OPTIONS"}:
                    continue
                if proxied is not None and ev["ip"] in {"127.0.0.1", "::1"} and _was_proxied(proxied, ev):
                    continue
                rows.append(
                    {
                        "ts": ev["ts"],
                        "client": client_name(cfg.get("clients") or {}, ev["ip"]),
                        "source": "log",
                        "endpoint": ev["path"],
                        "status": ev["status"],
                        "duration_ms": ev["duration_ms"],
                    }
                )

        # A slow or very long log: keep what was read, stop the command, and go on from there next time.
        try:
            await asyncio.wait_for(read(), LOG_TIMEOUT_S)
        except TimeoutError:
            log.warning("reading Ollama's log took longer than %s s: going on in the next round", LOG_TIMEOUT_S)
            if not answered:  # not one line: ask for a shorter period next time, or it would never get further
                newest = since + (now - since) / 2
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()
        last = [key for ts, key in new_seen if ts == newest]
        read_to = (newest, last) if (newest, last) != (stored, last_lines) else None
        await asyncio.to_thread(record_many, c, rows, read_to)
        c.state["usage_seen"] = [key for _, key in new_seen]

    @staticmethod
    def _proxied(c: Context, since: float) -> dict[str, list[float]]:
        """{endpoint: [moment it ended]} of the requests that came through the proxy since then. They are in memory;
        the database has those from before the app started, or from before the oldest one when memory is full."""
        since -= 3
        recent = list(c.state.get("proxy_ended") or [])
        known_from = recent[0][1] if len(recent) >= PROXY_ENDED else c.started
        out: dict[str, list[float]] = {}
        for endpoint, ended in recent:
            if ended >= since:
                out.setdefault(endpoint, []).append(ended)
        if since < known_from:
            for r in c.db.report(
                "SELECT endpoint, ts + COALESCE(duration_ms,0)/1000 AS ended FROM requests "
                "WHERE source='proxy' AND ts>? AND ts<?",
                (since - 86400, known_from),
            ):
                # The stored duration is rounded: the oldest one in memory may seem to have ended just before itself.
                if since <= r["ended"] < known_from - 0.001:
                    out.setdefault(r["endpoint"], []).append(r["ended"])
        return out

    def router(self) -> APIRouter:
        r = APIRouter(tags=["usage"])

        @r.get("/summary")
        def summary(hours: Hours = 24, _: User = Depends(current_user), c: Context = Depends(ctx)):
            since = time.time() - hours * 3600
            # "+" keeps SQLite from walking over every stored request in client order: a short period goes by time.
            by = "+client" if hours <= 48 else "client"
            rows = c.db.report(
                "SELECT client, COUNT(*) AS requests, SUM(prompt_tokens) AS tin, SUM(completion_tokens) AS tout, "
                "AVG(duration_ms) AS avg_ms, SUM(duration_ms) AS total_ms, GROUP_CONCAT(DISTINCT model) AS models, "
                f"GROUP_CONCAT(DISTINCT source) AS sources FROM requests WHERE ts>? GROUP BY {by} ORDER BY requests DESC",
                (since,),
            )
            return {
                "proxy": {
                    "enabled": c.settings.proxy_enabled and not c.state.get("proxy_error"),
                    "port": c.settings.proxy_port,
                    "error": c.state.get("proxy_error"),
                },
                "clients": [
                    {
                        "client": x["client"],
                        "requests": x["requests"],
                        "tokens_in": x["tin"],  # None = not measured (requests from the log)
                        "tokens_out": x["tout"],
                        "avg_ms": round(x["avg_ms"] or 0, 1),
                        "total_ms": round(x["total_ms"] or 0, 1),
                        "models": [m for m in (x["models"] or "").split(",") if m],
                        "sources": (x["sources"] or "").split(","),
                    }
                    for x in rows
                ],
            }

        @r.get("/timeline")
        def timeline(hours: Hours = 24, buckets: int = 48, _: User = Depends(current_user), c: Context = Depends(ctx)):
            now = time.time()
            since = now - hours * 3600
            step = max(hours * 3600 / max(min(buckets, 500), 1), 60)
            by = "+client" if hours <= 48 else "client"
            rows = c.db.report(
                "SELECT client, CAST((ts-?)/? AS INTEGER) AS b, COUNT(*) AS n, "
                "SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)) AS tok "
                f"FROM requests WHERE ts>? GROUP BY {by},b ORDER BY b",
                (since, step, since),
            )
            req: dict[str, list] = {}
            tok: dict[str, list] = {}
            for x in rows:
                t = since + x["b"] * step
                req.setdefault(x["client"], []).append([t, x["n"], x["n"]])
                tok.setdefault(x["client"], []).append([t, x["tok"], x["tok"]])
            return {"requests": req, "tokens": tok, "step": step}

        return r
