"""Synthetic broker fixtures and a local server. No IQ Option connection."""

import asyncio
import time
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from aiohttp import web

from nsl_iqoption.protocol import dumps, loads

FIXTURE = loads((Path(__file__).parent / "fixtures/initialization.json").read_text())


class FakeBroker:
    def __init__(self):
        self.login_status = 200
        self.login_response = {"code": "success", "ssid": "synthetic-session-token"}
        self.balances = [
            {"id": 10, "type": 4, "currency": "USD", "amount": "100.00"},
            {"id": 20, "type": 1, "currency": "USD", "amount": "50.00"},
        ]
        self.catalog = deepcopy(FIXTURE)
        self.order_action = "accept"
        self.debit_balance_on_order = False
        self.orders = []
        self.candle_response = None
        self.full_candle_pages = False
        self.history = []
        self.open_positions = []
        self.requests = []
        self.auth_ok = True
        self.object_acknowledgements = False
        self.user_id = 123
        self.reject_v4 = False
        self.reversed_catalog_window = False
        self.server_time_ms = None
        self.sockets = set()
        self.tasks = set()
        self.disconnects = 0

    async def start(self):
        app = web.Application()
        app.router.add_post("/login", self.login)
        app.router.add_post("/logout", self.logout)
        app.router.add_get("/ws", self.websocket)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.http_url = f"http://127.0.0.1:{port}"
        self.ws_url = f"ws://127.0.0.1:{port}/ws"

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        for ws in list(self.sockets):
            await ws.close()
        await self.runner.cleanup()

    async def login(self, request):
        await request.json()
        return web.Response(
            text=dumps(self.login_response),
            status=self.login_status,
            content_type="application/json",
        )

    async def logout(self, request):
        return web.json_response({"success": True})

    async def reply(self, ws, name, msg, request_id=""):
        await ws.send_str(dumps({"name": name, "msg": msg, "request_id": request_id}))

    async def balance_event(
        self, balance_id: int, amount: Decimal, *, event="internal-billing.balance-changed"
    ):
        balance = next(item for item in self.balances if item["id"] == balance_id)
        balance["amount"] = str(amount)
        for ws in tuple(self.sockets):
            await self.reply(ws, event, {"id": balance_id, "amount": amount})

    def position(self, order, broker_id="10001", *, closed=True):
        body = order["msg"]["body"]
        return {
            "external_id": int(broker_id),
            "user_balance_id": body["user_balance_id"],
            "instrument_type": "turbo-option" if body["option_type_id"] == 3 else "binary-option",
            "active_id": body["active_id"],
            "direction": body["direction"],
            "invest": body["price"],
            "expiration_time": body["expired"] * 1000,
            "status": "closed" if closed else "open",
            "request_id": order["request_id"],
            "close_profit": "1.85",
            "pnl": "0.85",
        }

    async def delayed_ack(self, ws, request_id):
        await asyncio.sleep(0.15)
        if not ws.closed:
            await self.reply(ws, "option", {"id": 10001}, request_id)

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.add(ws)
        try:
            async for frame in ws:
                envelope = loads(frame.data)
                self.requests.append(envelope)
                rid = envelope.get("request_id", "")
                outer = envelope["name"]
                if outer in ("authenticate", "ssid"):
                    await self.reply(ws, "authenticated", self.auth_ok, rid)
                    await self.reply(ws, "timeSync", self.server_time_ms or int(time.time() * 1000))
                elif outer == "subscribeMessage":
                    await self.reply(
                        ws,
                        "result",
                        {"success": True} if self.object_acknowledgements else True,
                        rid,
                    )
                elif outer == "sendMessage":
                    name = envelope["msg"]["name"]
                    body = envelope["msg"].get("body", {})
                    if self.object_acknowledgements:
                        await self.reply(ws, "result", {"success": True}, rid)
                    if name == "core.get-profile":
                        await self.reply(
                            ws, "profile", {"result": {"user_id": self.user_id, "group_id": 1}}, rid
                        )
                    elif name == "get-balances":
                        await self.reply(ws, "balances", self.balances, rid)
                    elif name == "get-candles":
                        size = body["size"]
                        end = body["to"] // size * size
                        count = body["count"] if self.full_candle_pages else 1
                        candles = {
                            "candles": [
                                {
                                    "from": start,
                                    "to": start + size,
                                    "open": "1.10",
                                    "close": "1.12",
                                    "max": "1.13",
                                    "min": "1.09",
                                    "volume": 12,
                                }
                                for start in range(end - count * size, end, size)
                            ]
                        }
                        await self.reply(
                            ws,
                            "candles",
                            self.candle_response if self.candle_response is not None else candles,
                            rid,
                        )
                    elif name == "get-initialization-data":
                        if self.reject_v4 and envelope["msg"]["version"] == "4.0":
                            await self.reply(
                                ws,
                                "result",
                                {"success": False, "message": "version not supported"},
                                rid,
                            )
                        else:
                            catalog = deepcopy(self.catalog)
                            if self.reversed_catalog_window:
                                catalog["binary"]["actives"]["76"]["schedule"].append(
                                    [2_000_000_300, 2_000_000_200]
                                )
                            await self.reply(ws, "initialization-data", catalog, rid)
                    elif name == "trading-settings.get-trading-group-params":
                        await self.reply(
                            ws,
                            "trading-group-params",
                            {"commissions": [{"active_id": 76, "value": 15}]},
                            rid,
                        )
                    elif name == "portfolio.get-positions":
                        rows = [
                            row
                            for row in self.open_positions
                            if row["user_balance_id"] == body["user_balance_id"]
                            and row["instrument_type"] in body["instrument_types"]
                        ]
                        await self.reply(ws, "positions", {"positions": rows}, rid)
                    elif name == "portfolio.get-history-positions":
                        rows = [
                            p
                            for p in self.history
                            if str(p["user_balance_id"]) == str(body["user_balance_id"])
                        ]
                        await self.reply(
                            ws,
                            "history-positions",
                            {"positions": rows[body["offset"] : body["offset"] + body["limit"]]},
                            rid,
                        )
                    elif name == "binary-options.open-option":
                        self.orders.append(envelope)
                        broker_id = 10000 + len(self.orders)
                        if self.order_action == "close":
                            await ws.close()
                        elif self.order_action == "reject":
                            await self.reply(
                                ws,
                                "result",
                                {
                                    "success": False,
                                    "message": "invalid expiration synthetic-password synthetic-session-token",
                                },
                                rid,
                            )
                        elif self.order_action == "reject_with_id":
                            await self.reply(
                                ws,
                                "option",
                                {
                                    "id": 10001,
                                    "isSuccessful": False,
                                    "message": "invalid expiration",
                                },
                                rid,
                            )
                        elif self.order_action == "timeout":
                            await self.reply(ws, "result", True, rid)
                        elif self.order_action == "malformed_ack":
                            await self.reply(ws, "option", {"id": "bad-identifier"}, rid)
                        elif self.order_action == "settle_first":
                            await self.reply(
                                ws, "position-changed", self.position(envelope, str(broker_id)), ""
                            )
                            await self.reply(ws, "option", {"id": broker_id}, rid)
                        elif self.order_action == "late":
                            task = asyncio.create_task(self.delayed_ack(ws, rid))
                            self.tasks.add(task)
                            task.add_done_callback(self.tasks.discard)
                        else:
                            if self.debit_balance_on_order:
                                balance_id = body["user_balance_id"]
                                balance = next(
                                    item for item in self.balances if item["id"] == balance_id
                                )
                                await self.balance_event(
                                    balance_id, Decimal(balance["amount"]) - Decimal(body["price"])
                                )
                            await self.reply(ws, "result", True, rid)
                            await self.reply(ws, "option", {"id": broker_id}, rid)
        finally:
            self.sockets.discard(ws)
            self.disconnects += 1
        return ws
