"""Tests for the Firebase RTDB exporter (scripts/firebase_exporter.py).

The payload shaping and batching are pure and run without Postgres or the
firebase package. The export loop itself runs against the test database
with a fake sink, because the only Firebase-specific part (the Admin SDK
``update`` call) is a one-line wrapper verified by hand against the real
project; everything that can drift - the SQL, the watermark semantics, the
idempotent recompute - is covered here.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.core.config import get_settings
from app.db.database import SessionLocal
from app.repositories.device_repository import DeviceRepository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from scripts import firebase_exporter as fx

# --------------------------------------------------------------------------
# Pure payload shaping (no database, no firebase)
# --------------------------------------------------------------------------


def test_minute_key_is_minute_start_in_epoch_ms():
    start = datetime(2026, 11, 27, 10, 30, 0, tzinfo=UTC)
    assert fx.minute_key(start) == str(int(start.timestamp() * 1000))
    # Seconds never leak into the key: the caller passes date_trunc output.
    assert fx.minute_key(start) == "1795775400000"


def test_latest_payload_carries_the_required_ts_and_drops_nulls():
    measured = datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC)
    payload = fx.latest_payload(
        {
            "device_id": "PACK-EV-04",
            "measured_at": measured,
            "current": 1.23456789,
            "temperature": 31.25,
            "pack_voltage": None,
            "cell_voltages": [4.05, 4.04, 4.06],
        }
    )
    # The published rules validate hasChildren(['ts']).
    assert payload["ts"] == int(measured.timestamp() * 1000)
    assert payload["device_id"] == "PACK-EV-04"
    assert payload["measured_at"] == "2026-11-27T10:30:05+00:00"
    assert payload["current"] == 1.234568  # same precision as ingestion
    assert payload["cell_voltages"] == [4.05, 4.04, 4.06]
    # None would delete the node in RTDB; the key must be absent instead.
    assert "pack_voltage" not in payload


def test_minute_payload_matches_indexed_contract():
    start = datetime(2026, 11, 27, 10, 30, 0, tzinfo=UTC)
    last = datetime(2026, 11, 27, 10, 30, 59, tzinfo=UTC)
    payload = fx.minute_payload(
        start,
        {
            "samples": 58,
            "current_avg": 2.0,
            "current_min": 1.0,
            "current_max": 3.0,
            "temperature_avg": 30.5,
            "temperature_min": 29.9,
            "temperature_max": 31.1,
            "pack_voltage_avg": None,
            "last_measured_at": last,
        },
    )
    # ``ts`` is the field the rules index (.indexOn) and equals the key.
    assert payload["ts"] == int(start.timestamp() * 1000)
    assert payload["samples"] == 58
    assert payload["last_measured_at"] == "2026-11-27T10:30:59+00:00"
    assert "pack_voltage_avg" not in payload


def test_build_updates_uses_rule_paths_and_custom_root():
    measured = datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC)
    start = datetime(2026, 11, 27, 10, 30, 0, tzinfo=UTC)
    updates = fx.build_updates(
        {"PACK-EV-04": {
            "device_id": "PACK-EV-04",
            "measured_at": measured,
            "current": 1.0,
            "temperature": 30.0,
            "pack_voltage": 12.1,
            "cell_voltages": [4.0],
        }},
        {("PACK-EV-04", start): {
            "samples": 1,
            "current_avg": 1.0,
            "current_min": 1.0,
            "current_max": 1.0,
            "temperature_avg": 30.0,
            "temperature_min": 30.0,
            "temperature_max": 30.0,
            "pack_voltage_avg": 12.1,
            "last_measured_at": measured,
        }},
    )
    assert set(updates) == {
        "sge/latest/PACK-EV-04",
        f"sge/minute/PACK-EV-04/{fx.minute_key(start)}",
    }
    staging = fx.build_updates({}, {}, root="sge_staging")
    assert staging == {}


def test_parse_args_requires_the_rtdb_url(monkeypatch):
    for var in ("BMS_FIREBASE_DATABASE_URL", "BMS_FIREBASE_FROM_START"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(SystemExit):
        fx.parse_args([])
    args = fx.parse_args(["--firebase-database-url", "https://x.firebaseio.app"])
    assert args.firebase_database_url == "https://x.firebaseio.app"
    assert args.root == "sge"
    assert args.from_start is False
    with pytest.raises(SystemExit):
        fx.parse_args(
            ["--firebase-database-url", "https://x.firebaseio.app",
             "--poll-interval", "0"]
        )


def test_parse_args_reads_environment(monkeypatch):
    monkeypatch.setenv("BMS_FIREBASE_DATABASE_URL", "https://env.firebaseio.app")
    monkeypatch.setenv("BMS_FIREBASE_FROM_START", "true")
    args = fx.parse_args([])
    assert args.firebase_database_url == "https://env.firebaseio.app"
    assert args.from_start is True


# --------------------------------------------------------------------------
# Export loop against the test database, with a fake sink
# --------------------------------------------------------------------------


class FakeSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    async def write(self, updates) -> None:
        if self.fail:
            raise RuntimeError("firebase unreachable")
        self.calls.append(dict(updates))


async def _register(device_id: str) -> None:
    async with SessionLocal() as session:
        await DeviceRepository(session).create(
            device_id=device_id,
            name="firebase exporter test",
            cell_count=3,
            sampling_frequency_hz=1.0,
            status="active",
        )
        await session.commit()


async def _insert_sample(
    engine, device_id: str, message_id: str, measured_at: datetime,
    current: float, temperature: float,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO telemetry_samples
                    (device_id, message_id, measured_at, pack_voltage,
                     current, temperature, cell_voltages)
                VALUES
                    (:device_id, :message_id, :measured_at, 12.15,
                     :current, :temperature, CAST(:cells AS jsonb))
                """
            ),
            {
                "device_id": device_id,
                "message_id": message_id,
                "measured_at": measured_at,
                "current": current,
                "temperature": temperature,
                "cells": json.dumps([4.05, 4.04, 4.06]),
            },
        )


async def _current_max_id(engine) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(fx.WATERMARK_SQL)).scalar_one())


@pytest.fixture
async def exporter_env(require_db):
    """A registered device and an engine at the exporter's starting point."""
    device_id = f"FBX_{uuid4().hex[:8]}"
    await _register(device_id)
    engine = create_async_engine(get_settings().database_url)
    try:
        yield device_id, engine
    finally:
        await engine.dispose()


async def test_first_export_writes_latest_and_minutes(exporter_env) -> None:
    device_id, engine = exporter_env
    state = fx.ExportState(watermark=await _current_max_id(engine))
    minute_a = datetime(2026, 11, 27, 10, 30, 0, tzinfo=UTC)
    await _insert_sample(engine, device_id, f"{device_id}-1",
                         datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC), 1.0, 30.0)
    await _insert_sample(engine, device_id, f"{device_id}-2",
                         datetime(2026, 11, 27, 10, 30, 55, tzinfo=UTC), 3.0, 31.0)
    await _insert_sample(engine, device_id, f"{device_id}-3",
                         datetime(2026, 11, 27, 10, 31, 2, tzinfo=UTC), 2.0, 30.5)

    sink = FakeSink()
    written = await fx.export_once(engine, sink, state)

    assert written == 2  # two (device, minute) pairs
    assert len(sink.calls) == 1
    updates = sink.calls[0]
    latest = updates[f"sge/latest/{device_id}"]
    assert latest["ts"] == int(
        datetime(2026, 11, 27, 10, 31, 2, tzinfo=UTC).timestamp() * 1000
    )
    agg_a = updates[f"sge/minute/{device_id}/{fx.minute_key(minute_a)}"]
    assert agg_a["samples"] == 2
    assert agg_a["current_avg"] == 2.0
    assert agg_a["current_min"] == 1.0
    assert agg_a["current_max"] == 3.0
    assert agg_a["temperature_max"] == 31.0
    assert state.watermark == await _current_max_id(engine)


async def test_no_new_rows_is_a_noop(exporter_env) -> None:
    device_id, engine = exporter_env
    state = fx.ExportState(watermark=await _current_max_id(engine))
    await _insert_sample(engine, device_id, f"{device_id}-1",
                         datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC), 1.0, 30.0)
    sink = FakeSink()
    await fx.export_once(engine, sink, state)

    assert await fx.export_once(engine, sink, state) == 0
    assert len(sink.calls) == 1  # nothing written twice


async def test_late_sample_recomputes_the_whole_minute(exporter_env) -> None:
    device_id, engine = exporter_env
    state = fx.ExportState(watermark=await _current_max_id(engine))
    minute = datetime(2026, 11, 27, 10, 30, 0, tzinfo=UTC)
    await _insert_sample(engine, device_id, f"{device_id}-1",
                         datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC), 1.0, 30.0)
    sink = FakeSink()
    await fx.export_once(engine, sink, state)

    # A sample for the same minute arrives after the minute was exported.
    await _insert_sample(engine, device_id, f"{device_id}-2",
                         datetime(2026, 11, 27, 10, 30, 40, tzinfo=UTC), 3.0, 31.0)
    await fx.export_once(engine, sink, state)

    agg = sink.calls[-1][f"sge/minute/{device_id}/{fx.minute_key(minute)}"]
    # Recomputed from Postgres over the full minute, not incremented.
    assert agg["samples"] == 2
    assert agg["current_avg"] == 2.0


async def test_sink_failure_does_not_advance_the_watermark(exporter_env) -> None:
    device_id, engine = exporter_env
    watermark = await _current_max_id(engine)
    state = fx.ExportState(watermark=watermark)
    await _insert_sample(engine, device_id, f"{device_id}-1",
                         datetime(2026, 11, 27, 10, 30, 5, tzinfo=UTC), 1.0, 30.0)

    with pytest.raises(RuntimeError, match="firebase unreachable"):
        await fx.export_once(engine, FakeSink(fail=True), state)
    assert state.watermark == watermark

    # The retry after the failure sends the same idempotent update.
    sink = FakeSink()
    await fx.export_once(engine, sink, state)
    assert f"sge/latest/{device_id}" in sink.calls[0]
