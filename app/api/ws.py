from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.runtime import EventHub

router = APIRouter()


@router.websocket("/ws")
async def stream_events(websocket: WebSocket) -> None:
    expected = websocket.app.state.settings.access_token
    provided = websocket.query_params.get("token")
    if expected is not None and provided != expected:
        await websocket.close(code=1008)
        return
    hub: EventHub = websocket.app.state.events
    queue = hub.subscribe()
    await websocket.accept()
    try:
        while True:
            event = await queue.get()
            await websocket.send_json(event)
    except WebSocketDisconnect:
        return
    finally:
        hub.unsubscribe(queue)
