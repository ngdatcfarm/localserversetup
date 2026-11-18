"""Care Notification Service - Periodic check for feed and medication reminders."""

import asyncio
import logging
from datetime import datetime, date, timezone, timedelta

from src.services.database.db import db

logger = logging.getLogger(__name__)

# VN timezone (UTC+7)
VN_TZ = timezone(timedelta(hours=7))


class CareNotificationService:
    """Checks for missing feed logs and sends push notifications.

    Runs every 30 minutes.
    Morning check at 12:00 PM VN  - RED if no morning feed logged
    Afternoon check at 7:00 PM VN - RED if no afternoon feed logged
    At both times - AMBER medication reminder (tap opens medication form)
    Feed-gap check - RED once per episode when >3 days pass without any
    feed record (fires on the crossing day only, deduped via history).
    """

    def __init__(self):
        self._running = False
        self._task: asyncio.Task | None = None
        self._check_interval = 1800  # 30 minutes in seconds

    async def start(self):
        """Start care notification loop."""
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("CareNotificationService started (check every 30 min)")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()

    async def _loop(self):
        while self._running:
            try:
                now_vn = datetime.now(VN_TZ)
                logger.debug(f"CareNotificationService check at {now_vn.strftime('%H:%M VN')}")

                # Check if notifications are enabled
                enabled = await self._get_setting("care_notifications_enabled", "true")
                if enabled.lower() != "true":
                    logger.debug("Care notifications disabled, skipping")
                else:
                    await self._check_and_notify(now_vn)

            except Exception as e:
                logger.error(f"Care notification check error: {e}")
            await asyncio.sleep(self._check_interval)

    async def _check_and_notify(self, now_vn: datetime):
        """Check feed compliance and send notifications."""
        today = now_vn.date()
        current_hour = now_vn.hour

        # Load thresholds
        morning_hour = int(await self._get_setting("feed_morning_alert_after_hour", "12"))
        afternoon_hour = int(await self._get_setting("feed_afternoon_alert_after_hour", "19"))

        feed_enabled = await self._get_setting("feed_notifications_enabled", "true")
        med_enabled = await self._get_setting("medication_reminder_enabled", "true")

        # Get active cycles (+ last feed date for the feed-gap check)
        cycles = await db.fetch(
            """SELECT c.id, c.name, c.barn_id, b.name as barn_name, c.start_date,
                      (SELECT MAX(f.feed_date) FROM care_feeds f
                        WHERE f.cycle_id = c.id) AS last_feed_date
               FROM cycles c
               JOIN barns b ON c.barn_id = b.id
               WHERE c.status = 'active'"""
        )

        if not cycles:
            logger.debug("No active cycles found")
            return

        logger.debug(f"[_check_and_notify] Found {len(cycles)} active cycles")
        for cycle in cycles:
            cycle_id = cycle["id"]
            barn_name = cycle.get("barn_name", "")
            cycle_name = cycle.get("name", "")
            today_str = today.isoformat()
            logger.debug(f"[_check] Processing cycle: id={cycle_id}, barn_name='{barn_name}', cycle_name='{cycle_name}'")

            # ── Morning check (12:00 PM VN) ──────────────────────────────
            if current_hour >= morning_hour and feed_enabled.lower() == "true":
                has_morning = await db.fetchrow(
                    """SELECT id FROM care_feeds
                    WHERE cycle_id = $1 AND feed_date = $2
                    AND meal IN ('sang', 'morning', 'all_day')
                    LIMIT 1""",
                    cycle_id, today,
                )
                if not has_morning:
                    # Check if dismissed
                    dismissed = await db.fetchrow(
                        """SELECT id FROM care_dismissals
                        WHERE cycle_id = $1 AND alert_type = 'feed_morning'
                        AND dismissed_date = $2 LIMIT 1""",
                        cycle_id, today,
                    )
                    if not dismissed:
                        logger.debug(f"[_check] Sending morning feed reminder for cycle {cycle_id}")
                        await self._send_feed_reminder(cycle, "sáng", "morning", current_hour)

            # ── Afternoon check (7:00 PM VN) ────────────────────────────
            if current_hour >= afternoon_hour and feed_enabled.lower() == "true":
                has_afternoon = await db.fetchrow(
                    """SELECT id FROM care_feeds
                    WHERE cycle_id = $1 AND feed_date = $2
                    AND meal IN ('chieu', 'evening', 'all_day')
                    LIMIT 1""",
                    cycle_id, today,
                )
                if not has_afternoon:
                    dismissed = await db.fetchrow(
                        """SELECT id FROM care_dismissals
                        WHERE cycle_id = $1 AND alert_type = 'feed_afternoon'
                        AND dismissed_date = $2 LIMIT 1""",
                        cycle_id, today,
                    )
                    if not dismissed:
                        await self._send_feed_reminder(cycle, "chiều", "afternoon", current_hour)

            # ── Medication water reminder (at morning check time) ──────
            if current_hour >= morning_hour and med_enabled.lower() == "true":
                has_med = await db.fetchrow(
                    """SELECT id FROM care_water_logs
                    WHERE cycle_id = $1 AND water_date = $2 AND medicated = TRUE
                    LIMIT 1""",
                    cycle_id, today,
                )
                if not has_med:
                    dismissed = await db.fetchrow(
                        """SELECT id FROM care_dismissals
                        WHERE cycle_id = $1 AND alert_type = 'medication'
                        AND dismissed_date = $2 LIMIT 1""",
                        cycle_id, today,
                    )
                    if not dismissed:
                        await self._send_medication_reminder(cycle, current_hour)

            # ── Feed-gap check (>3 days without ANY feed record) ───────
            if feed_enabled.lower() == "true":
                await self._check_feed_gap(cycle, today)

    async def _check_feed_gap(self, cycle: dict, today: date):
        """One reminder per episode when a cycle goes >3 days without feed records.

        Fires only on the crossing day (gap == 4) so long-stale cycles are not
        spammed, and dedups against notification_history so the 30-min loop
        sends at most once per VN day. A new feed record resets the episode
        (gap drops back to 0, next crossing fires again).
        """
        cycle_id = cycle["id"]
        last_feed = cycle.get("last_feed_date")
        start = cycle.get("start_date")
        if isinstance(last_feed, str):
            last_feed = date.fromisoformat(last_feed)
        if isinstance(start, str):
            start = date.fromisoformat(start)

        if last_feed:
            gap = (today - last_feed).days
        elif start:
            # Never recorded: use day_age (same convention as cycle_service)
            gap = (today - start).days
        else:
            return
        if gap != 4:
            return

        # Already sent today (VN)? created_at is timestamptz → compare vs VN midnight.
        day_start = datetime.combine(today, datetime.min.time(), tzinfo=VN_TZ)
        sent = await db.fetchrow(
            """SELECT id FROM notification_history
            WHERE type = 'CARE_FEED_GAP' AND cycle_id = $1 AND created_at >= $2
            LIMIT 1""",
            cycle_id, day_start,
        )
        if sent:
            return
        await self._send_feed_gap_reminder(cycle, gap, last_feed)

    async def _send_feed_gap_reminder(self, cycle: dict, gap: int, last_feed):
        """Send RED feed-gap reminder (>3 days without feed records).

        LOCAL ONLY (push + notification_history) — no Telegram/cloud relay
        for this alert yet, per operator decision 2026-11-18.
        """
        try:
            from src.iot.notification_service import notification_service

            barn = cycle.get("barn_name", "") or ""
            cname = cycle.get("name", "") or ""
            if last_feed:
                detail = f"{gap} ngày chưa ghi nhận cho ăn (lần cuối {last_feed.strftime('%d/%m')})"
            else:
                detail = f"{gap} ngày tuổi nhưng chưa ghi nhận cho ăn lần nào"
            body = f"Chuồng {barn} ({cname}): {detail}. Kiểm tra đàn và ghi sổ cám!"
            if len(body) > 200:
                body = body[:197] + "..."
            title = "🔴 Đứt cám >3 ngày"
            url = f"/#/cycles/{cycle['id']}?tab=feed"

            await notification_service.send_to_all(
                title=title,
                body=body,
                data={
                    "type": "care",
                    "action": "feed",
                    "cycle_id": cycle["id"],
                    "url": url,
                },
                notification_type="CARE_FEED_GAP",
            )
            logger.info(f"Feed-gap reminder sent for cycle {cycle['id']} (gap={gap} days)")
        except Exception as e:
            logger.error(f"Failed to send feed-gap reminder: {e}")

    async def _send_feed_reminder(self, cycle: dict, meal_label: str, meal_type: str, current_hour: int):
        """Send RED feed reminder for missing meal."""
        try:
            from src.iot.notification_service import notification_service
            from src.sync.sync_service import sync_service

            # Build message (truncate to prevent VARCHAR(100) overflow in notification_history)
            barn = cycle.get("barn_name", "") or ""
            cname = cycle.get("name", "") or ""
            body = f"Chuồng {barn} ({cname}): Chưa ghi nhận cho ăn {meal_label}!"
            if len(body) > 200:
                body = body[:197] + "..."
            title = "🔴 Nhắc nhở cho ăn"
            if len(title) > 200:
                title = title[:197] + "..."

            logger.info(f"[_send_feed_reminder] DEBUG: calling send_to_all with title='{title}', body='{body[:50]}...'")
            await notification_service.send_to_all(
                title=title,
                body=body,
                data={
                    "type": "care",
                    "action": "feed",
                    "cycle_id": cycle["id"],
                    "meal": meal_type,
                    "url": f"/?tab=care&cycle={cycle['id']}&highlight=feed",
                },
                notification_type="CARE_FEED_MISSING",
            )
            logger.info(f"[_send_feed_reminder] DEBUG: send_to_all done, calling cloud...")
            # Also push to cloud for remote notifications
            await sync_service.send_notification_to_cloud(
                alert_type="CARE_FEED_MISSING",
                title=title,
                body=body,
                cycle_id=cycle["id"],
                url=f"/?tab=care&cycle={cycle['id']}&highlight=feed"
            )
            # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
            try:
                from src.iot.cf_relay import cf_relay
                await cf_relay.relay(
                    alert_type="CARE_FEED_MISSING",
                    title=title,
                    body=body,
                    severity="warning",
                    cycle_id=cycle["id"],
                    url=f"/?tab=care&cycle={cycle['id']}&highlight=feed",
                )
            except Exception as e:
                logger.debug(f"CfRelay skipped: {e}")
            logger.info(f"Feed reminder sent for cycle {cycle['id']} ({meal_type})")
        except Exception as e:
            logger.error(f"Failed to send feed reminder: {e}")
            import traceback
            logger.error(f"Stack: {traceback.format_exc()}")

    async def _send_medication_reminder(self, cycle: dict, current_hour: int):
        """Send AMBER medication reminder (tap opens medication form)."""
        try:
            from src.iot.notification_service import notification_service
            from src.sync.sync_service import sync_service

            barn = cycle.get("barn_name", "") or ""
            cname = cycle.get("name", "") or ""
            body = f"Chuồng {barn} ({cname}): Có cho thuốc gì vào nước không?"
            if len(body) > 200:
                body = body[:197] + "..."
            title = "💊 Nhắc nhở thuốc"
            if len(title) > 200:
                title = title[:197] + "..."

            await notification_service.send_to_all(
                title=title,
                body=body,
                data={
                    "type": "care",
                    "action": "medication",
                    "cycle_id": cycle["id"],
                    "url": f"/?tab=care&cycle={cycle['id']}&highlight=medication",
                },
                notification_type="CARE_MEDICATION_REMINDER",
            )
            # Also push to cloud for remote notifications
            await sync_service.send_notification_to_cloud(
                alert_type="CARE_MEDICATION_REMINDER",
                title=title,
                body=body,
                cycle_id=cycle["id"],
                url=f"/?tab=care&cycle={cycle['id']}&highlight=medication"
            )
            # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
            try:
                from src.iot.cf_relay import cf_relay
                await cf_relay.relay(
                    alert_type="CARE_MEDICATION_REMINDER",
                    title=title,
                    body=body,
                    severity="warning",
                    cycle_id=cycle["id"],
                    url=f"/?tab=care&cycle={cycle['id']}&highlight=medication",
                )
            except Exception as e:
                logger.debug(f"CfRelay skipped: {e}")
            logger.info(f"Medication reminder sent for cycle {cycle['id']}")
        except Exception as e:
            logger.error(f"Failed to send medication reminder: {e}")

    async def _get_setting(self, key: str, default: str = None) -> str:
        """Get a notification setting value."""
        try:
            row = await db.fetchrow(
                "SELECT value FROM notification_settings WHERE key = $1", key
            )
            return row["value"] if row else (default or "")
        except Exception:
            return default or ""


care_notification_service = CareNotificationService()
