from collections.abc import AsyncGenerator

import anyio
from starlette.responses import StreamingResponse


class OwnedStreamingResponse(StreamingResponse):
    """Close a prefetched upstream even if the client leaves before the first body byte."""

    def __init__(self, content, *, source: AsyncGenerator, **kwargs):
        super().__init__(content, **kwargs)
        self.source = source

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A cancelled request must still finish async HTTP connection cleanup.
            with anyio.CancelScope(shield=True):
                try:
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        await close()
                finally:
                    await self.source.aclose()
