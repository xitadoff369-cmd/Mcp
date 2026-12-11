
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


# ==========================================
# CONFIGURATION
# ==========================================

PORT = int(os.environ.get("PORT", "10000"))

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
ROBLOX_TOKEN = os.environ.get("ROBLOX_MCP_TOKEN", "")

MAX_CODE_LENGTH = 100000
MAX_TIMEOUT = 300
ROBLOX_TIMEOUT = 30


# ==========================================
# STATE
# ==========================================

commands = queue.Queue()
pending = {}

lock = threading.Lock()

last_poll = 0.0

mcp = MCPServer("roblox-studio")


# ==========================================
# MCP TOOL
# ==========================================

@mcp.tool()
def run_luau(code: str, timeout: float = 120) -> str:
    """
    Envía código Luau a Roblox Studio
    para aprobación y ejecución manual.
    """

    global last_poll

    if not isinstance(code, str) or not code.strip():
        return "ERROR: código vacío."

    if len(code) > MAX_CODE_LENGTH:
        return "ERROR: código demasiado largo."

    if time.time() - last_poll > ROBLOX_TIMEOUT:
        return "ERROR: Roblox desconectado."

    try:
        timeout = max(5, min(float(timeout), MAX_TIMEOUT))
    except (ValueError, TypeError):
        return "ERROR: timeout inválido."

    cid = uuid.uuid4().hex
    event = threading.Event()

    with lock:
        pending[cid] = {
            "event": event,
            "result": None
        }

    commands.put({
        "id": cid,
        "type": "run",
        "code": code,
        "expires_at": time.time() + timeout
    })

    if not event.wait(timeout):

        with lock:
            pending.pop(cid, None)

        return "ERROR: timeout esperando respuesta de Roblox."

    with lock:
        entry = pending.pop(cid, None)

    if not entry or entry["result"] is None:
        return "ERROR: resultado no disponible."

    result = entry["result"]

    status = result.get("status")
    logs = result.get("logs", [])

    if not isinstance(logs, list):
        logs = []

    output = "\n".join(map(str, logs))

    # REJECTED

    if status == "rejected":

        reason = (
            result.get("reason")
            or result.get("error")
            or "Sin motivo especificado"
        )

        return (
            "EJECUCIÓN RECHAZADA POR EL USUARIO.\n"
            "Motivo: " + str(reason)
        )

    # ERROR

    if status == "error":

        error = result.get("error", "desconocido")

        return (
            output + "\nERROR: " + str(error)
            if output
            else "ERROR: " + str(error)
        )

    # SUCCESS

    if status != "success":
        return "ERROR: estado de ejecución desconocido."

    value = result.get("result")

    if value is not None:
        output += ("\n" if output else "") + str(value)

    return output or "Ejecutado correctamente."


# ==========================================
# ROBLOX POLLING
# ==========================================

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

    except queue.Empty:
        return JSONResponse({})

    cid = command["id"]

    with lock:

        entry = pending.get(cid)

        if not entry:
            return JSONResponse({})

        if command["expires_at"] <= time.time():

            entry["result"] = {
                "status": "error",
                "error": "Command expired",
                "logs": []
            }

            entry["event"].set()

            return JSONResponse({})

    return JSONResponse(command)


# ==========================================
# ROBLOX RESULTS
# ==========================================

@mcp.custom_route("/result", methods=["POST"])
async def receive_result(request: Request):

    try:
        data = await request.json()

    except Exception:
        return JSONResponse(
            {"error": "invalid JSON"},
            status_code=400
        )

    if not isinstance(data, dict):
        return JSONResponse(
            {"error": "invalid data"},
            status_code=400
        )

    cid = data.get("id")
    status = data.get("status")

    if not isinstance(cid, str) or status not in (
        "success",
        "error",
        "rejected"
    ):
        return JSONResponse(
            {"error": "invalid result"},
            status_code=400
        )

    with lock:

        entry = pending.get(cid)

        if not entry:
            return JSONResponse(
                {"error": "unknown command"},
                status_code=404
            )

        if entry["result"] is not None:
            return JSONResponse(
                {"error": "already completed"},
                status_code=409
            )

        entry["result"] = data
        entry["event"].set()

    return JSONResponse({"ok": True})


# ==========================================
# HEALTH
# ==========================================

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):

    return JSONResponse({
        "status": "online",
        "service": "roblox-studio",
        "roblox_connected": (
            time.time() - last_poll <= ROBLOX_TIMEOUT
        ),
        "pending_commands": len(pending)
    })


# ==========================================
# AUTHENTICATION
# ==========================================

class AuthMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):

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


# ==========================================
# APPLICATION
# ==========================================

app = mcp.streamable_http_app(
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
)

app.add_middleware(AuthMiddleware)
