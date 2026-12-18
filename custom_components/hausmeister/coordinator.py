"""DataUpdateCoordinator für Hausmeister."""
from __future__ import annotations

import asyncio
import logging
import math
from contextlib import suppress
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BASELINE_DAYS,
    CONF_SENSITIVITY,
    CONF_UPDATE_INTERVAL,
    CONF_WATCHED_SENSORS,
    DEFAULT_BASELINE_DAYS,
    DEFAULT_SENSITIVITY,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    STORE_VERSION,
)
from .engine import HausmeisterEngine, Insight, storage_caps

_LOGGER = logging.getLogger(__name__)

SAVE_DEBOUNCE_SECONDS = 30


def _setting(entry: ConfigEntry, key: str, default):
    """Optionen schlagen Konfiguration — Optionen lassen sich live ändern."""
    return entry.options.get(key, entry.data.get(key, default))


class HausmeisterCoordinator(DataUpdateCoordinator[dict[str, Insight]]):
    """Koordiniert die Analyse aller überwachten Sensoren."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.watched: list[str] = list(_setting(entry, CONF_WATCHED_SENSORS, []))
        interval_seconds = max(
            5, int(_setting(entry, CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        )
        baseline_days = max(
            1, int(_setting(entry, CONF_BASELINE_DAYS, DEFAULT_BASELINE_DAYS))
        )
        max_baseline, trend = storage_caps(interval_seconds, baseline_days)
        self.engine = HausmeisterEngine(
            sensitivity=float(
                _setting(entry, CONF_SENSITIVITY, DEFAULT_SENSITIVITY)
            ),
            baseline_days=baseline_days,
            max_baseline_samples=max_baseline,
            trend_samples=trend,
        )
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}_{entry.entry_id}")
        self._store_task: asyncio.Task | None = None
        self._memory_loaded = False
        self._shutdown_started = False
        self._unsub_stop = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval_seconds),
        )
        # Baseline beim Entladen (Reload, Deinstallieren) und beim HA-Stop sichern.
        entry.async_on_unload(self.async_shutdown)
        self._unsub_stop = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_handle_stop
        )

    async def _async_update_data(self) -> dict[str, Insight]:
        """Alle überwachten Sensoren lesen und analysieren."""
        if not self._memory_loaded:
            await self._async_load_memory()

        now = dt_util.now()  # lokale Zeit: Baseline-Buckets sind Tageszeit-Buckets
        snapshots: list[tuple[str, float, str, str]] = []
        for entity_id in self.watched:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                continue
            try:
                value = float(state.state)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(value):
                continue
            snapshots.append(
                (
                    entity_id,
                    value,
                    state.attributes.get("friendly_name", entity_id),
                    state.attributes.get("unit_of_measurement", ""),
                )
            )

        insights: dict[str, Insight] = {}
        if snapshots:
            insights = await self.hass.async_add_executor_job(
                self._analyze_snapshots, snapshots, now
            )
            self._schedule_store_save()
        return insights

    def _analyze_snapshots(
        self, snapshots: list[tuple[str, float, str, str]], now
    ) -> dict[str, Insight]:
        """Analyse im Executor — ein Job für alle Sensoren statt einer pro Sensor."""
        return {
            entity_id: self.engine.analyze(
                entity_id, value, now, friendly_name=friendly_name, unit=unit
            )
            for entity_id, value, friendly_name, unit in snapshots
        }

    async def async_apply_options(self, entry: ConfigEntry) -> None:
        """Optionsänderungen live übernehmen, ohne die Baseline zu verlieren."""
        new_watched = list(_setting(entry, CONF_WATCHED_SENSORS, []))
        if new_watched != self.watched:
            # Sensor-Liste hat sich geändert: Entitäten müssen neu aufgebaut
            # werden (die Baseline wird beim Entladen gesichert und beim
            # erneuten Setup aus dem Store geladen).
            await self.hass.config_entries.async_reload(entry.entry_id)
            return

        self.entry = entry
        self.engine.sensitivity = float(
            _setting(entry, CONF_SENSITIVITY, DEFAULT_SENSITIVITY)
        )
        interval_seconds = max(
            5, int(_setting(entry, CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        )
        baseline_days = max(
            1, int(_setting(entry, CONF_BASELINE_DAYS, DEFAULT_BASELINE_DAYS))
        )
        max_baseline, trend = storage_caps(interval_seconds, baseline_days)
        self.engine.baseline_days = baseline_days
        self.engine.resize(
            max_baseline_samples=max_baseline, trend_samples=trend
        )
        self.update_interval = timedelta(seconds=interval_seconds)

        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Persistenz über HA-Neustarts (Baseline + Anomalie-Streaks)
    # ------------------------------------------------------------------

    async def _async_load_memory(self) -> None:
        self._memory_loaded = True
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 — kaputter Store darf die Integration nicht blockieren
            _LOGGER.exception("Hausmeister-Baseline konnte nicht geladen werden")
            return
        if data:
            self.engine.import_memory(data)

    def _schedule_store_save(self) -> None:
        if self._store_task and not self._store_task.done():
            self._store_task.cancel()
        self._store_task = self.hass.async_create_task(self._async_store_save())

    async def _async_store_save(self) -> None:
        try:
            await asyncio.sleep(SAVE_DEBOUNCE_SECONDS)
            await self._store.async_save(self.engine.export_memory())
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Hausmeister-Baseline konnte nicht gespeichert werden")

    async def async_flush_store(self) -> None:
        """Ausstehende Debounce-Speicherung sofort ausführen."""
        task = self._store_task
        self._store_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if not self._memory_loaded:
            return
        try:
            await self._store.async_save(self.engine.export_memory())
        except Exception:
            _LOGGER.exception("Hausmeister-Baseline konnte nicht gespeichert werden")

    async def _async_handle_stop(self, _event: Event) -> None:
        self._unsub_stop = None
        await self.async_shutdown()

    async def async_shutdown(self) -> None:
        """Vor dem Entladen: Baseline sichern und Timer aufräumen."""
        if self._shutdown_started:
            return
        self._shutdown_started = True
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        await self.async_flush_store()
        await super().async_shutdown()
