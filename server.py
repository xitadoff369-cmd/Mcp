import os
import json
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


# LUA HELPERS

def lua(value):
    """Convierte un valor de Python en una expresión Lua."""
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    if isinstance(value, (list, tuple)):
        return "{" + ", ".join(lua(v) for v in value) + "}"
    raise ValueError(f"Tipo no soportado: {type(value).__name__}")


# SEND AND WAIT (cola compartida por run_luau y las herramientas de Dex)

def send_and_wait(code, title, description="", timeout=120.0):
    """Devuelve (resultado, None) si todo fue bien, o (None, mensaje_de_error)."""

    if not studio_connected():
        return None, "ERROR: Roblox no está conectado."

    if not code.strip():
        return None, "ERROR: código vacío."

    if len(code) > 100000:
        return None, "ERROR: código demasiado largo."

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
        return None, f"TIMEOUT: no hubo respuesta tras {timeout}s."

    with lock:
        entry = pending.pop(cid, None)

    if not entry or not entry["result"]:
        return None, "ERROR: no se pudo recuperar el resultado."

    result = entry["result"]
    status = result.get("status")

    if status == "rejected":
        return None, "RECHAZADO POR EL USUARIO."

    if status == "expired":
        return None, "EXPIRADO: la petición caducó."

    return result, None


# MCP TOOLS: GENERAL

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

    result, err = send_and_wait(code, title, description, timeout)
    if err:
        return err

    status = result.get("status")
    logs = result.get("logs", [])
    output = result.get("result")

    message = "\n".join(str(x) for x in logs)

    if status == "error":
        error = result.get("error", "Error desconocido")
        return (message + "\n" if message else "") + f"ERROR: {error}"

    if status == "success":
        if output is not None:
            message += ("\n" if message else "") + f"=> {output}"

        return message or "EJECUTADO CORRECTAMENTE."

    return f"ERROR: estado desconocido: {status}"


# MCP TOOLS: EXPLORER (usan DexPP del bridge)

def call_dex(call, title, description="", timeout=60.0):
    """Ejecuta DexPP.<call> en Roblox y devuelve el JSON como texto."""

    result, err = send_and_wait(f"return DexPP.{call}", title, description, timeout)
    if err:
        return err

    if result.get("status") == "error":
        return (
            f"ERROR Lua: {result.get('error')}. "
            "¿Está cargado el bridge con DexPP?"
        )

    raw = result.get("result")
    if not raw:
        return "ERROR: Dex no devolvió nada. ¿Está cargado el bridge con DexPP?"

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return f"ERROR: respuesta no válida: {raw}"

    if not data.get("ok"):
        return f"ERROR: {data.get('error', 'desconocido')}"

    return json.dumps(data.get("data"), ensure_ascii=False, indent=2)


@mcp.tool()
def get_tree(path: str = "game", depth: int = 2) -> str:
    """
    Devuelve el árbol de instancias desde una ruta (ej: "Workspace").
    depth indica cuántos niveles de hijos bajar.
    """
    return call_dex(
        f"getTree({lua(path)}, {lua(int(depth))})",
        f"Leer árbol: {path}"
    )


@mcp.tool()
def get_properties(path: str, properties: list[str] | None = None) -> str:
    """
    Lee las propiedades de una instancia (ej: "Workspace.Part").
    Si no se indican propiedades, devuelve las más comunes.
    """
    return call_dex(
        f"getProperties({lua(path)}, {lua(properties)})",
        f"Leer propiedades: {path}"
    )


@mcp.tool()
def decompile_script(path: str) -> str:
    """Devuelve el código fuente de un LocalScript, Script o ModuleScript."""
    return call_dex(
        f"decompileScript({lua(path)})",
        f"Leer script: {path}"
    )


@mcp.tool()
def find_instance(
    name: str = "",
    class_name: str = "",
    limit: int = 20,
    root: str = "game"
) -> str:
    """
    Busca instancias por nombre (parcial) y/o clase (ej: "Part", "Script").
    Busca desde root y devuelve como máximo limit resultados.
    """
    return call_dex(
        f"findInstance({lua(name or None)}, {lua(class_name or None)}, "
        f"{lua(int(limit))}, {lua(root)})",
        f"Buscar: {name or class_name or '*'}"
    )


@mcp.tool()
def get_selection() -> str:
    """Devuelve las instancias seleccionadas actualmente en el Explorer."""
    return call_dex("getSelection()", "Leer selección del Explorer")


@mcp.tool()
def select_instance(path: str) -> str:
    """Selecciona una instancia en el Explorer y la muestra (ej: "Workspace.Part")."""
    return call_dex(
        f"selectInstance({lua(path)})",
        f"Seleccionar en Explorer: {path}"
    )


@mcp.tool()
def expand_node(path: str, is_open: bool = True) -> str:
    """Abre (is_open=True) o cierra (is_open=False) una carpeta en el Explorer de Dex."""
    return call_dex(
        f"expand({lua(path)}, {lua(is_open)})",
        f"{'Abrir' if is_open else 'Cerrar'} en Explorer: {path}"
    )


@mcp.tool()
def collapse_all() -> str:
    """Cierra todas las carpetas del Explorer de Dex."""
    return call_dex("collapseAll()", "Cerrar todo el Explorer")


@mcp.tool()
def view_node(path: str) -> str:
    """Hace scroll en el Explorer de Dex hasta mostrar una instancia."""
    return call_dex(
        f"view({lua(path)})",
        f"Mostrar en Explorer: {path}"
    )


@mcp.tool()
def search_explorer(
    query: str = "",
    class_name: str = "",
    delay: float = 0.3,
    limit: int = 10
) -> str:
    """
    Busca en el Explorer de Dex mostrando cada paso: abre y cierra carpetas
    y marca los resultados. delay es la pausa visible entre pasos (máx. 3s).
    """
    delay = max(0.0, min(float(delay), 3.0))
    return call_dex(
        f"search({lua(query or None)}, {lua(class_name or None)}, "
        f"{lua(delay)}, {lua(int(limit))})",
        f"Buscar en Explorer: {query or class_name or '*'}",
        timeout=300
    )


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
