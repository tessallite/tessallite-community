"""HTTP query requests own their work until the response or a disconnect."""
import asyncio

from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from shared.middleware.client_disconnect import cancel_on_disconnect


class QueryRoute(APIRoute):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request_app = self.app

        async def handle(scope: Scope, receive: Receive, send: Send) -> None:
            request = Request(scope, receive)
            try:
                body = await request.body()
            except ClientDisconnect:
                await Response(status_code=499)(scope, receive, send)
                return

            disconnected = asyncio.Event()
            body_delivered = response_started = response_complete = False

            async def receive_body() -> Message:
                nonlocal body_delivered
                if not body_delivered:
                    body_delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def watch_disconnect() -> None:
                # The route reads the buffered body. Only the watcher reads
                # from the server's receive channel after that body is read.
                while (await receive())["type"] != "http.disconnect":
                    pass
                if response_complete:
                    # ASGI also reports disconnect after a normal response.
                    # Let FastAPI finish unwinding request-scoped dependencies.
                    await asyncio.Future()
                disconnected.set()

            async def send_response(message: Message) -> None:
                nonlocal response_started, response_complete
                if message["type"] == "http.response.start":
                    response_started = True
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    response_complete = True
                    disconnected.set()
                await send(message)

            # FastAPI creates and unwinds the dependency stacks inside app.
            await cancel_on_disconnect(
                request_app(scope, receive_body, send_response), watch_disconnect(),
            )
            if not response_started:
                await Response(status_code=499)(scope, receive, send)

        self.app = handle
