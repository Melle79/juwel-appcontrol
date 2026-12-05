"""DataUpdateCoordinator für die Juwel HeliaLux Cloud-Integration."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import JuwelApiError, JuwelAuthError, JuwelCloud
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, LIGHT_PRODUCT_IDS
from .traits import parse_traits

_LOGGER = logging.getLogger(__name__)


class JuwelCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Holt Geräteliste + Zustände regelmäßig aus der Cloud."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: JuwelCloud,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = client
        self.devices: dict[str, dict[str, Any]] = {}
        # Produktkataloge werden einmal geholt und behalten
        self._product_configs: dict[str, dict[str, Any] | None] = {}
        # Aus /device nachgeschlagene IDs je localDeviceId. Einmal zugeordnet
        # bleibt es dabei - auch wenn das Geraet spaeter umbenannt wird.
        self._cloud_ids: dict[str, str] = {}
        # Geraete ohne ID nur einmal als Warnung melden, nicht bei jeder Abfrage
        self._reported_unresolved: set[str] = set()

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            settings = await self.client.get_settings()
        except JuwelAuthError as err:
            raise UpdateFailed(f"Anmeldung ungültig: {err}") from err
        except JuwelApiError as err:
            raise UpdateFailed(str(err)) from err

        # Profile (Tageskurven) – ohne sie funktioniert der Rest trotzdem
        try:
            presets = await self.client.get_presets()
        except JuwelApiError as err:
            _LOGGER.debug("Profile nicht abrufbar: %s", err)
            presets = []

        feeder_presets: list[dict[str, Any]] | None = None

        devices = await self._resolve_cloud_ids(settings.get("devices", []))

        result: dict[str, dict[str, Any]] = {}
        for dev in devices:
            cid = dev.get("cloudDeviceId")
            if not cid:
                key = dev.get("localDeviceId") or dev.get("name") or "?"
                if key not in self._reported_unresolved:
                    self._reported_unresolved.add(key)
                    _LOGGER.warning(
                        "Geraet %s hat keine cloudDeviceId (weder in /settings noch "
                        "eindeutig in /device) und wird uebersprungen",
                        dev.get("name"),
                    )
                continue
            self.devices[cid] = dev
            try:
                state = await self.client.get_state(cid)
            except JuwelApiError as err:
                _LOGGER.warning("Zustand von %s nicht abrufbar: %s", dev.get("name"), err)
                state = {"connected": False}
            product_id = dev.get("productId") or ""
            if product_id not in self._product_configs:
                self._product_configs[product_id] = await self.client.get_product_config(
                    product_id
                )
            product = self._product_configs[product_id]

            if (product or {}).get("deviceTypeId") == "feeder" and feeder_presets is None:
                feeder_presets = await self.client.get_feeder_presets()

            result[cid] = {
                "feeder_presets": feeder_presets or [],
                "info": dev,
                "state": state,
                "product": product,
                "traits": parse_traits(product),
                "is_light": (product or {}).get("deviceTypeId") == "light"
                or product_id in LIGHT_PRODUCT_IDS,
                "presets": presets,
                "active_preset": _active_preset(dev, state, presets),
            }
        return result

    async def _resolve_cloud_ids(
        self, devices: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Fehlende cloudDeviceId ergänzen: erst gemerkte IDs, dann `/device`.

        `/settings` bleibt die Hauptquelle. `/device` wird nur abgefragt,
        solange einem Gerät noch die ID fehlt.
        """
        devices = [
            {**dev, "cloudDeviceId": self._cloud_ids[dev["localDeviceId"]]}
            if not dev.get("cloudDeviceId") and dev.get("localDeviceId") in self._cloud_ids
            else dev
            for dev in devices
        ]
        if all(dev.get("cloudDeviceId") for dev in devices):
            return devices
        try:
            cloud_devices = await self.client.get_devices()
        except JuwelApiError as err:
            # Beim ersten Abruf lieber neu versuchen als ohne Entitaeten starten
            if self.data is None:
                raise UpdateFailed(f"Geraeteliste nicht abrufbar: {err}") from err
            _LOGGER.debug("Geraeteliste /device nicht abrufbar: %s", err)
            return devices
        devices = _fill_cloud_ids(devices, cloud_devices)
        for dev in devices:
            if dev.get("cloudDeviceId") and dev.get("localDeviceId"):
                self._cloud_ids[dev["localDeviceId"]] = dev["cloudDeviceId"]
        return devices


def _cloud_id(cloud_dev: dict[str, Any]) -> str | None:
    return cloud_dev.get("cloudDeviceId") or cloud_dev.get("id")


def _norm_name(name: Any) -> str:
    return str(name or "").strip().casefold()


def _fill_cloud_ids(
    devices: list[dict[str, Any]], cloud_devices: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fehlende cloudDeviceId aus `/device` ergänzen (Rückfallweg).

    `/device` kennt keine localDeviceId, darum in zwei Durchgängen:
    1. Produkt und Name, aber nur wenn das Paar auf beiden Seiten eindeutig ist.
    2. Was übrig bleibt, nur über das Produkt - und nur, wenn je Produkt auf
       beiden Seiten genau ein Gerät offen ist (z. B. nach Umbenennen).
    Uneindeutiges wird nicht geraten, sondern bleibt ohne ID.
    """
    known = {dev["cloudDeviceId"] for dev in devices if dev.get("cloudDeviceId")}
    free = [c for c in cloud_devices if _cloud_id(c) and _cloud_id(c) not in known]
    open_idx = [i for i, dev in enumerate(devices) if not dev.get("cloudDeviceId")]
    found: dict[int, str] = {}

    # 1. Produkt + Name, beidseitig eindeutig
    def key(d: dict[str, Any]) -> tuple[Any, str]:
        return d.get("productId"), _norm_name(d.get("name"))

    for i in open_idx:
        k = key(devices[i])
        same_dev = [j for j in open_idx if key(devices[j]) == k]
        same_cloud = [c for c in free if key(c) == k]
        if len(same_dev) == 1 and len(same_cloud) == 1:
            found[i] = _cloud_id(same_cloud[0])
            free.remove(same_cloud[0])

    # 2. Übrige je Produkt, nur 1:1
    rest = [i for i in open_idx if i not in found]
    for i in rest:
        product = devices[i].get("productId")
        same_dev = [j for j in rest if devices[j].get("productId") == product]
        same_cloud = [c for c in free if c.get("productId") == product]
        if len(same_dev) == 1 and len(same_cloud) == 1:
            found[i] = _cloud_id(same_cloud[0])
            free.remove(same_cloud[0])
            _LOGGER.debug(
                "cloudDeviceId fuer %s nur ueber das Produkt zugeordnet (Name in /device: %s)",
                devices[i].get("name"),
                same_cloud[0].get("name"),
            )

    return [
        {**dev, "cloudDeviceId": found[i]} if i in found else dev
        for i, dev in enumerate(devices)
    ]


def _active_preset(
    info: dict[str, Any], state: dict[str, Any], presets: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Aktives Profil ermitteln: active_preset (Slot) -> presetId -> /presets."""
    slot = state.get("active_preset")
    if slot is None:
        return None
    preset_id = None
    for entry in info.get("presetSlotInfo") or []:
        if entry.get("slotId") == slot:
            preset_id = str(entry.get("presetId"))
            break
    if preset_id is None:
        return None
    for preset in presets:
        if str(preset.get("id")) == preset_id:
            return preset
    return None
