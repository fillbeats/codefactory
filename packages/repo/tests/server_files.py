"""``AgentServerFiles`` plus ``download``, for docker tests (``SandboxFiles`` gained ``download`` in step 2).

``codefactory.sandbox.testing.AgentServerFiles`` belongs to the sandbox package; until it has ``download`` itself (see
docs/handoffs/ws-g.md, Requests), the repo docker tests use this subclass.
"""

from __future__ import annotations

import asyncio
import urllib.error
import urllib.parse
import urllib.request

from codefactory.core import SandboxError
from codefactory.sandbox.testing import AgentServerFiles


class ServerFiles(AgentServerFiles):
    async def download(self, path: str) -> bytes:
        query = urllib.parse.urlencode({"path": path})
        request = urllib.request.Request(  # noqa: S310 - the sandbox's own http://127.0.0.1 URL
            f"{self._url}/api/file/download?{query}",
            headers={"X-Session-API-Key": self._key.get_secret_value()},
        )

        def fetch() -> bytes:
            try:
                with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 - see above
                    return bytes(response.read())
            except urllib.error.HTTPError as error:
                raise SandboxError("agent_server_error", f"The agent-server answered {error.code}.") from None

        return await asyncio.to_thread(fetch)
