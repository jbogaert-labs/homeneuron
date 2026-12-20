"""A tiny fake Ollama for tests and demos. Run: python -m tests.fake_ollama 11434"""

from __future__ import annotations

import json
import sys
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

GB = 1_000_000_000


def make_app() -> FastAPI:
    app = FastAPI()
    library = {
        "llama3.1:8b": {"size": int(4.9 * GB), "family": "llama", "parameter_size": "8.0B", "q": "Q4_K_M"},
        "qwen3:8b": {"size": int(5.2 * GB), "family": "qwen3", "parameter_size": "8.2B", "q": "Q4_K_M"},
        "nomic-embed-text:latest": {"size": int(0.27 * GB), "family": "nomic-bert", "parameter_size": "137M", "q": "F16"},
    }
    loaded: dict[str, float] = {}
    app.state.library, app.state.loaded = library, loaded

    def details(name):
        m = library[name]
        return {"family": m["family"], "parameter_size": m["parameter_size"], "quantization_level": m["q"]}

    @app.get("/api/version")
    def version():
        return {"version": "0.0.0-fake"}

    @app.get("/api/tags")
    def tags():
        return {
            "models": [
                {
                    "name": n,
                    "model": n,
                    "digest": m.get("digest", n),
                    "size": m["size"],
                    "modified_at": "2026-12-01T10:00:00Z",
                    "details": details(n),
                }
                for n, m in library.items()
            ]
        }

    @app.get("/api/ps")
    def ps():
        return {
            "models": [
                {
                    "name": n,
                    "model": n,
                    "size": library[n]["size"] + 300_000_000,
                    "size_vram": library[n]["size"],
                    "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)),
                    "details": details(n),
                }
                for n, exp in loaded.items()
            ]
        }

    async def _gen(request: Request, chat: bool):
        body = await request.json()
        model = body.get("model", "")
        if ":" not in model:
            model += ":latest"
        if model not in library:
            return JSONResponse({"error": f"model '{model}' not found"}, status_code=404)
        ka = body.get("keep_alive", "5m")
        if ka in (0, "0"):
            loaded.pop(model, None)
            return {"model": model, "done": True, "done_reason": "unload"}
        loaded[model] = time.time() + 300
        final = {"model": model, "done": True, "prompt_eval_count": 12, "eval_count": 34, "total_duration": 1000}
        if not (body.get("prompt") or body.get("messages")):
            return {"model": model, "done": True, "done_reason": "load"}
        if body.get("stream", True):

            def gen():
                for w in ["Hal", "lo"]:
                    piece = {"model": model, "done": False}
                    piece["message" if chat else "response"] = {"role": "assistant", "content": w} if chat else w
                    yield json.dumps(piece) + "\n"
                yield json.dumps(final) + "\n"

            return StreamingResponse(gen(), media_type="application/x-ndjson")
        final["response"] = "Hallo"
        return final

    @app.post("/api/generate")
    async def generate(request: Request):
        return await _gen(request, False)

    @app.post("/api/chat")
    async def chat(request: Request):
        return await _gen(request, True)

    @app.post("/api/pull")
    async def pull(request: Request):
        body = await request.json()
        name = body["model"]

        def gen():
            yield json.dumps({"status": "pulling manifest"}) + "\n"
            for i in range(1, 4):
                yield json.dumps({"status": "pulling abc", "total": 3000, "completed": i * 1000}) + "\n"
            library[name] = {"size": 3000, "family": "test", "parameter_size": "1B", "q": "Q4_0"}
            yield json.dumps({"status": "success"}) + "\n"

        return StreamingResponse(gen(), media_type="application/x-ndjson")

    @app.delete("/api/delete")
    async def delete(request: Request):
        body = await request.json()
        if library.pop(body.get("model"), None) is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return {}

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(make_app(), host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 11434)
