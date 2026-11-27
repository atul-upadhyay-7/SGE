# Firebase Realtime Database exporter

The demo viewer app (web/mobile, signed in with a Google account) reads
Firebase Realtime Database (RTDB) directly instead of calling the BMS API.
`backend/scripts/firebase_exporter.py` is the bridge: it mirrors telemetry
from Postgres into RTDB under the paths the published security rules
allow, using a service account (Admin SDK). Postgres remains the source of
truth; RTDB is a read-only mirror for viewers.

Why a service account: the published rules set `".write": false` at the
root and define no write rule under `sge/`, so no signed-in app user can
write anything. The Admin SDK bypasses the rules, which makes this
exporter the only writer, and viewer reads are limited to UIDs listed
under `members/`.

## One-time Firebase console setup

1. **Service account key.** Firebase console > Project settings >
   Service accounts > Generate new private key. Save the downloaded JSON
   as `secrets/firebase-service-account.json` in the repository root.
   The `secrets/` directory is gitignored: this file grants full access
   to the database and must never be committed or shared in chat.
2. **Database URL.** Realtime Database > Data tab: copy the URL shown
   above the tree (for a database created in Singapore it looks like
   `https://<project>-default-rtdb.asia-southeast1.firebasedatabase.app`).
3. **Member UIDs.** After a teammate signs in to the viewer app once,
   their UID appears under Authentication > Users. In Realtime Database >
   Data, add `members/<uid>` with the value `true` for each of them.
   Without this their reads are denied by the rules. The rules deny
   client writes to `members/`, so this stays a console (or Admin SDK)
   step by design.

## Run

Compose (after the one-time setup), from the repository root:

```bash
export BMS_FIREBASE_DATABASE_URL=<the URL from step 2>
docker compose --profile firebase up -d firebase-exporter
```

Local, against the compose Postgres on host port 5433:

```bash
pip install -r backend/requirements.txt
export BMS_FIREBASE_DATABASE_URL=<the URL from step 2>
export BMS_FIREBASE_CREDENTIALS=secrets/firebase-service-account.json
cd backend && python scripts/firebase_exporter.py --once --verbose
```

Verify in Realtime Database > Data: `sge/latest/<device_id>` updates while
the telemetry simulator runs, and `sge/minute/<device_id>/...` gains one
node per minute.

## Data contract

These shapes are what the security rules published in the console expect;
changing them means changing the rules too.

`sge/latest/{device_id}` (overwritten in place):

| field | meaning |
| --- | --- |
| `ts` | sample `measured_at` in epoch milliseconds (**required by the rules**) |
| `device_id` | device identifier |
| `measured_at` | ISO-8601 timestamp |
| `current` | amperes |
| `temperature` | celsius |
| `pack_voltage` | volts (omitted when the sample has none) |
| `cell_voltages` | array of per-cell volts |

`sge/minute/{device_id}/{minute_key}` (one node per minute; the key is the
minute start in epoch ms):

| field | meaning |
| --- | --- |
| `ts` | minute start in epoch ms (indexed via `.indexOn: ["ts"]`) |
| `samples` | samples stored in that minute |
| `current_avg` / `current_min` / `current_max` | amperes |
| `temperature_avg` / `temperature_min` / `temperature_max` | celsius |
| `pack_voltage_avg` | volts (omitted when no sample had one) |
| `last_measured_at` | ISO-8601 of the newest sample in the minute |

Minute aggregates are recomputed from Postgres over the whole minute every
time a new sample for that minute arrives, so late or out-of-order samples
converge to the correct values.

## Behaviour and limits

- **Live by default.** On start the exporter mirrors only samples written
  from that moment. `--from-start` (or `BMS_FIREBASE_FROM_START=true`)
  re-exports the full recorded history once; samples written while the
  exporter was down are picked up only with that flag. The mirror is a
  demo feed, not a backup.
- **Idempotent.** Node keys are deterministic, so a retry overwrites the
  same nodes. The internal watermark advances only after Firebase accepts
  a batch; a Firebase or network failure is logged and retried on the next
  poll (default every 2 s, `BMS_FIREBASE_POLL_INTERVAL_S`).
- **Never in the ingestion path.** The exporter reads Postgres and calls
  Firebase; nothing in the API or MQTT consumer calls it, so an outage
  here cannot affect data collection.
- **Spark plan.** On the free plan RTDB allows 100 simultaneous
  connections and 1 GB stored. A minute node is a few hundred bytes per
  device per minute, so a multi-hour demo of the four-pack fleet fits
  comfortably; `--from-start` over weeks of retained telemetry may not.
- **Tests.** `backend/tests/test_firebase_exporter.py` covers the payload
  shapes, the watermark semantics and the minute recompute against a real
  Postgres with a fake sink. The Admin SDK call itself is a one-line
  wrapper verified against the live project with `--once`.
