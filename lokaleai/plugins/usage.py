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
import json
import logging
import re
import secrets
import shlex
import sqlite3
import time

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..context import Context, Hours, User, ctx, current_user
from . import Plugin

GIN_RE = re.compile(
    r"\[GIN\]\s+(\d{4}/\d{2}/\d{2})\s+-\s+(\d{2}:\d{2}:\d{2})\s+\|\s+(\d{3})\s+\|\s+([\d.µnmsh]+)\s+\|\s+([\w.:\[\]%-]+)\s+\|\s+(\w+)\s+\"([^\"]+)\""
)
NOISE_PATHS = {"/api/ps", "/api/tags", "/api/version", "/", "/api/show"}
DUR_RE = re.compile(r"([\d.]+)(h|ms|µs|us|ns|m|s)")
_UNIT_MS = {"h": 3600000, "m": 60000, "s": 1000, "ms": 1, "µs": 0.001, "us": 0.001, "ns": 0.000001}

log = logging.getLogger("lokaleai.usage")


def parse_duration_ms(text: str) -> float:
    return round(sum(float(v) * _UNIT_MS[u] for v, u in DUR_RE.findall(text)), 3)


def parse_gin(line: str) -> dict | None:
    m = GIN_RE.search(line)
    if not m:
        return None
    date, clock, status, dur, ip, method, path = m.groups()
    ts = time.mktime(time.strptime(f"{date} {clock}", "%Y/%m/%d %H:%M:%S"))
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


def record_many(c: Context, rows: list[dict]) -> None:
    """Store requests in one transaction (one disk write for a whole round of log lines)."""
    if rows:
        c.db.executemany(
            f"INSERT INTO requests({','.join(FIELDS)}) VALUES({','.join('?' * len(FIELDS))})",
            [tuple(row.get(f) for f in FIELDS) for row in rows],
        )


def record(c: Context, **row) -> None:
    record_many(c, [row])


HOP_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "keep-alive", "x-client-name", "x-lai-proxy-key"}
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


def build_proxy(c: Context, plugin: UsagePlugin) -> FastAPI:
    """ASGI app that forwards everything to Ollama and records usage."""
    proxy = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    upstream = httpx.AsyncClient(base_url=c.settings.ollama_url, timeout=httpx.Timeout(None, connect=10))

    @proxy.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
    async def forward(path: str, request: Request):
        key = c.settings.proxy_key
        if key:
            auth = request.headers.get("authorization", "")
            given = request.headers.get("x-lai-proxy-key") or (auth[7:] if auth.lower().startswith("bearer ") else "")
            if not secrets.compare_digest(given.encode(), key.encode()):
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
        model = None
        if size and size > BODY_PEEK or _is(path, ("api/blobs",)):
            content = request.stream()  # large uploads pass through without being held in memory
        else:
            content = await request.body()
            if content[:1] == b"{":
                try:
                    model = json.loads(content).get("model")
                except (ValueError, AttributeError):
                    pass
        if not isinstance(model, str) or len(model) > 200:
            model = None
        if model and ":" not in model.rsplit("/", 1)[-1]:
            model += ":latest"
        # Ask Ollama for an uncompressed answer: the bytes are passed on as they are and the tail is parsed.
        drop = HOP_HEADERS | {"accept-encoding"} | ({"authorization"} if key else set())
        headers = {k: v for k, v in request.headers.items() if k.lower() not in drop}
        ip = request.client.host if request.client else "?"
        name = client_name(plugin.config(c).get("clients") or {}, ip, request.headers.get("x-client-name"))
        start = time.time()
        req = upstream.build_request(request.method, "/" + path, params=request.query_params, headers=headers, content=content)
        try:
            res = await upstream.send(req, stream=True)
        except httpx.HTTPError as exc:
            return JSONResponse({"error": f"Ollama not reachable ({type(exc).__name__})"}, status_code=502)
        tail = bytearray()
        track = request.method == "POST" and not _is(path, NO_TRACK)

        async def stream():
            try:
                async for chunk in res.aiter_raw():
                    if track:
                        tail.extend(chunk)
                        if len(tail) > TAIL_BYTES:
                            del tail[: len(tail) - TAIL_BYTES]
                    yield chunk
            finally:
                await res.aclose()
                if track:
                    p, cpl = extract_tokens(bytes(tail).decode(errors="replace"))
                    row = {
                        "ts": start,
                        "client": name,
                        "source": "proxy",
                        "model": model,
                        "endpoint": "/" + path,
                        "status": res.status_code,
                        "duration_ms": round((time.time() - start) * 1000, 1),
                        "prompt_tokens": p,
                        "completion_tokens": cpl,
                    }
                    try:  # in a worker thread; shielded, so a client that hangs up is still counted
                        await asyncio.shield(asyncio.to_thread(record_many, c, [row]))
                    except sqlite3.Error as exc:
                        log.warning("request not counted: %s", exc)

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
        since = time.time() - 3600 if stored is None else stored
        try:
            proc = await asyncio.create_subprocess_exec(
                *shlex.split(c.settings.ollama_log_cmd),
                "--since",
                f"@{int(since)}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), 20)
        except Exception:  # noqa: BLE001
            return
        seen = set(c.state.get("usage_seen", []))
        new_seen, newest, rows = [], since, []
        for line in out.decode(errors="replace").splitlines():
            ev = parse_gin(line)
            if not ev or ev["ts"] < since:
                continue
            key = line.strip()
            new_seen.append(key)
            if key in seen:
                continue
            newest = max(newest, ev["ts"])
            if ev["path"] in NOISE_PATHS or ev["method"] in {"HEAD", "OPTIONS"}:
                continue
            if c.settings.proxy_enabled and ev["ip"] in {"127.0.0.1", "::1"}:
                continue  # counted by the proxy already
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
        await asyncio.to_thread(record_many, c, rows)
        c.state["usage_seen"] = new_seen[-2000:]
        if newest != stored:
            await asyncio.to_thread(c.db.set_setting, "usage.log_since", newest)

    def router(self) -> APIRouter:
        r = APIRouter(tags=["usage"])

        @r.get("/summary")
        def summary(hours: Hours = 24, _: User = Depends(current_user), c: Context = Depends(ctx)):
            since = time.time() - hours * 3600
            rows = c.db.report(
                "SELECT client, COUNT(*) AS requests, SUM(prompt_tokens) AS tin, SUM(completion_tokens) AS tout, "
                "AVG(duration_ms) AS avg_ms, SUM(duration_ms) AS total_ms, GROUP_CONCAT(DISTINCT model) AS models, "
                "GROUP_CONCAT(DISTINCT source) AS sources FROM requests WHERE ts>? GROUP BY client ORDER BY requests DESC",
                (since,),
            )
            return {
                "proxy": {"enabled": c.settings.proxy_enabled, "port": c.settings.proxy_port},
                "clients": [
                    {
                        "client": x["client"],
                        "requests": x["requests"],
                        "tokens_in": x["tin"] or 0,
                        "tokens_out": x["tout"] or 0,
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
            rows = c.db.report(
                "SELECT client, CAST((ts-?)/? AS INTEGER) AS b, COUNT(*) AS n, "
                "SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)) AS tok "
                "FROM requests WHERE ts>? GROUP BY client,b ORDER BY b",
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
