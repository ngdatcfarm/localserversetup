"""CFarm Local Server - Main Application."""

import asyncio
import logging
import os
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.templating import Jinja2Templates

from src.server.routes import cameras_router, ptz_router, recording_router
from src.server.routes.preset_automation import router as preset_automation_router
from src.server.routes.auth import router as auth_router
from src.server.routes.iot import router as iot_router
from src.server.routes.snapshots import router as snapshots_router
from src.server.routes.devices import router as devices_router
from src.server.routes.sensors import router as sensors_router
from src.server.routes.ev_sensors import router as ev_sensors_router
from src.server.routes.automation import router as automation_router
from src.server.routes.firmware import router as firmware_router
from src.server.routes.farm import router as farm_router
from src.server.routes.farm_extended import router as farm_extended_router
from src.server.routes.medication_aliases import router as medication_aliases_router
from src.server.routes.notifications import router as notifications_router
from src.server.routes.bats import router as bats_router
from src.server.routes.equipment import router as equipment_router
from src.server.routes.mq_tare import router as mq_tare_router
from src.iot.mq_tare_service import mq_tare_service
from src.server.routes.sync import router as sync_router
from src.server.routes.database import router as database_router
from src.sync.sync_service import sync_service

from src.cameras.stream.mjpeg_stream import router as stream_router, setup_mjpeg
from src.cameras.capture.camera_manager import camera_manager
from src.services.storage.config_service import ConfigService
from src.services.storage.recording_service import recording_service
from src.services.storage.snapshot_service import snapshot_service
from src.iot.mqtt_client import mqtt_client
from src.iot.mqtt_listener import mqtt_listener
from src.iot.device_service import device_service
from src.iot.automation_service import automation_service
from src.iot.alert_service import alert_service
from src.iot.notification_service import notification_service
from src.iot.vaccine_notification_service import vaccine_notification_service
from src.iot.care_notification_service import care_notification_service
from src.iot.weight_notification_service import weight_notification_service
from src.iot.ai_logic_service import ai_logic_service
from src.iot.inverter_service import inverter_service
from src.iot.cf_relay import cf_relay
from src.iot.brooder_service import brooder_controller, zone_controller, heater_controller
from src.server.routes.ml import router as ml_router
from src.server.routes.ai_logic import router as ai_logic_router
from src.server.routes.ml_dataset import router as ml_dataset_router
from src.server.routes.ml_training import router as ml_training_router
from src.server.routes.density import router as density_router
from src.server.routes.ai_detection import router as ai_detection_router
from src.server.routes.dataset_capture import router as dataset_capture_router
from src.server.routes.capture_scheduler_routes import router as capture_scheduler_router
from src.server.routes.chat import router as chat_router
from src.server.routes.cycle_snapshots import router as cycle_snapshots_router
from src.iot.cycle_snapshot_service import start_snapshot_scheduler
from src.server.routes.terminal import router as terminal_router
from src.server.routes.inverter import router as inverter_router
from src.server.routes.brooder import router as brooder_router
from src.server.routes.brooder_profiles import router as brooder_profiles_router
from src.server.routes.dimmer import router as dimmer_router
from src.server.routes.security import router as security_router
from src.server.routes.relay_bind import router as relay_bind_router
from src.server.routes.admin import router as admin_router
from src.server.routes.plans import router as plans_router
from src.security.security_service import security_service, set_main_event_loop
from src.services.database.db import db
from src.server.session_store import SessionStore

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# Initialize
BASE_DIR = Path(__file__).resolve().parent.parent.parent
config_service = ConfigService(str(BASE_DIR / "config" / "cameras.yaml"))

# Daily rotating ERROR-only log file (logs/errors_YYYY-MM-DD.log).
# Attached after BASE_DIR is defined so the path is computed from the
# project root rather than the current working directory.
from src.utils.error_log import attach_daily_error_log
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
attach_daily_error_log(logging.getLogger(), LOG_DIR)

app = FastAPI(
    title="CFarm Local Server",
    description="Local-first IoT hub for camera, sensor, and device management",
    version="0.10.0"
)

# Background task handle
_offline_check_task = None
_snapshot_task = None
_manifest_estimator_task = None
_ambient_feed_task = None
_dimmer_task = None

#: How often the outdoor EV-Sensor is polled and published to the MANIFEST
#: feedforward. Deliberately far slower than the 4 s heater tick — the
#: quantity being tracked is weather, not a setpoint, and polling the
#: database from inside the control loop would be the only way to make it
#: faster, which is not a trade worth making.
AMBIENT_POLL_S = 120


async def _offline_check_loop():
    """Background task: check for offline devices every 60 seconds.

    Threshold 180s = 3× ESP32 HEARTBEAT_INTERVAL_MS (60s).
    Lower values cause false positives — broker roundtrip + processing
    jitter can push a heartbeat past the timeout between checks.
    """
    while True:
        await asyncio.sleep(60)
        try:
            newly_offline = await device_service.check_offline(timeout_seconds=180)
            for d in newly_offline:
                logger.warning(f"Device offline: {d['device_code']} ({d['name']})")
        except Exception as e:
            logger.error(f"Offline check error: {e}")


def _check_no_peer_src_server_main() -> None:
    """Layer 5 of the 5-layer single-instance guard (2026-09-26).

    Refuse to start if any OTHER process is already running this app
    module. Without this, a developer running `python -m uvicorn
    src.server.main:app --port 8002` while guardian.py's uvicorn is
    still alive produces TWO MQTT subscribers → twin rows in
    brooder_power_history, oscillating heater commands.

    Detection: walk the process table (psutil) for any process whose
    command line contains 'src.server.main' AND whose PID is not ours.
    If found, exit hard — the cost of running dupes is data corruption,
    far worse than the inconvenience of an explicit SystemExit.

    (was WMIC until 2026-11-25: Win11 26200 removed wmic.exe, so the old
    path hit FileNotFoundError on EVERY start and fail-opens silently —
    the guard was off for ~2 weeks. Ported to psutil like guardian.py
    commit 4cb9bb1.)

    Allow override via CFARM_ALLOW_MULTI_INSTANCE=1 (dev escape hatch).
    """
    if os.environ.get("CFARM_ALLOW_MULTI_INSTANCE", "").strip() in ("1", "true", "yes"):
        logger.warning(
            "CFARM_ALLOW_MULTI_INSTANCE=1 set — skipping src.server.main "
            "peer-check. DO NOT use this in production."
        )
        return

    my_pid = os.getpid()
    peers = []
    try:
        import psutil
    except ImportError as e:
        # psutil missing — fail OPEN (allow startup), same policy as the
        # old WMIC path: a missing dependency shouldn't take down the
        # whole stack; the other 4 layers still protect the failure mode.
        logger.warning(
            "src.server.main peer-check: psutil unavailable (%s) — "
            "allowing startup. Other single-instance layers still apply.",
            e,
        )
        return

    try:
        # Find all PYTHON processes whose command line references
        # src.server.main. Both `python` and `pythonw` are valid launchers
        # — but the name filter is mandatory: the old WMIC query matched
        # ANY process (verified 25/11: bash shells whose command TEXT
        # mentions src.server.main were listed as peers, which with
        # SystemExit(2) would refuse a legitimate guardian restart).
        # Name pattern follows guardian.py: python3.12 / pythonw3.12.
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmdline = proc.info["cmdline"] or []
            except (psutil.NoSuchProcess, psutil.AccessDenied,
                    psutil.ZombieProcess):
                continue
            if not (proc.info["name"] or "").lower().startswith("python"):
                continue
            # Match per-argument substring: `python -m uvicorn
            # src.server.main:app` arrives as a distinct argv element,
            # equivalent to the old `CommandLine like '%...%'` but immune
            # to quoting differences.
            if not any("src.server.main" in arg for arg in cmdline):
                continue
            if proc.info["pid"] != my_pid:
                peers.append((
                    proc.info["pid"],
                    proc.info["name"] or "?",
                    " ".join(cmdline),
                ))
    except Exception as e:
        logger.warning("src.server.main peer-check error: %s — allowing startup", e)
        return

    if peers:
        peer_desc = "; ".join(
            f"PID={pid} name={name} cmd={cmd[:120]}..."
            for pid, name, cmd in peers[:5]
        )
        logger.critical(
            "STARTUP REFUSED: %d other src.server.main process(es) already "
            "running (%s). The cost of duplicates is data corruption "
            "(twin rows in brooder_power_history + oscillating heater "
            "commands). Refusing to start. Stop the peer process(es) "
            "first, or set CFARM_ALLOW_MULTI_INSTANCE=1 for a dev "
            "override.",
            len(peers), peer_desc,
        )
        # Hard exit — data corruption is worse than the inconvenience of
        # a refused startup. SystemExit is caught by uvicorn and surfaces
        # cleanly in supervisor logs.
        raise SystemExit(2)


@app.on_event("startup")
async def startup_event():
    """Startup: connect DB, MQTT, then start cameras."""
    global _offline_check_task

    # Layer 5: refuse startup if a peer src.server.main process is alive.
    # Must run BEFORE we touch DB / MQTT / cameras — by the time MQTT
    # connects, the broker has already delivered every telemetry to the
    # peer and our handlers will write twin rows.
    _check_no_peer_src_server_main()

    config = config_service.load_config()

    # 1. Connect to TimescaleDB (retry up to 60 times, 5s apart — DB in Docker may need ~2min)
    db_config = config.get("database", {})
    db.configure(db_config if db_config else {
        "host": "localhost",
        "port": 5432,
        "database": "cfarm_local",
        "user": "cfarm",
        "password": "cfarm_local_2026",
    })
    for _db_attempt in range(60):
        await db.connect()
        if db.pool is not None:
            break
        logger.warning("DB not ready, retrying in 5s... (%d/60)", _db_attempt + 1)
        await asyncio.sleep(5)
    if db.pool is None:
        logger.error("DB connection failed after 60 attempts — app running WITHOUT database")

    # 1b. Load PLUS TIME tuning weights from DB (hot-reloadable singleton,
    #     migration 095). Must come BEFORE brooder_controller.start() so the
    #     first compute_power_plus_time call sees the operator-approved values
    #     instead of falling back to module defaults.
    try:
        from src.iot.brooder_service import load_plus_time_tuning_from_db
        await load_plus_time_tuning_from_db()
    except Exception as e:
        logger.error("PLUS TIME tuning load failed (using module defaults): %s", e)

    # 1c. Load MANIFEST tuning weights from DB (singleton, migration 100).
    #     Same ordering constraint as PLUS TIME above — the first
    #     compute_power_manifest call must see the operator's values, not
    #     module defaults.
    try:
        from src.iot.brooder_service import load_manifest_tuning_from_db
        await load_manifest_tuning_from_db()
    except Exception as e:
        logger.error("MANIFEST tuning load failed (using module defaults): %s", e)

    # 1d. Load THERMAL tuning weights from DB (singleton, migration 126).
    #     Same ordering constraint — the first compute_power_thermal call
    #     must see the operator's values, not module defaults.
    try:
        from src.iot.brooder_service import load_thermal_tuning_from_db
        await load_thermal_tuning_from_db()
    except Exception as e:
        logger.error("THERMAL tuning load failed (using module defaults): %s", e)

    # 2. Connect to local MQTT broker
    mqtt_config = config.get("mqtt", {})
    if mqtt_config:
        mqtt_client.configure(mqtt_config)
    else:
        mqtt_client.configure_local_default()
    # Capture the running event loop BEFORE connect() so MQTT sync callbacks
    # can schedule coroutines on it via mqtt_client.schedule_coroutine().
    # Without this, BrooderController._tick_pid / _tick_zone_pid (which are
    # scheduled via asyncio.create_task inside sync _on_telemetry handlers
    # invoked by paho-mqtt's IO thread) silently fail with "no running
    # event loop" and the PID never runs.
    mqtt_client.set_main_loop(asyncio.get_running_loop())
    mqtt_client.connect()

    # 3. Start MQTT listener (processes ESP32 messages → DB)
    mqtt_listener.start()
    mqtt_listener.start_queue_processor()
    # Outdoor EV-Sensor topics must be known before the first reading
    # arrives, otherwise the opening packets fall into the `sensor_data`
    # write path. Refreshed again on every device create/edit.
    await mqtt_listener.refresh_ev_topic_cache()
    # Lighting brains route their /sensor payload to a separate ingest
    # branch (_store_dimmer_reading), so their topics need the same
    # treatment. Refreshed again on every device create/edit.
    await mqtt_listener.refresh_dimmer_topic_cache()

    # 4. Start background services
    _offline_check_task = asyncio.create_task(_offline_check_loop())
    logger.info("Device offline detection started (every 60s)")

    # 4z. MANIFEST anchor observer (every 5 min).
    #     Walks each zone's anchor toward its real balance point using
    #     observed temperature error — the operator's hand-trimming loop,
    #     closed. It replaces the offline estimator that ran here until
    #     2026-10-01: that one regressed dT/dt over recorded history and
    #     reported 79% for zone 49, where the operator's own trimming found
    #     ~52%, and 79% drove the zone to 33.4 °C against a 32.4 setpoint.
    #     The regression's slope averaged day with night and PLUS TIME with
    #     MANIFEST, so it described no real operating regime.
    #
    #     It writes only brooder_zone_anchor, never a manual anchor, and
    #     only while MANIFEST actually owns the zone. It never touches
    #     heater output directly — the control law does that.
    global _manifest_estimator_task
    from src.iot.brooder_service import _manifest_tuning
    from src.iot.manifest_observer import observer_loop
    _manifest_estimator_task = asyncio.create_task(
        observer_loop(_manifest_tuning)
    )
    logger.info("MANIFEST estimator started (every 5 min, anchor only)")

    # 4z-1. Outdoor ambient feed (every 2 min). Feeds the MANIFEST
    #      anchor's feedforward bias — and, right now, nothing else,
    #      because amb_gain_pct_per_c ships at 0.0. The pipe exists so
    #      brooder_ambient_log can accumulate 2-4 weeks of matched-hour
    #      evidence for deciding whether the gain is ever worth turning
    #      on; the old `P* = 393.2 - 11.7*T_ambient` coefficient was fit
    #      on 44 points that were one daily curve repeated three times
    #      and is rejected (see src/iot/ambient_feedforward.py).
    #
    #      Kept out of the 4 s control tick on purpose. The bias is a
    #      plain synchronous add inside a non-awaitable per-heater read,
    #      so the only way to feed it from the tick would be to await a DB
    #      query there — putting database latency in the control path for a
    #      number that changes on the scale of the weather. 120 s is far
    #      finer than the process it measures.
    async def ambient_loop():
        from src.iot.ev_sensor_service import ev_sensor_service
        from src.iot.brooder_service import _manifest_tuning
        while True:
            try:
                await asyncio.sleep(AMBIENT_POLL_S)
                a = await ev_sensor_service.get_current_ambient()
                if a is None:
                    # A dead or absent EV node is normal, not an error.
                    # Publishing None means "no correction", which is the
                    # safe direction: zones run on their anchor alone.
                    heater_controller.set_ambient(None)
                    continue
                # The 7-day reference is only worth its query once the
                # gain is non-zero. At the shipped 0.0 the bias collapses
                # to zero before it looks at t_ref, so asking the database
                # for a 7-day average every 2 minutes would be pure waste.
                gain = float(_manifest_tuning().get("amb_gain_pct_per_c", 0.0))
                if gain:
                    a["t_ref_c"] = await ev_sensor_service.get_ambient_reference()
                heater_controller.set_ambient(a)
            except asyncio.CancelledError:
                logger.info("Ambient feed loop stopped")
                raise
            except Exception as e:
                logger.warning("Ambient feed cycle failed: %s", e)

    global _ambient_feed_task
    _ambient_feed_task = asyncio.create_task(ambient_loop())
    logger.info("Ambient feed started (every %ds, gain=%s)", AMBIENT_POLL_S,
                _manifest_tuning().get("amb_gain_pct_per_c", 0.0))

    # 4y. Lighting dispatch (every 15s).
    #     Without this, dimmer_schedules is a table the UI renders and
    #     nothing obeys — the schedule had no reader at all until now.
    #     The server computes the target percentage; the ESP32 brain only
    #     writes a duty cycle, so a dead loop leaves barns at whatever
    #     brightness they were last left at, which nobody notices until
    #     they walk in.
    global _dimmer_task
    try:
        from src.iot.dimmer_service import dimmer_loop
        _dimmer_task = asyncio.create_task(dimmer_loop())
        logger.info("Dimmer dispatch scheduler started")
    except Exception as e:
        # Do NOT take the app down. Lighting is not life support; the rest
        # of the server must stay up to serve the page that shows an
        # operator that dispatch is not running.
        logger.error("Dimmer dispatch failed to start: %s", e)

    # 4a. Start cycle_daily_snapshots scheduler (daily 00:30 VN + backfill on startup).
    #     Replaces the old "manual CLI only" workflow that left snapshot table empty
    #     for cycles 13/14/15 and any cycle active after 2026-05-26.
    global _snapshot_task
    _snapshot_task = asyncio.create_task(start_snapshot_scheduler())
    logger.info("Cycle daily snapshots scheduler started (daily 00:30 VN + 30d backfill)")

    await automation_service.start()
    await alert_service.start()
    await vaccine_notification_service.start()
    await care_notification_service.start()
    await weight_notification_service.start()
    await ai_logic_service.start()

    # 4b. Start cloud sync service
    # ARCHIVED 2026-09-07: cloud DB sync (app.cfarm.vn) replaced by Cloudflare Worker
    # (cfarm-relay) for Telegram notifications. Sync service is no-op (sync.enabled=false,
    # cloud_url cleared, triggers gated on sync_config.archived). Kept in codebase for
    # potential re-activation. See CLAUDE.md "Cloud DB Sync (archived)".
    # await sync_service.start()

    # 4b-2. Start terminal SessionStore cleanup loop (kills expired
    #        pinned/unpinned sessions every 30s; see session_store.py).
    SessionStore.get_instance().start_cleanup()

    # 4c. Configure push notifications (optional)
    push_config = config.get("push_notifications", {})
    if push_config:
        notification_service.configure(push_config)
        logger.info("Push notifications configured")

    # 4c-2. Configure Cloudflare Worker relay (optional, fire-and-forget).
    # Mirrors local WebPush + cloud sync — never blocks the alert path.
    cf_relay_cfg = config.get("cf_relay", {})
    if cf_relay_cfg:
        await cf_relay.configure(cf_relay_cfg)
        if cf_relay.is_ready():
            logger.info("Cloudflare Worker relay configured (cf_relay)")
        else:
            logger.debug("cf_relay block present but disabled or missing worker_url")

    # 4d. Reconcile MQ tare sessions from previous server lifetime
    try:
        await mq_tare_service.reconcile_on_startup()
    except Exception as e:
        logger.error("MQ tare reconcile failed: %s", e)

    # 5. Load curtains from config
    from src.iot.curtain_service import curtain_service
    curtains_config = config.get("curtains", [])
    if curtains_config:
        curtain_service.load_from_config(curtains_config)
        logger.info(f"Loaded {len(curtains_config)} curtain(s)")

    # 5b. Configure + start inverter poller (read-only). Wrapped in try/except
    #     so a config error here can never block the rest of startup.
    try:
        inverter_cfg = config.get("inverter", {})
        inverter_service.configure(inverter_cfg)
        await inverter_service.start()
    except Exception as e:
        logger.error("Inverter service start failed: %s", e)

    # 5b-2. Start brooder heating PID controller. Subscribes to ESP32
    #        telemetry topics and publishes power / setpoint back. Must
    #        come AFTER MQTT listener start (line 137) so the subscription
    #        call doesn't drop frames that arrive before init. Wrapped in
    #        try/except so a broken brooder config can't block cameras.
    try:
        await brooder_controller.start()
    except Exception as e:
        logger.error("Brooder controller start failed: %s", e)

    # 5b-3. Start ZoneController (Phase B) — parallel to BrooderController.
    #        Zone is the new unit of thermal control: 1 PID per zone, output
    #        distributed across N heaters. Runs alongside BrooderController
    #        for backward compat (firmware v1.0.x still receives single
    #        power payload from BrooderController; v1.1.0+ receives ch1/ch2
    #        from ZoneController). If zone_controller fails, legacy still
    #        keeps the farm warm.
    try:
        await zone_controller.start()
    except Exception as e:
        logger.error("Zone controller start failed: %s", e)

    # 5b-4. Start HeaterController (Phase C — heater-first PID refactor
    #        2026-09-21). Each heater runs its own PID with its own setpoint
    #        (manual override OR zone profile OR cycle day-age default).
    #        Multiple sensors assigned per heater via brooder_zone_sensors.heater_id
    #        form a weighted-avg PID input. Replaces zone-level PID logic.
    #        Must come AFTER zone_controller.start() so member_nodes are
    #        populated for Tier-2 fallback.
    try:
        await heater_controller.start()
    except Exception as e:
        logger.error("Heater controller start failed: %s", e)

    # 5b-4a. Re-arm MANIFEST from brooder_zone_anchor (2026-10-02).
    #         The anchor is durable and operator-owned, so a restart
    #         should not silently drop every zone back to PLUS TIME. Must
    #         come AFTER heater_controller.start() (which clears/reloads
    #         state) and after the tuning load, since the restored anchor
    #         is dispatched through the tuning-weighted controller.
    try:
        await heater_controller.restore_manifest_from_db()
    except Exception as e:
        logger.error("MANIFEST restore failed (zones fall back to PLUS TIME): %s", e)

    # 5b-4b. Fix B (2026-09-28): bind ZoneController's z.heaters[*] to
    #         HeaterController's self.heaters[*] so they're the single
    #         source of truth. Subsequent _load_zones / _load_heaters
    #         reloads re-call _adopt_heater_refs() internally to keep
    #         the binding in sync (Lifecycle Sync §8.2).
    try:
        zone_controller._adopt_heater_refs()
    except Exception as e:
        logger.error("Heater ref adopt failed: %s", e)

    # 5b-5. Start CmdAckTracker (Phase 1 of end-to-end cmd_id + cmd_ack
    #        plan, 2026-09-27). Owns the in-flight cmd_id tracker, the
    #        1Hz sweep loop that marks MISSING_ACK after 5s, and the
    #        cfarm/+/cmd_ack subscriber. Must come AFTER all 3 controllers
    #        because they call cmd_ack_tracker.register_send() on every
    #        /power publish. Sweep loop is best-effort — if it fails the
    #        controllers still publish normally.
    try:
        from src.iot.brooder_service import cmd_ack_tracker
        cmd_ack_tracker.start()
    except Exception as e:
        logger.error("CmdAckTracker start failed: %s", e)

    # 5c. Configure + start security service (motion + YOLO person detection).
    #     MUST come BEFORE camera frame-callback registration so the worker is
    #     ready when frames start flowing.
    try:
        sec_cfg = config.get("security", {})
        security_service.configure(sec_cfg)
        # Capture the main event loop so the worker thread can dispatch
        # async side-effects (push notification, siren).
        try:
            set_main_event_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        await security_service.start()
    except Exception as e:
        logger.error("Security service start failed: %s", e)

    # 5d. Snapshot cleanup cron — runs hourly, deletes security snapshots
    #     older than retention_days (default 30). Cheap, blocks nothing.
    async def _cleanup_old_security_snapshots():
        from datetime import datetime, timedelta
        while True:
            await asyncio.sleep(3600)  # hourly
            try:
                cfg = config.get("security", {})
                snap_dir = Path(cfg.get("snapshot_dir", "E:\\AI\\Snapshots\\security"))
                retention_days = int(cfg.get("snapshot_retention_days", 30))
                if not snap_dir.exists():
                    continue
                cutoff = datetime.now().timestamp() - (retention_days * 86400)
                deleted = 0
                for f in snap_dir.rglob("*.jpg"):
                    try:
                        if f.stat().st_mtime < cutoff:
                            f.unlink()
                            deleted += 1
                    except Exception:
                        pass
                if deleted:
                    logger.info("Security snapshot cleanup: deleted %d files", deleted)
            except Exception as e:
                logger.warning("Security snapshot cleanup failed: %s", e)
    asyncio.create_task(_cleanup_old_security_snapshots())

    # 6. Register frame callbacks BEFORE starting cameras
    setup_mjpeg()

    # 7. Setup recording service from config
    rec_config = config_service.get_recording_config()
    recording_service.update_settings(
        recording_dir=rec_config.get("recording_dir", "F:\\Camera"),
        segment_duration=rec_config.get("segment_duration", 600),
    )
    camera_manager.add_frame_callback(recording_service.on_frame)

    # 7b. Setup snapshot service from config
    snap_config = config_service.get_snapshot_config()
    snapshot_service.update_settings(
        snapshot_dir=snap_config.get("snapshot_dir", "E:\\AI\\Snapshots"),
        retention_days=snap_config.get("retention_days", 7),
    )
    # Run initial cleanup
    snapshot_service.cleanup_old()

    # 8. Start all enabled cameras.
    # Each camera is wrapped in a 5s timeout — if a camera is unreachable
    # (LAN drop, IP changed, RTSP auth changed), don't let it block the
    # whole startup forever. Cameras that don't connect in time will be
    # retried by the camera manager's background reconnect loop.
    cameras = config_service.get_cameras()
    started = 0
    for camera in cameras:
        if not camera.enabled:
            continue
        try:
            ok = await asyncio.wait_for(
                asyncio.to_thread(camera_manager.add_camera, camera),
                timeout=5.0,
            )
            if ok:
                started += 1
        except asyncio.TimeoutError:
            logger.warning(
                "Camera %s add timed out after 5s — continuing startup; "
                "camera may reconnect in background.",
                camera.id,
            )
        except Exception as e:
            logger.warning("Camera %s add failed: %s", camera.id, e)
    logger.info(f"Started {started}/{len(cameras)} cameras")

    logger.info("CFarm Local Server v0.10.0 ready!")


@app.on_event("shutdown")
async def shutdown_event():
    """Shutdown: stop all services cleanly."""
    global _offline_check_task, _snapshot_task, _dimmer_task
    if _offline_check_task:
        _offline_check_task.cancel()
    if _dimmer_task:
        _dimmer_task.cancel()
        try:
            await _dimmer_task
        except asyncio.CancelledError:
            pass
    if _snapshot_task:
        _snapshot_task.cancel()
        try:
            await _snapshot_task
        except asyncio.CancelledError:
            pass
    await sync_service.stop()
    await automation_service.stop()
    await alert_service.stop()
    await vaccine_notification_service.stop()
    await care_notification_service.stop()
    await weight_notification_service.stop()
    await ai_logic_service.stop()
    try:
        await inverter_service.stop()
    except Exception as e:
        logger.warning("Inverter service stop error: %s", e)
    # Stop brooder BEFORE MQTT disconnect so it can publish a final
    # setpoint=null if it wants to (and so the periodic task is gone
    # before mqtt_client tears down its connection).
    try:
        await brooder_controller.stop()
    except Exception as e:
        logger.warning("Brooder controller stop error: %s", e)
    try:
        await zone_controller.stop()
    except Exception as e:
        logger.warning("Zone controller stop error: %s", e)
    try:
        await heater_controller.stop()
    except Exception as e:
        logger.warning("Heater controller stop error: %s", e)
    recording_service.stop_all()
    for camera_id in list(camera_manager.get_all_cameras().keys()):
        camera_manager.stop_camera(camera_id)
    try:
        await cf_relay.close()
    except Exception as e:
        logger.warning("CfRelay close error: %s", e)
    # Stop security service AFTER cameras so no callback can fire mid-shutdown.
    try:
        await security_service.stop()
    except Exception as e:
        logger.warning("Security service stop error: %s", e)
    mqtt_client.disconnect()
    # Kill any remaining terminal sessions (pinned or otherwise).
    SessionStore.get_instance().shutdown_all()
    await db.disconnect()
    logger.info("CFarm Local Server stopped")


# Setup templates
templates = Jinja2Templates(directory=str(BASE_DIR / "src" / "server" / "templates"))

# Custom StaticFiles with no-cache headers — prevents browser from caching old JS
# (we hit this when fixing bugs: the page would show stale code with syntax errors)
class NoCacheStaticFiles(StaticFiles):
    async def __call__(self, scope, receive, send):
        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                # Strip any existing cache headers, force fresh
                headers = [(k, v) for (k, v) in headers
                           if k.lower() not in (b"cache-control", b"expires", b"pragma")]
                headers.extend([
                    (b"cache-control", b"no-store, no-cache, must-revalidate, max-age=0"),
                    (b"pragma", b"no-cache"),
                ])
                message["headers"] = headers
            await send(message)
        await super().__call__(scope, receive, send_wrapper)


# Mount static files
static_dir = BASE_DIR / "static"
if static_dir.exists():
    app.mount("/static", NoCacheStaticFiles(directory=str(static_dir)), name="static")

# Mount snapshot folder for debug images
snapshot_dir = Path("E:/AI/Snapshots")
if snapshot_dir.exists():
    app.mount("/snapshots", StaticFiles(directory=str(snapshot_dir)), name="snapshots")

# Mount security snapshot subfolder. URLs in security_events.snapshot_url
# use /snapshots/security/<date>/<file>.jpg — the StaticFiles mount above
# already covers this path because /snapshots/security is a subdir of E:/AI/Snapshots.
# No separate mount needed.

# Mount dataset folder for ML training images
dataset_dir = Path("E:/AI/Dataset")
if dataset_dir.exists():
    app.mount("/dataset", StaticFiles(directory=str(dataset_dir)), name="dataset")

# Serve service worker at root (required for push notifications)
@app.get("/sw.js")
async def serve_sw():
    from fastapi.responses import FileResponse
    sw_path = static_dir / "sw.js"
    if sw_path.exists():
        return FileResponse(str(sw_path), media_type="application/javascript")
    raise HTTPException(status_code=404, detail="Service Worker not found")

# Serve SSL certificate for mobile device installation
@app.get("/cfarm.crt")
async def serve_cert():
    """Download SSL certificate for installing on mobile devices."""
    from fastapi.responses import FileResponse
    cert_path = BASE_DIR / "cert.pem"
    if cert_path.exists():
        return FileResponse(str(cert_path), media_type="application/x-x509-ca-cert", filename="cfarm.crt")
    raise HTTPException(status_code=404, detail="Certificate not found")

# Include routers
app.include_router(auth_router)
app.include_router(cameras_router)
app.include_router(preset_automation_router)
app.include_router(ptz_router)
app.include_router(sync_router)
app.include_router(stream_router)
app.include_router(recording_router)
app.include_router(iot_router)
app.include_router(devices_router)
app.include_router(sensors_router)
app.include_router(ev_sensors_router)
app.include_router(automation_router)
app.include_router(firmware_router)
app.include_router(farm_router)
app.include_router(farm_extended_router)
app.include_router(medication_aliases_router)
app.include_router(notifications_router)
app.include_router(database_router)
app.include_router(bats_router)
app.include_router(equipment_router)
app.include_router(mq_tare_router)
app.include_router(snapshots_router)
app.include_router(ai_logic_router)
app.include_router(ml_router)
app.include_router(ml_dataset_router)
app.include_router(ml_training_router)
app.include_router(density_router)
app.include_router(ai_detection_router)
app.include_router(dataset_capture_router)
app.include_router(capture_scheduler_router)
app.include_router(chat_router)
app.include_router(cycle_snapshots_router)
app.include_router(terminal_router)
app.include_router(inverter_router)
app.include_router(brooder_router)
app.include_router(brooder_profiles_router)
app.include_router(dimmer_router)
app.include_router(security_router)
app.include_router(relay_bind_router)
app.include_router(admin_router)
app.include_router(plans_router)


@app.get("/", response_class=HTMLResponse)
async def root():
    """Serve farm management webapp."""
    farm_html = BASE_DIR / "src" / "server" / "templates" / "farm.html"
    return FileResponse(str(farm_html), media_type="text/html")


@app.get("/recordings", response_class=HTMLResponse)
async def recordings_page():
    """Serve recordings browser page."""
    return templates.TemplateResponse("recordings.html", {"request": {}})


@app.get("/database", response_class=HTMLResponse)
async def database_page():
    """Serve database manager page."""
    return templates.TemplateResponse("database.html", {"request": {}})


@app.get("/iot", response_class=HTMLResponse)
async def iot_page():
    """Serve IoT manager page (firmware, devices, types)."""
    return templates.TemplateResponse("iot.html", {"request": {}})


@app.get("/health")
async def health_check():
    """Health check endpoint — returns 503 if database is down."""
    mqtt_stats = mqtt_client.get_stats()
    db_connected = db.pool is not None
    device_count = await db.fetchval("SELECT COUNT(*) FROM devices") if db_connected else 0
    online_count = await db.fetchval(
        "SELECT COUNT(*) FROM devices WHERE is_online = TRUE"
    ) if db_connected else 0

    # Terminal subsystem metrics (session count, active WS, cmd.exe
    # process count, oldest session age). Lets external monitors /
    # future guardian enhancements detect "FastAPI up but pywinpty
    # broken" vs "FastAPI up and everything works".
    # stats() shells out to `tasklist` (up to 2 s) — run in a thread so
    # the asyncio loop isn't blocked while /health is being polled.
    try:
        from src.server.session_store import SessionStore
        terminal_stats = await asyncio.to_thread(
            SessionStore.get_instance().stats
        )
    except Exception as e:
        terminal_stats = {"error": str(e)}

    body = {
        "status": "healthy" if db_connected else "degraded",
        "version": "0.10.0",
        "mqtt": {
            "connected": mqtt_stats["connected"],
            "host": mqtt_stats["host"],
            "messages": mqtt_stats["message_count"],
        },
        "database": {
            "connected": db_connected,
        },
        "devices": {
            "total": device_count,
            "online": online_count,
        },
        "terminal": terminal_stats,
    }

    if not db_connected:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content=body)
    return body


if __name__ == "__main__":
    import uvicorn

    server_config = config_service.get_server_config()
    uvicorn.run(
        "src.server.main:app",
        host=server_config.get("host", "0.0.0.0"),
        port=server_config.get("port", 8000),
        reload=True,
    )
