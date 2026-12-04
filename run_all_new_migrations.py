#!/usr/bin/env python3
"""
Run all new migration scripts (013-031, skipping 015 which already exists)
for the Local PostgreSQL database.

Usage:
    python run_all_new_migrations.py

This script runs all migration scripts in order and reports status.
"""

import asyncio
import asyncpg
import os
import sys
from pathlib import Path

# Database connection settings
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "cfarm_local")
DB_USER = os.environ.get("DB_USER", "cfarm")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "cfarm_local_2026")

# Scripts to run (013-031)
SCRIPTS = [
    "015_add_farms_table.sql",  # Run first - other tables depend on farms
    "013_add_barn_dimensions.sql",
    "014_add_barn_capex.sql",
    "016_add_equipment.sql",
    "017_add_cycle_gender_finance.sql",
    "018_add_weight_samples.sql",
    "019_add_care_expenses.sql",
    "020_add_care_litters.sql",
    "021_add_sensor_tables.sql",
    "022_add_care_death_med_gaps.sql",
    "023_add_care_med_gaps.sql",
    "024_expand_products.sql",
    "025_expand_suppliers.sql",
    "026_add_feed_med_product_fk.sql",
    "027_add_vaccine_product_fk.sql",
    "028_expand_device_types.sql",
    "029_create_equipment_types.sql",
    "030_expand_sync_queue.sql",
    "031_add_version_columns.sql",
    "052_cycle_daily_snapshots.sql",
    "053_mq_tare.sql",
    "054_users.sql",
    "055_transfer_to_warehouse.sql",
    "056_care_schema_gaps.sql",
    "057_medication_name_aliases.sql",
    "058_inverter_runtime.sql",
    "059_security.sql",
    "060_telegram_chat_ids.sql",
    "061_cloud_sync_archive_gates.sql",
    "062_care_calendar_indexes.sql",
    "063_brooder.sql",
    "064_brooder_zone_sensors.sql",
    "065_brooder_zones.sql",
    "066_brooder_heaters.sql",
    "067_brooder_zone_history.sql",
    "068_brooder_profiles.sql",
    "069_brooder_profile_cycle_fk.sql",
    "070_brooder_telemetry_columns.sql",
    "071_seed_hill_chicken_standard.sql",
    "072_dual_sensor_zones.sql",
    "073_dual_sht40_device_type.sql",
    "074_dual_sht40_mother_firmware.sql",
    "075_dual_sht40_sub_sensor_health.sql",
    "076_relax_brooder_device_code_not_null.sql",
    "077_drop_sensor_latest_old_pkey.sql",
    "078_fix_sensor_latest_trigger.sql",
    "079_skip_trigger_for_dual_sht40.sql",
    "080_brooder_power_history.sql",
    "081_heater_first_pid.sql",
    "082_heater_first_pid_backfill_fix.sql",
    "083_zone_shared_sensor_flag.sql",
    "084_brooder_device_state.sql",
    "086_sensor_data_dedup_trigger.sql",
    "087_cmd_ack_history_source.sql",
    "088_brooder_power_history_boost_source.sql",
    "089_cho_ga_standby_source.sql",
    "090_dimmer_zones.sql",
    "091_zone_49_pool.sql",
    "092_backfill_is_shared.sql",
    "093_pid_heartbeat_source.sql",
    "094_plus_time_source.sql",
    "095_plus_time_tuning.sql",
    "096_plus_time_trim_rate.sql",
    "097_plus_time_descent_scale.sql",
    "098_plus_time_min_step.sql",
    "099_manifest_anchor.sql",
    "100_manifest_tuning.sql",
    "101_manifest_observer.sql",
    "102_manifest_tiered_slew.sql",
    "103_manifest_far_gain.sql",
    "104_ev_sensor.sql",
    "105_manifest_ambient.sql",
    "106_dimmer_schedule.sql",
    "107_dimmer_lux_device.sql",
    "108_dimmer_brain.sql",
    "109_dimmer_firmware_101.sql",
    "110_dimmer_ramp_and_presets.sql",
    "111_pwr_watchdog_device_type.sql",
    "112_pwr_watchdog_mother_firmware.sql",
    "113_pwr_receiver_device_type.sql",
    "114_pwr_receiver_mother_firmware.sql",
    "115_pwr_watchdog_firmware_101.sql",
    "117_admin_saved_views.sql",
    "118_admin_settings.sql",
    "119_inventory_txn_units.sql",
    "120_txn_export_type.sql",
    "121_brooder_zone_cleanup.sql",
]

SCRIPTS_DIR = Path(__file__).parent / "scripts"


async def run_migration(script_name: str, conn: asyncpg.Connection) -> tuple[bool, str]:
    """Run a single migration script."""
    script_path = SCRIPTS_DIR / script_name

    if not script_path.exists():
        return False, f"Script not found: {script_path}"

    try:
        with open(script_path, "r", encoding="utf-8") as f:
            sql = f.read()

        # Execute the SQL
        await conn.execute(sql)

        # Check if it was successful by looking for the DO block notice
        return True, f"Successfully ran {script_name}"
    except Exception as e:
        # Roll back before returning, otherwise the connection is stuck in an
        # aborted-transaction state and every LATER script fails with
        # "current transaction is aborted" instead of its own real error.
        try:
            await conn.execute("ROLLBACK")
        except Exception:
            pass
        return False, f"Error in {script_name}: {str(e)}"


async def main():
    """Main entry point."""
    print("=" * 60)
    print("Running Local Server Migrations (013-031 + 052 + 053-084)")
    print("=" * 60)
    print()

    # Connect to the database
    print(f"Connecting to {DB_HOST}:{DB_PORT}/{DB_NAME}...")
    try:
        conn = await asyncpg.connect(
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD,
        )
        print("Connected successfully!")
        print()
    except Exception as e:
        print(f"Failed to connect to database: {e}")
        sys.exit(1)

    # Run each script in order
    results = []
    for script_name in SCRIPTS:
        print(f"Running {script_name}...", end=" ")
        success, message = await run_migration(script_name, conn)
        print(message)
        results.append((script_name, success, message))

        if not success:
            print(f"  WARNING: {script_name} failed, continuing anyway...")

    # Close the connection
    await conn.close()

    # Print summary
    print()
    print("=" * 60)
    print("Migration Summary")
    print("=" * 60)

    success_count = sum(1 for _, success, _ in results if success)
    fail_count = len(results) - success_count

    for script_name, success, message in results:
        status = "[OK]" if success else "[FAIL]"
        print(f"  {status} {script_name}")

    print()
    print(f"Total: {len(results)} scripts")
    print(f"Successful: {success_count}")
    print(f"Failed: {fail_count}")

    if fail_count > 0:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
