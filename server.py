
import os
import uuid
import asyncio
import threading
from queue import Queue, Empty
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from mcp.server.fastmcp import FastMCP

# CONFIG
TOKEN = os.environ.get("BRIDGE_TOKEN", "CHANGE_THIS_TOKEN")
TIMEOUT = 180

# MCP
mcp = FastMCP("Roblox Bridge")

# SERVER STATE
requests = {}
request_queue = Queue()
lock = threading.Lock()

# MCP TOOL
@mcp.tool()
async def send_luau_code(code: str) -> dict:
    """Envía código Luau al Bridge de Roblox y espera su respuesta."""

    request_id = str(uuid.uuid4())
    event = threading.Event()

    item = {
        "id": request_id,
        "code": code,
        "event": event,
        "response": None
    }

    with lock:
        requests[request_id] = item

    request_queue.put(item)

    completed = await asyncio.to_thread(event.wait, TIMEOUT)

    with lock:
        requests.pop(request_id, None)

    if not completed:
        return {
            "status": "timeout",
            "message": "Roblox no respondió a tiempo."
        }

    return item["response"]


# HTTP SERVER
app = FastAPI(title="Roblox MCP Bridge")


def authenticate(authorization):
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(status_code=401, detail="Unauthorized")


class BridgeResponse(BaseModel):
    id: str
    decision: str
    message: str = ""


@app.get("/bridge/next")
def get_next(authorization: str = Header(default="")):
    authenticate(authorization)

    try:
        item = request_queue.get_nowait()

        return {
            "request": {
                "id": item["id"],
                "code": item["code"]
            }
        }

    except Empty:
        return {"request": None}


@app.post("/bridge/respond")
def respond(
    data: BridgeResponse,
    authorization: str = Header(default="")
):
    authenticate(authorization)

    with lock:
        item = requests.get(data.id)

        if not item:
            raise HTTPException(
                status_code=404,
                detail="Solicitud inexistente o expirada."
            )

        if item["event"].is_set():
            raise HTTPException(
                status_code=409,
                detail="Solicitud ya respondida."
            )

        item["response"] = {
            "status": data.decision,
            "message": data.message,
            "request_id": data.id
        }

        item["event"].set()

    return {"success": True}


# MCP HTTP ENDPOINT
app.mount("/mcp", mcp.streamable_http_app())


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
