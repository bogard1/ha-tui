import json, ssl, asyncio, logging
from typing import Any
import aiohttp, websockets

logger = logging.getLogger(__name__)


class HAClient:
    def __init__(self, url: str, token: str, verify_ssl: bool = True) -> None:
        self.base_url = url.rstrip("/")
        if self.base_url.startswith("https://"):
            self.ws_url = "wss://" + self.base_url[8:] + "/api/websocket"
        else:
            self.ws_url = "ws://" + self.base_url[7:] + "/api/websocket"
        self.token = token
        self.verify_ssl = verify_ssl
        self.session: aiohttp.ClientSession | None = None
        self.state_cache: dict[str, Any] = {}
        self.history: dict[str, list[float]] = {}
        self.connected: bool = False
        self._ws: Any = None
        self.on_state_change: Any = None  # callable() → notifies UI on each state update

    def _ssl_ctx(self) -> ssl.SSLContext | None:
        if not self.verify_ssl:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        return None

    async def connect_ws(self) -> None:
        if self.session is None:
            self.session = aiohttp.ClientSession()
        ssl_ctx = self._ssl_ctx() if self.base_url.startswith("https") else None
        ws = await websockets.connect(self.ws_url, ssl=ssl_ctx)
        try:
            msg = json.loads(await ws.recv())
            if msg["type"] != "auth_required":
                raise RuntimeError(f"Expected auth_required, got: {msg['type']}")
            await ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            msg = json.loads(await ws.recv())
            if msg["type"] != "auth_ok":
                raise RuntimeError(f"Autenticación fallida: {msg.get('message', msg['type'])}")
            await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            msg = json.loads(await ws.recv())
            if msg.get("type") != "result" or msg.get("id") != 1 or not msg.get("success"):
                raise RuntimeError(f"Error al suscribirse a estados: {msg.get('error', msg)}")
        except BaseException:
            await ws.close()
            raise
        self._ws = ws
        self.connected = True

    async def initial_states(self) -> None:
        async with self.session.get(  # type: ignore[union-attr]
            f"{self.base_url}/api/states",
            headers={"Authorization": f"Bearer {self.token}"},
            ssl=self._ssl_ctx(),
        ) as r:
            r.raise_for_status()
            states = await r.json()
            self.state_cache.clear()
            for st in states:
                self.state_cache[st["entity_id"]] = st
                try:
                    v = float(st.get("state"))
                    hist = self.history.setdefault(st["entity_id"], [])
                    hist.append(v)
                    del hist[:-600]
                except (ValueError, TypeError):
                    pass

    async def pump(self) -> None:
        backoff = 1
        while True:
            try:
                if not self.connected:
                    await self.connect_ws()
                    try:
                        await self.initial_states()
                    except Exception:
                        await self._ws.close()
                        self.connected = False
                        raise
                    if self.on_state_change:
                        self.on_state_change()
                backoff = 1
                async for raw in self._ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "event" and msg["event"].get("event_type") == "state_changed":
                        data = msg["event"]["data"]
                        new_state = data.get("new_state")
                        if new_state:
                            ent = new_state["entity_id"]
                            cached = self.state_cache.get(ent, {})
                            if (cached.get("last_updated") and new_state.get("last_updated")
                                    and new_state["last_updated"] < cached["last_updated"]):
                                continue
                            self.state_cache[ent] = new_state
                            try:
                                v = float(new_state.get("state"))
                                hist = self.history.setdefault(ent, [])
                                hist.append(v)
                                if len(hist) > 600:
                                    self.history[ent] = hist[-600:]
                            except (ValueError, TypeError):
                                pass
                            if self.on_state_change:
                                self.on_state_change()
                        elif data.get("entity_id"):
                            ent = data["entity_id"]
                            cached = self.state_cache.get(ent, {})
                            if (cached.get("last_updated") and msg["event"].get("time_fired")
                                    and msg["event"]["time_fired"] < cached["last_updated"]):
                                continue
                            self.state_cache.pop(ent, None)
                            self.history.pop(ent, None)
                            if self.on_state_change:
                                self.on_state_change()
            except Exception as e:
                logger.warning("WebSocket error: %s", e)
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def call_service(self, service: str, payload: dict[str, Any], *, return_response: bool = False) -> Any:
        domain, srv = service.split("/")
        async with self.session.post(  # type: ignore[union-attr]
            f"{self.base_url}/api/services/{domain}/{srv}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            json=payload,
            ssl=self._ssl_ctx(),
            params={"return_response": ""} if return_response else None,
        ) as r:
            r.raise_for_status()
            return await r.json()

    async def close(self) -> None:
        if self._ws:
            await self._ws.close()
        if self.session:
            await self.session.close()
