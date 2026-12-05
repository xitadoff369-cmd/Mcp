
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

# CONFIGURATION

PORT = int(os.environ.get("PORT", "10000"))

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
ROBLOX_TOKEN = os.environ.get("ROBLOX_MCP_TOKEN", "")

# COMMUNICATION

commands = queue.Queue()
pending = {}

lock = threading.Lock()
last_poll = 0.0

# MCP SERVER

mcp = MCPServer("roblox-studio")


def studio_connected():
    return time.time() - last_poll < 30


@mcp.tool()
def studio_status() -> str:
    """Comprueba si Roblox está conectado."""

    return (
        "Roblox conectado."
        if studio_connected()
        else "Roblox desconectado."
    )


@mcp.tool()
def run_luau(
    code: str,
    title: str = "Claude quiere ejecutar código",
    description: str = "",
    timeout: float = 120.0
) -> str:
    """
    Solicita autorización para ejecutar código Luau en Roblox.
    Espera la aprobación y devuelve el resultado.
    """

    if not studio_connected():
        return "ERROR: Roblox no está conectado."

    if not code.strip():
        return "ERROR: código vacío."

    if len(code) > 100000:
        return "ERROR: código demasiado largo."

    timeout = max(5.0, min(float(timeout), 300.0))

    cid = uuid.uuid4().hex
    event = threading.Event()

    command = {
        "id": cid,
        "type": "run",
        "title": title,
        "description": description,
        "code": code,
        "expires_at": time.time() + timeout
    }

    with lock:
        pending[cid] = {
            "event": event,
            "result": None,
            "delivered": False
        }

    commands.put(command)

    if not event.wait(timeout):
        with lock:
            pending.pop(cid, None)

        return f"TIMEOUT: no hubo respuesta tras {timeout}s."

    with lock:
        entry = pending.pop(cid, None)

    if not entry or not entry["result"]:
        return "ERROR: no se pudo recuperar el resultado."

    result = entry["result"]

    status = result.get("status")
    logs = result.get("logs", [])
    output = result.get("result")

    message = "\n".join(str(x) for x in logs)

    if status == "rejected":
        return "RECHAZADO POR EL USUARIO."

    if status == "expired":
        return "EXPIRADO: la petición caducó."

    if status == "error":
        error = result.get("error", "Error desconocido")
        return (message + "\n" if message else "") + f"ERROR: {error}"

    if status == "success":
        if output is not None:
            message += ("\n" if message else "") + f"=> {output}"

        return message or "EJECUTADO CORRECTAMENTE."

    return f"ERROR: estado desconocido: {status}"


# ROBLOX POLLING

@mcp.custom_route("/poll", methods=["GET"])
async def poll(request: Request):
    global last_poll

    last_poll = time.time()

    deadline = time.monotonic() + 15

    while True:
        remaining = deadline - time.monotonic()

        if remaining <= 0:
            return JSONResponse({})

        try:
            command = await asyncio.to_thread(
                commands.get,
                True,
                remaining
            )
        except queue.Empty:
            return JSONResponse({})

        cid = command["id"]

        with lock:
            entry = pending.get(cid)

            if not entry or entry["delivered"]:
                continue

            if command["expires_at"] <= time.time():
                continue

            entry["delivered"] = True

        return JSONResponse(command)


# ROBLOX RESULTS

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
    status = data.get("status")

    if not cid:
        return JSONResponse(
            {"error": "missing id"},
            status_code=400
        )

    if status not in ("success", "error", "rejected", "expired"):
        return JSONResponse(
            {"error": "invalid status"},
            status_code=400
        )

    with lock:
        entry = pending.get(cid)

        if not entry:
            return JSONResponse(
                {"error": "unknown or expired command"},
                status_code=404
            )

        if entry["result"] is not None:
            return JSONResponse(
                {"error": "already completed"},
                status_code=409
            )

        entry["result"] = data
        event = entry["event"]

    event.set()

    return JSONResponse({"ok": True})


# HEALTH CHECK

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):
    return JSONResponse({"status": "online"})


# AUTHENTICATION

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


# APPLICATION

app = mcp.streamable_http_app(
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
)

app.add_middleware(AuthMiddleware)
