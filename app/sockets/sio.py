import asyncio
from typing import Any, Dict, Optional
import socketio
from app.config.settings import settings

sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins=settings.cors_origin_list or "*",
)

_loop: Optional[asyncio.AbstractEventLoop] = None
_online_users: Dict[str, str] = {}


def set_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def emit_realtime(
    event: str,
    data: Dict[str, Any],
    *,
    organization_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> None:
    loop = _loop
    if loop is None or loop.is_closed():
        return

    async def _send() -> None:
        if organization_id:
            await sio.emit(event, data, room=f"org:{organization_id}")
        if conversation_id:
            await sio.emit(event, data, room=f"conv:{conversation_id}")

    try:
        asyncio.run_coroutine_threadsafe(_send(), loop)
    except Exception:
        pass


@sio.event
async def connect(sid, environ, auth):
    try:
        set_event_loop(asyncio.get_running_loop())
    except RuntimeError:
        pass
    org_id = (auth or {}).get("organizationId") if isinstance(auth, dict) else None
    if org_id:
        await sio.enter_room(sid, f"org:{org_id}")


@sio.event
async def join_organization(sid, org_id):
    if org_id:
        await sio.enter_room(sid, f"org:{org_id}")


@sio.event
async def identify(sid, data):
    user_id = (data or {}).get("userId") if isinstance(data, dict) else None
    if user_id:
        _online_users[sid] = str(user_id)
        await sio.emit("presence_update", {"onlineUserIds": list(set(_online_users.values()))})


@sio.event
async def join_conversation(sid, conversation_id):
    if conversation_id:
        await sio.enter_room(sid, f"conv:{conversation_id}")


@sio.event
async def typing(sid, data):
    if isinstance(data, dict) and data.get("conversationId"):
        await sio.emit("typing", data, room=f"conv:{data['conversationId']}", skip_sid=sid)


@sio.event
async def disconnect(sid):
    if sid in _online_users:
        _online_users.pop(sid, None)
        await sio.emit("presence_update", {"onlineUserIds": list(set(_online_users.values()))})
