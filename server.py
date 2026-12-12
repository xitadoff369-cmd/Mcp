import os
import uuid
import asyncio
import threading

from queue import Queue, Empty
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from mcp.server.fastmcp import FastMCP

# ==========================================
# CONFIGURATION
# ==========================================

MCP_TOKEN = os.environ["MCP_TOKEN"]
ROBLOX_MCP_TOKEN = os.environ["ROBLOX_MCP_TOKEN"]

REQUEST_TIMEOUT = 180

# ==========================================
# STATE
# ==========================================

PendingRequests = {}
RequestQueue = Queue()
Lock = threading.Lock()

# ==========================================
# MCP SERVER
# ==========================================

mcp = FastMCP("Roblox MCP Bridge")


@mcp.tool()
async def send_luau_code(code: str) -> dict:
    """
    Envía código Luau al Roblox Bridge.
    Requiere aprobación del cliente.
    No ejecuta código.
    """

    RequestId = str(uuid.uuid4())
    Event = threading.Event()

    Item = {
        "id": RequestId,
        "code": code,
        "event": Event,
        "response": None
    }

    with Lock:
        PendingRequests[RequestId] = Item

    RequestQueue.put(Item)

    Completed = await asyncio.to_thread(
        Event.wait,
        REQUEST_TIMEOUT
    )

    with Lock:
        PendingRequests.pop(RequestId, None)

    if not Completed:
        return {
            "status": "timeout",
            "message": "Roblox no respondió a tiempo.",
            "request_id": RequestId
        }

    return Item["response"]


# ==========================================
# AUTHENTICATION
# ==========================================

def VerifyToken(Provided: str, Expected: str):

    ExpectedHeader = f"Bearer {Expected}"

    if not Provided or not __import__("hmac").compare_digest(
        Provided.strip(),
        ExpectedHeader
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token"
        )


# ==========================================
# HTTP MODELS
# ==========================================

class BridgeResponse(BaseModel):
    id: str
    decision: str
    message: str = ""


# ==========================================
# FASTAPI
# ==========================================

app = FastAPI(title="Roblox MCP Bridge")


@app.get("/")
def Home():

    return {
        "name": "Roblox MCP Bridge",
        "status": "online",
        "version": "1.1"
    }


@app.get("/health")
def Health():

    return {
        "status": "healthy"
    }


# ==========================================
# ROBLOX BRIDGE
# ==========================================

@app.get("/bridge/next")
def GetNext(
    authorization: str = Header(default="")
):

    VerifyToken(authorization, ROBLOX_MCP_TOKEN)

    try:
        Item = RequestQueue.get_nowait()

        return {
            "request": {
                "id": Item["id"],
                "code": Item["code"]
            }
        }

    except Empty:
        return {
            "request": None
        }


@app.post("/bridge/respond")
def Respond(
    Data: BridgeResponse,
    authorization: str = Header(default="")
):

    VerifyToken(authorization, ROBLOX_MCP_TOKEN)

    AllowedDecisions = {
        "approved_no_execution",
        "rejected",
        "execution_disabled",
        "cleared"
    }

    if Data.decision not in AllowedDecisions:
        raise HTTPException(
            status_code=400,
            detail="Invalid decision"
        )

    with Lock:

        Item = PendingRequests.get(Data.id)

        if not Item:
            raise HTTPException(
                status_code=404,
                detail="Request not found or expired"
            )

        if Item["event"].is_set():
            raise HTTPException(
                status_code=409,
                detail="Request already answered"
            )

        Item["response"] = {
            "status": Data.decision,
            "message": Data.message,
            "request_id": Data.id
        }

        Item["event"].set()

    return {
        "success": True,
        "request_id": Data.id
    }


# ==========================================
# MCP TRANSPORT
# ==========================================

mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):

    async with mcp_app.router.lifespan_context(mcp_app):
        yield


app.router.lifespan_context = lifespan


# ==========================================
# MCP AUTHENTICATION
# ==========================================

@app.middleware("http")
async def MCPAuthentication(request: Request, call_next):

    if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):

        Authorization = request.headers.get("authorization", "")

        if Authorization != f"Bearer {MCP_TOKEN}":

            return JSONResponse(
                status_code=401,
                content={
                    "detail": "Invalid authentication token"
                }
            )

    return await call_next(request)


# ==========================================
# MOUNT MCP
# ==========================================

app.mount("/mcp", mcp_app)


# ==========================================
# STARTUP
# ==========================================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8000))
    )
