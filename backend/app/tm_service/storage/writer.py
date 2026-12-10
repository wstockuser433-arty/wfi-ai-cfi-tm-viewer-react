import asyncio
import json
import logging
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import OperationalError, DBAPIError
from redis.asyncio import Redis

from ...db.models.alarm import AlarmRow
from ...schemas.packet import DecodedPacket
from ...db.models.packet import PacketRow
from ...db.models.parameter import ParameterRow

log = logging.getLogger(__name__)


def _is_transient_db_error(exc: Exception) -> bool:
    """Return True for errors that will resolve on retry (Postgres still starting,
    connection reset, etc.)."""
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "cannotconnectnow",
            "not yet accepting",
            "connection refused",
            "connection reset",
            "server closed the connection",
            "the database system is starting up",
            "the database system is shutting down",
        )
    )


class StorageWriter:
    def __init__(self, redis: Redis, live_stream: str = "tm.live"):
        self.redis = redis
        self.live_stream = live_stream

    async def write_live(self, packet: DecodedPacket) -> None:
        await self.redis.xadd(
            self.live_stream,
            {"data": packet.model_dump_json()},
            maxlen=10_000,
            approximate=True,
        )

    async def write_playback(self, db: AsyncSession, packet: DecodedPacket) -> None:
        # ⭐ Retry wrapper: handles transient Postgres errors mid-session
        max_retries = 5
        last_exc: Exception | None = None

        for attempt in range(1, max_retries + 1):
            try:
                await self._write_playback_inner(db, packet)
                return
            except (OperationalError, DBAPIError) as e:
                if not _is_transient_db_error(e) or attempt == max_retries:
                    raise
                last_exc = e
                log.warning(
                    "Transient DB error on write_playback (attempt %d/%d), retrying in %dms: %s",
                    attempt, max_retries, 100 * attempt, e,
                )
                await asyncio.sleep(0.1 * attempt)
                # Roll back the failed transaction so the session can be reused
                try:
                    await db.rollback()
                except Exception:
                    log.exception("db.rollback() failed; aborting retry")
                    raise

        if last_exc is not None:
            raise last_exc

    async def _write_playback_inner(self, db: AsyncSession, packet: DecodedPacket) -> None:
        row = PacketRow(
            ts=datetime.fromtimestamp(packet.timestamp, tz=timezone.utc),
            apid=packet.apid,
            subsystem=packet.subsystem,
            card=packet.card,
            hw_class=packet.hw_class,
            seq=packet.seq,
            crc_ok=packet.crc_ok,
            raw_hex=packet.raw_hex,
            payload_hex=packet.payload_hex,
            unit_id=packet.unit_id,
            unit_sub_id=packet.unit_sub_id,
            service_type=packet.service_type,
            service_subtype=packet.service_subtype,
            sub_hdr_value=packet.sub_hdr_value,
            sub_hdr_label=packet.sub_hdr_label,
        )
        db.add(row)
        await db.flush()  # get row.id

        for name, f in packet.fields.items():
            db.add(ParameterRow(
                packet_id=row.id,
                name=name,
                subsystem=packet.subsystem,
                card=packet.card,
                value_num=float(f.value) if isinstance(f.value, (int, float)) else None,
                unit=f.unit,
                status=f.status,
                raw_json=json.dumps(f.value) if not isinstance(f.value, (int, float)) else None,
            ))

            # Save alarm if out of bounds
            if f.status in ("WARN", "CRIT"):
                ltl = f.limits[0] if f.limits[0] is not None else "—"
                htl = f.limits[1] if f.limits[1] is not None else "—"
                msg = f"{packet.subsystem}/{packet.card}.{name} = {f.value}{f.unit or ''} (limits {ltl}–{htl})"
                db.add(AlarmRow(
                    ts=datetime.fromtimestamp(packet.timestamp, tz=timezone.utc),
                    severity=f.status,
                    subsystem=packet.subsystem,
                    card=packet.card,
                    param_name=name,
                    message=msg,
                    packet_id=row.id,
                ))