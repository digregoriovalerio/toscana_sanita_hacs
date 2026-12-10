"""Toscana Sanità integration for Home Assistant."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import asin, cos, radians, sin, sqrt
from typing import Any, Iterator, Protocol, Self

import httpx
from homeassistant.components.calendar import CalendarEvent
from pydantic import BaseModel, Field, field_validator, model_validator

from .const import (
    DEFEAULT_ZONE_INFO,
    LOGGER,
    SERVICE_CUP_ONLINE,
    SERVICE_ZEROCODE,
)
from .cup.commands import cerca_appuntamenti
from .zerocode.client import ZeroCodeClient
from .zerocode.commands import ZeroCodeSearchFilter, search
from .zerocode.data.search import SearchRequest

FIRST_TIME = time(tzinfo=DEFEAULT_ZONE_INFO)
LAST_TIME = time(23, 59, 59, 999999, tzinfo=DEFEAULT_ZONE_INFO)

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
EARTH_RADIUS_KM = 6371.0

LOCATION_OVERRIDES = {
    "[106]-PB Distretto Citta Nuova Piombino": "Via Giovanni Lerario, 57025 Piombino LI",
    "[107]-POL-COLLE VAL D'ELSA": "Viale Marco Polo 25, 53034 Colle di Val d'Elsa SI",
    "[108]-PO SANSEPOLCRO": "Viale Galileo Galilei 101, 52037 Sansepolcro AR",
    "[109]-GAVORRANO PRESIDIO": "Via Giacomo Matteotti 33, 58023 Gavorrano GR",
}


class SearchFilter(BaseModel):
    """Filter criteria to narrow down appointment search results.

    All the fields are optional, but the bounds must be consistent:
    a `first_*` value must never be after the corresponding `last_*`
    value, and `address` and `range_in_km` must be set together.
    """

    first_date: date | None = None
    last_date: date | None = None
    first_time: time | None = None
    last_time: time | None = None
    address: str | None = None
    range_in_km: int | None = Field(default=None, gt=0)

    @field_validator("address")
    @classmethod
    def _normalize_address(cls, value: str | None) -> str | None:
        """Trim whitespace and discard blank addresses."""
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def _validate_bounds(self) -> Self:
        """Ensure the filter bounds are consistent."""
        if (
            self.first_date is not None
            and self.last_date is not None
            and self.first_date > self.last_date
        ):
            raise ValueError("first_date must not be after last_date")
        if (
            self.first_time is not None
            and self.last_time is not None
            and self.first_time > self.last_time
        ):
            raise ValueError("first_time must not be after last_time")
        if (self.address is None) != (self.range_in_km is None):
            raise ValueError("address and range_in_km must be set together")
        return self

    @classmethod
    def from_config(cls, data: Mapping[str, Any]) -> SearchFilter | None:
        """Build a filter from a config entry mapping.

        Only the keys matching the model fields are considered, so
        the mapping can contain unrelated keys. Absent, None or
        blank values are ignored: when no filter is set at all,
        None is returned and no filtering is applied.
        """
        values = {
            field: value
            for field in cls.model_fields
            if (value := data.get(field)) not in (None, "")
        }
        return cls(**values) if values else None

    def to_zerocode_filters(self) -> ZeroCodeSearchFilter:
        """Map the time bounds to the ZeroCode API search filters."""
        return ZeroCodeSearchFilter(
            start_time=(
                self.first_time.strftime("%H:%M") if self.first_time is not None else "00:00"
            ),
            end_time=(self.last_time.strftime("%H:%M") if self.last_time is not None else "24:00"),
        )

    def _time_filter(
        self,
        start: time | None = None,
        end: time | None = None,
        first: time | None = None,
        last: time | None = None,
    ) -> bool:
        """Check that the event times lie within the filter bounds."""
        first = FIRST_TIME if first is None else first
        last = LAST_TIME if last is None else last
        return (start is None or first <= start) and (end is None or end < last)

    def _date_filter(
        self,
        start: date | None = None,
        end: date | None = None,
        first: date | None = None,
        last: date | None = None,
    ) -> bool:
        if first and start and first > start:
            return False
        if last and end and end > last:
            return False
        return True

    def _distance_filter(self, start_address: str, target_address: str, range_in_km: int) -> bool:
        """Check that the event address is within range of the target."""
        if range_in_km <= 0:
            return True
        new_start_address, start_lon, start_lat = _geocode(start_address)
        new_target_address, target_lon, target_lat = _geocode(target_address)
        if new_start_address is None or new_target_address is None:
            LOGGER.warning(
                f"Cannot geocode '{start_address}' or '{target_address}': keeping the event"
            )
            return True
        distance = _haversine_km((start_lon, start_lat), (target_lon, target_lat))
        LOGGER.debug(
            f"Distance between '{start_address}' and '{target_address}': {distance:.1f} km"
        )
        return distance <= range_in_km

    def apply(self, event: CalendarEvent) -> bool:
        """Check that an event matches the search filter."""
        start_dt = event.start if isinstance(event.start, datetime) else None
        end_dt = event.end if isinstance(event.end, datetime) else None
        if not self._time_filter(
            start=start_dt.time() if start_dt is not None else None,
            end=end_dt.time() if end_dt is not None else None,
            first=self.first_time,
            last=self.last_time,
        ):
            return False
        if not self._date_filter(
            start=start_dt.date() if start_dt is not None else event.start,
            end=end_dt.date() if end_dt is not None else event.end,
            first=self.first_date,
            last=self.last_date,
        ):
            return False
        if (
            event.location
            and self.address
            and not self._distance_filter(
                event.location,
                self.address,
                self.range_in_km or 0,
            )
        ):
            return False
        return True


@lru_cache(maxsize=256)
def _geocode(address: str) -> tuple[str | None, float, float]:
    """Geocode an address with OpenStreetMap Nominatim.

    Results (including failures) are cached, so the service is
    queried at most once per unique address.
    """
    try:
        response = httpx.get(
            NOMINATIM_SEARCH_URL,
            params={"q": address, "format": "json", "limit": 1},
            headers={"User-Agent": "toscana_sanita Home Assistant custom component"},
            timeout=10,
        )
        response.raise_for_status()
        results = response.json()
    except (httpx.HTTPError, ValueError) as e:
        LOGGER.warning(f"Geocoding of '{address}' failed: {e}")
        return None, 0.0, 0.0
    if not isinstance(results, list) or not results:
        LOGGER.warning(f"Geocoding of '{address}' returned no result")
        return None, 0.0, 0.0
    first = results[0]
    return (
        first.get("display_name", address),
        float(first["lat"]),
        float(first["lon"]),
    )


def _haversine_km(origin: tuple[float, float], destination: tuple[float, float]) -> float:
    """Return the great-circle distance in km between two points."""
    lat1, lon1 = origin
    lat2, lon2 = destination
    lat1, lon1, lat2, lon2 = (
        radians(lat1),
        radians(lon1),
        radians(lat2),
        radians(lon2),
    )
    return (
        2
        * EARTH_RADIUS_KM
        * asin(
            sqrt(sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2)
        )
    )


class Platform(Protocol):
    @staticmethod
    def get(service: str) -> Platform:
        if service == SERVICE_ZEROCODE:
            return Zerocode()
        elif service == SERVICE_CUP_ONLINE:
            return CUPOnline()
        else:
            LOGGER.error(f"Unknown value: {service}")
            raise ValueError(service)

    def validate(self, cf: str, nre: str | list[str], **kwargs) -> None:
        list(self.search(cf, nre, **kwargs))

    def search(
        self,
        cf: str,
        nre: str | list[str],
        search_filter: SearchFilter | None = None,
        **kwargs,
    ) -> Iterator[CalendarEvent]: ...


class Zerocode(Platform):
    @staticmethod
    def data_to_event(data: dict[str, Any]) -> CalendarEvent:
        start_time = datetime.strptime(
            f"{data['availability']['day']} {data['queue_remote_item']['time']}",
            "%Y-%m-%d %H:%M",
        ).replace(tzinfo=DEFEAULT_ZONE_INFO)
        name = data["enterprise"]["title_enterprise"]
        address = (
            f"{data['enterprise']['address']} - "
            f"{data['enterprise']['provincia']}, "
            f"{data['enterprise']['regione']}"
        )
        return CalendarEvent(
            summary=f"{name} {address}",
            start=start_time,
            end=start_time + timedelta(minutes=30),
            location=address,
            uid=f"{data['enterprise']['sys_id']} {start_time}",
        )

    def search(
        self,
        cf: str,
        nre: str | list[str],
        search_filter: SearchFilter | None = None,
        **kwargs,
    ) -> Iterator[CalendarEvent]:
        nres = [value.strip() for value in ([nre] if isinstance(nre, str) else nre)]
        search_req = SearchRequest(tax_code=cf, nre=nres, phone_number=kwargs["phone"])
        filters = (
            search_filter.to_zerocode_filters()
            if search_filter is not None
            else ZeroCodeSearchFilter()
        )
        with ZeroCodeClient() as client:
            for e, a, i in search(client, search_req, filters):
                event = self.data_to_event(
                    {
                        "enterprise": e.model_dump(),
                        "availability": a.model_dump(),
                        "queue_remote_item": i.model_dump(),
                    }
                )
                if not search_filter or search_filter.apply(event):
                    yield event


class CUPOnline(Platform):
    @staticmethod
    def data_to_event(data: dict[str, Any]) -> CalendarEvent:
        place = data["unita"]["sede"]
        start_time = datetime.strptime(
            f"{data['dataAppuntamento']} {data['oraAppuntamento']}",
            "%Y%m%d %H:%M",
        ).replace(tzinfo=DEFEAULT_ZONE_INFO)
        address = (
            f"{place['indirizzoSede']} - {place['capSede']}, "
            f"{place['nomeComuneSede']} ({place['provinciaSede']})"
        )
        address = LOCATION_OVERRIDES.get(place["descSede"], address)
        new_address, _, _ = _geocode(address)
        if new_address is not None:
            address = new_address
        summary = (
            re.sub(r"^\[\d+\]-", "", place["descSede"])
            + f" ({place['zona']['macrozona']['descrizioneMacrozona']})"
        )
        return CalendarEvent(
            summary=summary,
            start=start_time,
            end=start_time + timedelta(minutes=data["durata"]),
            location=address,
            description="\n".join(
                (f"[{s['codiceNomenclatoreRegionale']}] {s['descrizioneNomenclatoreRegionale']}")
                for s in (data.get("listaPrestazioni") or {}).get("prestazione", [])
            ),
            uid=f"{place['idSede']} {start_time}",
        )

    def search(
        self,
        cf: str,
        nre: str | list[str],
        search_filter: SearchFilter | None = None,
        **kwargs,
    ) -> Iterator[CalendarEvent]:
        if not isinstance(nre, str):
            LOGGER.error("CUP Online supports only a single NRE")
            raise ValueError(nre)
        for a in cerca_appuntamenti(cf, nre.strip(), kwargs["team"]):
            event = self.data_to_event(a.model_dump())
            if not search_filter or search_filter.apply(event):
                yield event
