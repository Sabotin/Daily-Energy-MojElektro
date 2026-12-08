# Daily Energy for Moj Elektro
# Copyright (c) 2026 Sabotin (https://github.com/Sabotin). All rights reserved.
# Personal, non-commercial use through HACS only. Copying, modifying, sharing or reusing
# any part of this file without written permission is not allowed. See LICENSE.
"""Samo za razvoj: vnos Daily Energy z danim ključem za dostop in ključem za osvežitev, brez prijave na porabim.com.

Zapiše vnos v .storage/core.config_entries mape Home Assistanta, preden se ta zažene (ko teče, bi ga prepisal). Drug
vnos te integracije v datoteki zamenja, druge vnose pusti. Zaženite ga s Pythonom okolja, v katerem teče Home Assistant:

    python scripts/dev_entry.py --config <mapa> --access <ključ> --refresh <ključ za osvežitev> [--expires-in 3600]

Nato Home Assistant z lokalnim porabim (vsi naslovi, tudi povezave merilnika v živo):

    DAILY_ENERGY_PORABIM=http://localhost:8787 hass -c <mapa>

Integracija mora biti v <mapa>/custom_components/daily_energy_mojelektro (povezava na mapo repozitorija).
"""
from __future__ import annotations

import argparse
import inspect
import json
from pathlib import Path
import time
from types import MappingProxyType

from homeassistant.config_entries import STORAGE_VERSION, STORAGE_VERSION_MINOR, ConfigEntry

DOMAIN = "daily_energy_mojelektro"
KEY = "core.config_entries"


def entry(access: str, refresh: str, expires_in: int, account: str) -> dict:
    """Vnos, kot ga naredi prijava (config_flow.async_oauth_create_entry): različica 3, račun porabim kot unique id."""
    kwargs = {
        "domain": DOMAIN,
        "version": 3,
        "minor_version": 1,
        "source": "user",
        "title": "Porabim",
        "unique_id": account,
        "data": {
            "auth_implementation": DOMAIN,
            "token": {
                "access_token": access,
                "refresh_token": refresh,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "expires_at": time.time() + expires_in,
                "account": account,
            },
        },
        "options": {"sidebar": True},
        "discovery_keys": MappingProxyType({}),
    }
    # podvnosi so od Home Assistanta 2025.2 (2024.12 jih ne pozna)
    if "subentries_data" in inspect.signature(ConfigEntry.__init__).parameters:
        kwargs["subentries_data"] = None
    return ConfigEntry(**kwargs).as_dict()


def main() -> None:
    parser = argparse.ArgumentParser(description="Samo za razvoj: vnos Daily Energy z danima ključema pred zagonom Home Assistanta.")
    parser.add_argument("--config", required=True, help="mapa Home Assistanta (v njej .storage)")
    parser.add_argument("--access", required=True, help="ključ za dostop do porabim")
    parser.add_argument("--refresh", required=True, help="ključ za osvežitev")
    parser.add_argument(
        "--expires-in",
        type=int,
        default=3600,
        help="sekunde do poteka ključa za dostop, kot jih ve vnos (0: potekel, osveži se ob zagonu)",
    )
    parser.add_argument("--account", default="ha:dev", help="račun porabim (unique id vnosa)")
    args = parser.parse_args()

    path = Path(args.config) / ".storage" / KEY
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
    else:
        stored = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR, "key": KEY, "data": {"entries": []}}
    entries = [e for e in stored["data"].get("entries", []) if e.get("domain") != DOMAIN]
    new = entry(args.access, args.refresh, args.expires_in, args.account)
    entries.append(new)
    stored["data"]["entries"] = entries
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stored, indent=2, default=str), encoding="utf-8")
    print(f"Wrote entry {new['entry_id']} ({args.account}) to {path}; other entries kept: {len(entries) - 1}")
    print("Stop Home Assistant before running this; start it with DAILY_ENERGY_PORABIM=http://localhost:<port>")


if __name__ == "__main__":
    main()
