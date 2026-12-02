import asyncio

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
            incoming = asyncio.create_task(websocket.receive())
            outgoing = asyncio.create_task(queue.get())
            done, pending = await asyncio.wait(
                {incoming, outgoing},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if incoming in done:
                message = incoming.result()
                if message.get("type") == "websocket.disconnect":
                    return
                continue
            await websocket.send_json(outgoing.result())
    except WebSocketDisconnect:
        return
    finally:
        hub.unsubscribe(queue)
