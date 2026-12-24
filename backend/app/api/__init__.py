"""API module initialization."""

from fastapi import FastAPI
from . import atem, cameras, production, streaming, agents, websocket, vision, director, easyworship, identity, memory, assistant, learning, rig, setup, system

def register_routes(app: FastAPI):
    """Register all API routes."""
    from .voice import router as voice_router, voice_socket
    app.include_router(voice_router)
    app.add_api_websocket_route("/ws/voice", voice_socket)
    app.include_router(atem.router)
    app.include_router(cameras.router)
    app.include_router(production.router)
    app.include_router(streaming.router)
    app.include_router(agents.router)
    app.include_router(websocket.router)
    app.include_router(vision.router)
    app.include_router(director.router)
    app.include_router(easyworship.router)
    app.include_router(identity.router)
    app.include_router(memory.router)
    app.include_router(assistant.router)
    app.include_router(learning.router)
    app.include_router(rig.router)
    app.include_router(setup.router)
    app.include_router(system.router)

__all__ = ["register_routes"]
