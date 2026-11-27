"""Firebase Realtime Database exporter for live BMS telemetry.

Why this exists
---------------
The demo viewer app (web/mobile, signed in with Google) reads Firebase
Realtime Database directly. The published database rules deny every client
write (``".write": false`` at the root, no write rule under ``sge/``), so
the only writer is this exporter, which authenticates with a service
account through the Firebase Admin SDK and therefore bypasses the security
rules. Postgres stays the source of truth; RTDB is a read-only mirror for
viewers, which is why a failure here never affects ingestion.

Data contract (must match the rules published in the Firebase console)
----------------------------------------------------------------------
For every device that produced new samples the exporter maintains:

* ``sge/latest/{device_id}`` - the newest sample, overwritten in place.
  The rules require a ``ts`` child (epoch milliseconds), which is the
  sample's ``measured_at``.
* ``sge/minute/{device_id}/{minute_key}`` - one node per minute, keyed by
  the minute start in epoch milliseconds. The node carries the same value
  in its ``ts`` field, which the rules index (``.indexOn: ["ts"]``).
  Aggregates are recomputed from Postgres for the whole minute on every
  update, so late or out-of-order samples converge to the correct values
  instead of drifting.

Viewer reads are gated by ``members/{uid} == true`` in the rules; adding
member UIDs is a console step documented in ``docs/FIREBASE_EXPORTER.md``
and is deliberately not this script's job.

Freshness vs. history
---------------------
The exporter tracks a high-watermark on ``telemetry_samples.id`` in memory.
By default it starts at the current maximum, i.e. it mirrors live traffic
from the moment it starts. ``--from-start`` re-exports the full recorded
history (every stored minute is recomputed once). Samples written to
Postgres while the exporter is down are picked up on the next start only
with ``--from-start``; the mirror is a demo feed, not a backup.

Failure semantics
-----------------
The watermark advances only after Firebase has accepted the batch, so a
Firebase or network error means the same rows are recomputed and resent on
the next poll - every write is idempotent, repeating it is safe. A
Postgres error is logged and retried on the next tick. Neither failure
mode touches the ingestion path, which never calls this code.

Usage
-----
Compose (service is behind the ``firebase`` profile, see docker-compose.yml)::

    BMS_FIREBASE_DATABASE_URL=https://<project>-default-rtdb.asia-southeast1.firebasedatabase.app \
        docker compose --profile firebase up -d firebase-exporter

Local, against the compose Postgres on host port 5433::

    pip install -r backend/requirements.txt
    export BMS_FIREBASE_DATABASE_URL=https://<project>-default-rtdb.asia-southeast1.firebasedatabase.app
    export BMS_FIREBASE_CREDENTIALS=secrets/firebase-service-account.json
    python scripts/firebase_exporter.py --once --verbose

The service-account JSON grants full database access. Keep it under
``secrets/`` (gitignored) and never commit it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logger = logging.getLogger("firebase_exporter")

# Same default as app.core.config.Settings.database_url: the compose
# Postgres published on host port 5433.
DEFAULT_DATABASE_URL = "postgresql+asyncpg://bms:bms@localhost:5433/bms"
DEFAULT_POLL_INTERVAL_S = 2.0
# Matches the root node in the published RTDB rules.
DEFAULT_ROOT = "sge"
# Relative to the repository root when run locally; the compose service
# mounts the same file at /run/secrets/.
DEFAULT_CREDENTIALS_PATH = "secrets/firebase-service-account.json"

# Floats are rounded to the same precision the ingestion repository stores
# (_ROUND there), so the mirror never shows more digits than the source.
_ROUND = 6

# Which (device, minute) pairs gained samples since the watermark. One row
# per pair regardless of sample count, so a 1 Hz burst costs one recompute.
NEW_WORK_SQL = text(
    """
    SELECT DISTINCT device_id, date_trunc('minute', measured_at) AS minute_start
    FROM telemetry_samples
    WHERE id > :watermark
    ORDER BY device_id, minute_start
    """
)

WATERMARK_SQL = text("SELECT coalesce(max(id), 0) FROM telemetry_samples")

# Latest sample per device. ``id`` breaks measured_at ties deterministically
# so two samples in the same microsecond cannot flap between polls.
LATEST_SQL = text(
    """
    SELECT device_id, measured_at, pack_voltage, current, temperature,
           cell_voltages
    FROM telemetry_samples
    WHERE device_id = :device_id
    ORDER BY measured_at DESC, id DESC
    LIMIT 1
    """
)

# Aggregates over the whole stored minute, not just the new rows: a minute
# node must equal the truth in Postgres no matter when the exporter (re)runs.
MINUTE_SQL = text(
    """
    SELECT count(*)          AS samples,
           avg(current)      AS current_avg,
           min(current)      AS current_min,
           max(current)      AS current_max,
           avg(temperature)  AS temperature_avg,
           min(temperature)  AS temperature_min,
           max(temperature)  AS temperature_max,
           avg(pack_voltage) AS pack_voltage_avg,
           max(measured_at)  AS last_measured_at
    FROM telemetry_samples
    WHERE device_id = :device_id
      AND measured_at >= :minute_start
      AND measured_at <  :minute_start + interval '1 minute'
    """
)


def _configure_event_loop() -> None:
    """asyncpg needs the selector loop on Windows (Proactor lacks add_reader)."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def epoch_ms(value: datetime) -> int:
    """Whole milliseconds since the epoch; the ``ts`` the rules require."""
    return int(value.timestamp() * 1000)


def minute_key(minute_start: datetime) -> str:
    """RTDB node key for a minute: its start in epoch ms as a string.

    Deterministic, so re-exporting a minute overwrites the same node instead
    of accumulating duplicates (a push key would).
    """
    return str(epoch_ms(minute_start))


def _round_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), _ROUND)


def _drop_nones(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove keys with None values.

    RTDB has no null-valued node: a None in an update payload deletes the
    child, which would erase e.g. ``pack_voltage_avg`` from a minute that
    previously had one. Absent keys simply keep their previous value.
    """
    return {key: value for key, value in payload.items() if value is not None}


def latest_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """One telemetry row mapped to the ``sge/latest/{device_id}`` document."""
    return _drop_nones(
        {
            # ``ts`` is required by the published rules' .validate clause.
            "ts": epoch_ms(row["measured_at"]),
            "device_id": row["device_id"],
            "measured_at": row["measured_at"].isoformat(),
            "current": _round_or_none(row["current"]),
            "temperature": _round_or_none(row["temperature"]),
            "pack_voltage": _round_or_none(row["pack_voltage"]),
            "cell_voltages": row["cell_voltages"],
        }
    )


def minute_payload(minute_start: datetime, agg: Mapping[str, Any]) -> dict[str, Any]:
    """One aggregate row mapped to a ``sge/minute/{device_id}/{key}`` node."""
    return _drop_nones(
        {
            # Same value as the node key, kept as a field so viewers can
            # sort/filter on the indexed ``ts``.
            "ts": epoch_ms(minute_start),
            "samples": int(agg["samples"]),
            "current_avg": _round_or_none(agg["current_avg"]),
            "current_min": _round_or_none(agg["current_min"]),
            "current_max": _round_or_none(agg["current_max"]),
            "temperature_avg": _round_or_none(agg["temperature_avg"]),
            "temperature_min": _round_or_none(agg["temperature_min"]),
            "temperature_max": _round_or_none(agg["temperature_max"]),
            "pack_voltage_avg": _round_or_none(agg["pack_voltage_avg"]),
            "last_measured_at": agg["last_measured_at"].isoformat(),
        }
    )


def build_updates(
    latest_rows: Mapping[str, Mapping[str, Any]],
    minute_aggs: Mapping[tuple[str, datetime], Mapping[str, Any]],
    *,
    root: str = DEFAULT_ROOT,
) -> dict[str, dict[str, Any]]:
    """Assemble one multi-path update payload for the RTDB root reference.

    A single ``update()`` call applies every path atomically as far as
    clients observe it, so a viewer never sees a new ``latest`` pointing at
    a minute node that does not exist yet.
    """
    updates: dict[str, dict[str, Any]] = {}
    for device_id, row in latest_rows.items():
        updates[f"{root}/latest/{device_id}"] = latest_payload(row)
    for (device_id, minute_start), agg in minute_aggs.items():
        key = minute_key(minute_start)
        updates[f"{root}/minute/{device_id}/{key}"] = minute_payload(minute_start, agg)
    return updates


class Sink(Protocol):
    """What the export loop needs from a write target (real or fake)."""

    async def write(self, updates: Mapping[str, Mapping[str, Any]]) -> None: ...


class FirebaseSink:
    """The one place firebase_admin is imported, so the rest of the module
    (and its unit tests) never need the package installed."""

    def __init__(self, credentials_path: str, database_url: str) -> None:
        try:
            import firebase_admin
            from firebase_admin import credentials, db
        except ImportError as exc:  # pragma: no cover - exercised by hand
            raise SystemExit(
                "firebase-admin is not installed. Run "
                "`pip install -r backend/requirements.txt` first."
            ) from exc
        if not os.path.isfile(credentials_path):
            raise SystemExit(
                f"Service account file not found: {credentials_path}\n"
                "Firebase console > Project settings > Service accounts > "
                "Generate new private key, save it there (see "
                "docs/FIREBASE_EXPORTER.md)."
            )
        cred = credentials.Certificate(credentials_path)
        firebase_admin.initialize_app(cred, {"databaseURL": database_url})
        self._reference = db.reference()

    async def write(self, updates: Mapping[str, Mapping[str, Any]]) -> None:
        if not updates:
            return
        # The Admin SDK is blocking; keep it off the event loop.
        await asyncio.to_thread(self._reference.update, dict(updates))


@dataclass
class ExportState:
    """In-memory high-watermark plus counters for the run summary."""

    watermark: int = 0
    polls: int = 0
    recomputes: int = 0  # (device, minute) pairs recomputed and written
    latest_writes: int = 0
    firebase_errors: int = 0
    db_errors: int = 0


async def export_once(
    engine: AsyncEngine,
    sink: Sink,
    state: ExportState,
    *,
    root: str = DEFAULT_ROOT,
) -> int:
    """Mirror every sample newer than the watermark. Returns pairs written.

    Raises whatever the sink raises; the caller decides whether the
    watermark may advance (it must not on failure).
    """
    async with engine.connect() as conn:
        rows = (
            (await conn.execute(NEW_WORK_SQL, {"watermark": state.watermark}))
            .mappings()
            .all()
        )
        new_watermark = int((await conn.execute(WATERMARK_SQL)).scalar_one())
        if not rows:
            state.watermark = new_watermark
            return 0

        devices = sorted({row["device_id"] for row in rows})
        latest_rows: dict[str, Mapping[str, Any]] = {}
        for device_id in devices:
            latest_rows[device_id] = (
                await conn.execute(LATEST_SQL, {"device_id": device_id})
            ).mappings().one()

        minute_aggs: dict[tuple[str, datetime], Mapping[str, Any]] = {}
        for row in rows:
            pair = (row["device_id"], row["minute_start"])
            minute_aggs[pair] = (
                await conn.execute(
                    MINUTE_SQL,
                    {"device_id": pair[0], "minute_start": pair[1]},
                )
            ).mappings().one()

    updates = build_updates(latest_rows, minute_aggs, root=root)
    await sink.write(updates)
    # Only after the write succeeded: resending the same rows is idempotent,
    # skipping them would silently lose a minute.
    state.watermark = new_watermark
    state.recomputes += len(minute_aggs)
    state.latest_writes += len(latest_rows)
    return len(minute_aggs)


async def _run(args: argparse.Namespace) -> int:
    credentials_path = args.credentials
    database_url = args.database_url
    firebase_url = args.firebase_database_url

    sink = FirebaseSink(credentials_path, firebase_url)
    engine = create_async_engine(database_url, pool_size=2, max_overflow=0)

    state = ExportState()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(__import__("signal"), sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    try:
        if args.from_start:
            state.watermark = 0
            logger.info("Backfilling from the first stored sample (--from-start)")
        else:
            async with engine.connect() as conn:
                state.watermark = int(
                    (await conn.execute(WATERMARK_SQL)).scalar_one()
                )
            logger.info(
                "Mirroring live traffic only (watermark=%d); "
                "--from-start re-exports history",
                state.watermark,
            )

        while not stop.is_set():
            state.polls += 1
            try:
                written = await export_once(engine, sink, state, root=args.root)
                if written:
                    logger.info(
                        "Exported %d minute node(s) and latest for watermark %d",
                        written,
                        state.watermark,
                    )
            except Exception as exc:  # noqa: BLE001 - logged and retried
                state.firebase_errors += 1
                logger.warning(
                    "Export failed (will retry next poll): %s", exc
                )
            if args.once:
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=args.poll_interval)
            except asyncio.TimeoutError:
                pass
    finally:
        await engine.dispose()

    logger.info(
        "Stopped after %d poll(s): %d minute write(s), %d latest write(s), "
        "%d error(s)",
        state.polls,
        state.recomputes,
        state.latest_writes,
        state.firebase_errors,
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("BMS_DATABASE_URL", DEFAULT_DATABASE_URL),
        help="Postgres DSN; env BMS_DATABASE_URL",
    )
    parser.add_argument(
        "--firebase-database-url",
        default=os.environ.get("BMS_FIREBASE_DATABASE_URL"),
        help="RTDB URL from the Firebase console; env BMS_FIREBASE_DATABASE_URL",
    )
    parser.add_argument(
        "--credentials",
        default=os.environ.get("BMS_FIREBASE_CREDENTIALS", DEFAULT_CREDENTIALS_PATH),
        help="Service account JSON path; env BMS_FIREBASE_CREDENTIALS",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("BMS_FIREBASE_POLL_INTERVAL_S", DEFAULT_POLL_INTERVAL_S)),
        help="Seconds between polls; env BMS_FIREBASE_POLL_INTERVAL_S",
    )
    parser.add_argument(
        "--root",
        default=os.environ.get("BMS_FIREBASE_ROOT", DEFAULT_ROOT),
        help="RTDB root node; must match the published rules",
    )
    parser.add_argument(
        "--from-start",
        action="store_true",
        default=os.environ.get("BMS_FIREBASE_FROM_START", "").lower()
        in {"1", "true", "yes"},
        help="Re-export all stored history instead of only new samples",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single export pass and exit (smoke test)",
    )
    parser.add_argument("--verbose", action="store_true", help="Debug logging")
    args = parser.parse_args(argv)
    if not args.firebase_database_url:
        parser.error(
            "--firebase-database-url (or BMS_FIREBASE_DATABASE_URL) is required; "
            "copy it from the Firebase console Realtime Database tab"
        )
    if args.poll_interval <= 0:
        parser.error("--poll-interval must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _configure_event_loop()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
