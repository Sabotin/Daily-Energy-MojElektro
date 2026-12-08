# Daily Energy for Moj Elektro
# Copyright (c) 2026 Sabotin (https://github.com/Sabotin). All rights reserved.
# Personal, non-commercial use through HACS only. Copying, modifying, sharing or reusing
# any part of this file without written permission is not allowed. See LICENSE.
"""API websocket za kartico porabim: seznam vnosov, en ukaz za posredovanje in viri merilnika v živo."""
from __future__ import annotations

from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from . import api, live, meters
from .const import DOMAIN

METER = vol.All(str, vol.Length(min=1, max=100))


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_entries)
    websocket_api.async_register_command(hass, ws_api)
    websocket_api.async_register_command(hass, ws_live_get)
    websocket_api.async_register_command(hass, ws_live_set)
    websocket_api.async_register_command(hass, ws_live_del)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/entries"})
@callback
def ws_entries(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(
        msg["id"],
        [
            {"entry_id": entry_id, "title": link.entry.title, "panel": link.panel_url}
            for entry_id, link in hass.data.get(DOMAIN, {}).items()
        ],
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/api",
        vol.Required("entry_id"): str,
        vol.Required("method"): vol.In(["GET", "POST"]),
        vol.Required("path"): vol.All(str, vol.Length(max=500)),
        vol.Optional("body"): vol.Any(None, dict, list),
        vol.Optional("meter"): vol.Any(None, str),
    }
)
@websocket_api.async_response
async def ws_api(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """api(method, path, body, meter) kartice: /api/<path> na porabim s ključem tega vnosa → {status, data}."""
    link = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if link is None:
        connection.send_error(msg["id"], "not_found", "Daily Energy entry not found")
        return
    if not api.valid_path(msg["path"]):
        connection.send_error(msg["id"], "invalid_format", "Not a porabim API path")
        return
    try:
        status, data = await api.async_call(
            hass, link, msg["method"], msg["path"], msg.get("body"), msg.get("meter"), panel=True
        )
    except TimeoutError:
        connection.send_error(msg["id"], "timeout", "porabim.com did not answer in time")
        return
    except aiohttp.ClientError:
        connection.send_error(msg["id"], "cannot_connect", "Could not reach porabim.com")
        return
    if status == 200 and msg["method"] == "GET" and msg["path"].split("?", 1)[0] == "snapshot":
        # Vsak posnetek, ki ga plošča naloži, navede merilna mesta računa: naprave mu sledijo brez dodatne zahteve
        meters.async_apply(hass, link, data)
    if status == 200 and msg["method"] == "POST" and msg["path"] == "meters/remove" and isinstance(data, dict):
        # zadnje merilno mesto je odstranil uporabnik: plošča ponudi obrazec za novo, zato vnos ostane
        if data.get("last") is True:
            link.emptied = True
    connection.send_result(msg["id"], {"status": status, "data": data})
    if 200 <= status < 300 and msg["method"] == "POST" and msg["path"] == "delete-account":
        # Izbriši račun: računa porabim ni več, zato tudi ne njegovih vnosov (Naprave in storitve, stranska vrstica, entitete)
        for entry in hass.config_entries.async_entries(DOMAIN):
            hass.async_create_task(hass.config_entries.async_remove(entry.entry_id), f"{DOMAIN} remove {entry.entry_id}")


def _link(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> api.PorabimLink | None:
    link = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if link is None or link.live is None:
        connection.send_error(msg["id"], "not_found", "Daily Energy entry not found")
        return None
    return link


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/live_get", vol.Required("entry_id"): str})
@callback
def ws_live_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Viri merilnika v živo za kartico: izbrane entitete, ali vir ima naslov in ali je povezan. Naslova nikoli."""
    if (link := _link(hass, connection, msg)) is not None:
        connection.send_result(msg["id"], link.live.get())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/live_set",
        vol.Required("entry_id"): str,
        vol.Required("meter"): METER,
        vol.Required("source"): str,
        vol.Required("sensors"): dict,
        vol.Optional("url"): str,
    }
)
@websocket_api.async_response
async def ws_live_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Shrani vir (entitete in nov naslov) in znova zažene samo njegovo povezavo. Samo skrbniki Home Assistanta."""
    if (link := _link(hass, connection, msg)) is None:
        return
    source = msg["source"]
    sensors = live.picked(hass, source, msg["sensors"]) if live.valid_source(source) else None
    if sensors is None:
        connection.send_error(msg["id"], "invalid_format", "Not allowed entities for this source")
        return
    if "url" in msg and not live.valid_url(msg["url"]):
        connection.send_error(msg["id"], "invalid_format", "Not a porabim live address")
        return
    if not await link.live.async_set(msg["meter"], source, sensors, msg.get("url")):
        connection.send_error(msg["id"], "invalid_format", "No address for this source")
        return
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/live_del",
        vol.Required("entry_id"): str,
        vol.Required("meter"): METER,
        vol.Required("source"): str,
    }
)
@websocket_api.async_response
async def ws_live_del(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Zapre povezavo vira in ga pozabi (tudi kadar ga ni). Samo skrbniki Home Assistanta."""
    if (link := _link(hass, connection, msg)) is None:
        return
    if not live.valid_source(msg["source"]):
        connection.send_error(msg["id"], "invalid_format", "Not a source")
        return
    await link.live.async_delete(msg["meter"], msg["source"])
    connection.send_result(msg["id"], {"ok": True})
