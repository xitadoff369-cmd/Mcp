import os
import time
import uuid
import queue
import asyncio
import threading

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

# Configuration
PORT = int(os.environ.get("PORT", "10000"))

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
ROBLOX_TOKEN = os.environ.get("ROBLOX_MCP_TOKEN", "")

# Communication
commands = queue.Queue()
results = {}
events = {}

last_poll = 0.0
lock = threading.Lock()

# MCP server
mcp = MCPServer("roblox-studio")


def studio_connected():
    return time.time() - last_poll < 30


@mcp.tool()
def studio_status() -> str:
    """Indica si Roblox Studio está conectado."""
    return (
        "Studio conectado"
        if studio_connected()
        else "Studio NO conectado"
    )


@mcp.tool()
def run_luau(code: str, timeout: float = 30.0) -> str:
    """Envía código Luau a Roblox Studio y devuelve el resultado."""

    if not studio_connected():
        return "Studio no conectado. Activa el plugin MCP Bridge."

    if not code.strip():
        return "ERROR: código vacío."

    if len(code) > 100000:
        return "ERROR: código demasiado largo."

    timeout = max(1.0, min(float(timeout), 120.0))

    cid = uuid.uuid4().hex
    event = threading.Event()

    with lock:
        events[cid] = event

    commands.put({
        "id": cid,
        "type": "run",
        "code": code
    })

    if not event.wait(timeout):
        with lock:
            events.pop(cid, None)

        return f"Timeout tras {timeout}s."

    with lock:
        events.pop(cid, None)
        result = results.pop(cid, {})

    logs = "\n".join(result.get("logs", []))

    if result.get("ok"):
        value = result.get("result")

        if value is not None:
            logs += ("\n" if logs else "") + f"=> {value}"

        return logs or "OK (sin salida)"

    error = result.get("error", "Error desconocido")

    return (logs + "\n" if logs else "") + f"ERROR: {error}"


# Plugin: consultar comandos
@mcp.custom_route("/poll", methods=["GET"])
async def poll(request: Request):
    global last_poll

    last_poll = time.time()

    try:
        command = await asyncio.to_thread(
            commands.get,
            True,
            15
        )

        return JSONResponse(command)

    except queue.Empty:
        return JSONResponse({})


# Plugin: devolver resultados
@mcp.custom_route("/result", methods=["POST"])
async def receive_result(request: Request):

    try:
        data = await request.json()
    except Exception:
        return JSONResponse(
            {"error": "invalid JSON"},
            status_code=400
        )

    cid = data.get("id")

    if not cid:
        return JSONResponse(
            {"error": "missing id"},
            status_code=400
        )

    with lock:
        event = events.get(cid)

        if event:
            results[cid] = data

    if event:
        event.set()

    return JSONResponse({"ok": True})


# Health check público
@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):
    return JSONResponse({"status": "online"})


# Autenticación
class AuthMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request, call_next):

        path = request.url.path.rstrip("/") or "/"

        if path == "/health":
            return await call_next(request)

        if path == "/mcp":
            valid = (
                bool(MCP_TOKEN)
                and request.headers.get("authorization")
                == f"Bearer {MCP_TOKEN}"
            )

        elif path in ("/poll", "/result"):
            valid = (
                bool(ROBLOX_TOKEN)
                and request.headers.get("x-token")
                == ROBLOX_TOKEN
            )

        else:
            return JSONResponse(
                {"error": "not found"},
                status_code=404
            )

        if not valid:
            return JSONResponse(
                {"error": "unauthorized"},
                status_code=401
            )

        return await call_next(request)


# Render está detrás de un proxy HTTPS.
# La autenticación propia protege los endpoints.
app = mcp.streamable_http_app(
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
)

app.add_middleware(AuthMiddleware)
