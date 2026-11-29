"""EVSE system-time helpers (EmProto / EVSEMaster clock).

The charger keeps wall-clock time as if it were in Asia/Shanghai (UTC+8,
no DST). The official app therefore sends a shifted Unix timestamp so that
``fromtimestamp(ts, Asia/Shanghai)`` equals the user's local wall clock.

Captured SET ``0x8101`` payload: ``action(1) + ts_be + zero pad → 16 bytes``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional

# China Standard Time — EVSE firmware reference zone (no DST).
EM_TZ = timezone(timedelta(hours=8))
UTC = timezone.utc


def _resolve_tz(tz: Optional[tzinfo]) -> tzinfo:
    """Home Assistant's zone when given, otherwise the system zone."""
    if tz is not None:
        return tz
    resolved = datetime.now().astimezone().tzinfo
    return resolved if resolved is not None else UTC


def date_to_em_timestamp(
    dt: Optional[datetime] = None, tz: Optional[tzinfo] = None
) -> int:
    """Encode wall-clock time in ``tz`` for the EVSE Shanghai-based clock.

    The instant is converted through UTC first. Copying the fields of a
    datetime that already carries ``tz`` would keep an hour the spring
    change skips. With no ``tz``, the system zone is used so a fixed
    snapshot of today's UTC offset is not applied to a summer date.
    """
    if dt is None:
        dt = datetime.now(UTC)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=_resolve_tz(tz))
    if tz is None:
        local = dt.astimezone()
    else:
        local = dt.astimezone(UTC).astimezone(tz)
    china_wall = local.replace(tzinfo=EM_TZ)
    return int(china_wall.timestamp())


def next_dst_transition(tz: tzinfo, after: datetime) -> Optional[datetime]:
    """First UTC instant after ``after`` where ``tz`` changes its UTC offset.

    None when the zone does not change in the next 400 days.
    """
    if after.tzinfo is None:
        after = after.replace(tzinfo=UTC)
    else:
        after = after.astimezone(UTC)
    current = after.astimezone(tz).utcoffset()
    probe = after
    limit = after + timedelta(days=400)
    day = timedelta(days=1)
    while probe < limit:
        nxt = probe + day
        if nxt > limit:
            nxt = limit
        if nxt.astimezone(tz).utcoffset() != current:
            lo, hi = probe, nxt
            while hi - lo > timedelta(seconds=1):
                mid = lo + (hi - lo) / 2
                if mid.astimezone(tz).utcoffset() != current:
                    hi = mid
                else:
                    lo = mid
            return hi.astimezone(UTC)
        probe = nxt
    return None


def em_timestamp_to_local(ts: int, tz: Optional[tzinfo] = None) -> datetime:
    """Decode an EmProto timestamp into a timezone-aware datetime in ``tz``."""
    zone = _resolve_tz(tz)
    wall = datetime.fromtimestamp(ts, EM_TZ).replace(tzinfo=None)
    local = wall.replace(tzinfo=zone).astimezone(UTC).astimezone(zone)
    offset = local.utcoffset() or timedelta(0)
    return local.astimezone(timezone(offset))
