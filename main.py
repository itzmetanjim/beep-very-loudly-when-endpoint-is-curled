import asyncio
import os
import secrets
from pathlib import Path
from typing import Callable

import uvicorn
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, status

load_dotenv()

API_KEYS = {k.strip() for k in os.getenv("API_KEYS", "").split(",") if k.strip()}
if not API_KEYS:
    raise RuntimeError("API_KEYS is empty or not set")

STATE_FILE = Path(os.getenv("STATE_FILE", Path(__file__).parent / "state.txt"))
_lock = asyncio.Lock()
_listeners: set[WebSocket] = set()


def _read_state() -> int:
    try:
        return int(STATE_FILE.read_text().strip() or 0)
    except FileNotFoundError:
        return 0


def _write_state(value: int) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(str(value))
    tmp.replace(STATE_FILE)  # atomic swap so a crash never leaves a half-written file


async def _broadcast(message: dict) -> None:
    for ws in list(_listeners):
        try:
            await ws.send_json(message)
        except Exception:
            _listeners.discard(ws)


async def _update(action: str, fn: Callable[[int], int]) -> int:
    """Apply fn to the state under the lock, notify listeners, return the old value."""
    async with _lock:
        old = _read_state()
        new = fn(old)
        if new != old:
            _write_state(new)
        # Sent inside the lock so listeners see events in the same order they happened.
        await _broadcast({"event": action, "old": old, "state": new, "changed": new != old})
    return old


def _valid_key(key: str | None) -> bool:
    return bool(key) and any(secrets.compare_digest(key, k) for k in API_KEYS)


def require_api_key(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    key = x_api_key
    if key is None and authorization and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    if not _valid_key(key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )


app = FastAPI()
api = APIRouter(dependencies=[Depends(require_api_key)])


@api.api_route("/store", methods=["GET", "POST"])
async def store() -> dict:
    return {"state": await _update("store", lambda s: s + 1)}


@api.api_route("/read", methods=["GET", "POST"])
async def read() -> dict:
    async with _lock:
        return {"state": _read_state()}


@api.api_route("/dec", methods=["GET", "POST"])
async def dec() -> dict:
    return {"state": await _update("dec", lambda s: max(s - 1, 0))}


@api.api_route("/clear", methods=["GET", "POST"])
async def clear() -> dict:
    return {"state": await _update("clear", lambda _: 0)}


app.include_router(api)


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    # Browsers can't set headers on a WebSocket, so the key may also come as ?key=...
    h = websocket.headers
    key = h.get("x-api-key") or websocket.query_params.get("key")
    auth = h.get("authorization", "")
    if not key and auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    if not _valid_key(key):
        await websocket.close(code=1008, reason="Invalid or missing API key")
        return

    await websocket.accept()
    async with _lock:  # register + send snapshot atomically so no event is missed or duplicated
        await websocket.send_json({"event": "hello", "state": _read_state()})
        _listeners.add(websocket)
    try:
        while True:
            await websocket.receive_text()  # ignore client messages; just wait for disconnect
    except WebSocketDisconnect:
        pass
    finally:
        _listeners.discard(websocket)


if __name__ == "__main__":
    # Single process: the lock and listener set live in memory, so don't add workers.
    uvicorn.run(app, host="0.0.0.0", port=9063)
