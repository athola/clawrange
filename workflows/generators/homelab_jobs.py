"""Homelab jobs: the hardware deal rundown, the watch and the daily report.

Not the top-level ``homelab`` package or ``deals``, which hold the logic.
Nothing on the watch or report path may reach an LLM.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import deal_sources
import deals
import telegram
import tenant_profile
from generators import common
from homelab import report as homelab_report
from homelab import service as homelab_service
from homelab import sources as homelab_sources
from homelab.config import HomelabConfig

logger = logging.getLogger("clawrange.generators")


# ─── Homelab deals ───────────────────────────────────────────────────


def _judge_listings(
    brain_db,
    listings: list[deals.Listing],
    targets: list[deals.WatchTarget],
    history: dict[str, deals.PriceStats | None],
) -> tuple[
    list[deals.Deal],
    list[tuple[deals.Listing, deals.WatchTarget]],
    list[tuple[deals.Listing, deals.WatchTarget]],
    int,
]:
    """Judge each matched listing against `history` and record its price.

    Returns the new deals, the misses (closest to their target first), the
    unseen leads, which matched a target but gave no price, and how many
    deals an earlier report already had. One of those is new again when its
    price has fallen clearly (`deals.RESEND_AT`).
    """
    found: list[deals.Deal] = []
    misses: list[tuple[deals.Listing, deals.WatchTarget]] = []
    leads: list[tuple[deals.Listing, deals.WatchTarget]] = []
    still_live = 0
    for listing in listings:
        target = deals.match_target(listing, targets)
        if target is None:
            continue
        key = f"{listing.source}:{listing.listing_id}"
        total = listing.total
        if total is None:
            if not brain_db.is_seen("deal", key):
                leads.append((listing, target))
            continue
        brain_db.record_deal_observation(
            listing.source, listing.listing_id, target.name, total, title=listing.title
        )
        deal = deals.classify(listing, target, history[target.name])
        if deal is None:
            misses.append((listing, target))
            continue
        if brain_db.is_seen("deal", key):
            # None: reported before prices were kept, so no drop to measure.
            deal.reported_at = brain_db.seen_price("deal", key)
            if deal.reported_at is None or total > deals.RESEND_AT * deal.reported_at:
                still_live += 1
                continue
        found.append(deal)
    misses.sort(key=lambda lt: (lt[0].total or 0) / lt[1].great_price)
    return found, misses, leads, still_live


async def homelab_deals_generator(
    brain_db,
    profile_name: str | None = None,
    schedule_id: str = "homelab_deals",
    **kwargs,
) -> None:
    """Daily homelab hardware deal rundown, delivered to Telegram.

    Reads targets and sources from the profile's `homelab_deals` block.
    Every matched, priced listing feeds the price history; deals are judged
    against history as it stood *before* today's batch, so a flood of
    listings cannot drag its own reference price. Like the outreach
    rundown it always sends, and records delivery for the boot catch-up.
    """
    block = tenant_profile.load_profile(profile_name).raw.get("homelab_deals") or {}
    targets = deals.load_targets(block)
    if not targets:
        logger.info("homelab_deals: profile has no targets, skipping")
        return

    listings, statuses = await deal_sources.gather(targets, block.get("sources") or {})
    # Medians skip observations today's rules reject (see history_stats).
    history = deals.history_stats(brain_db.deal_observations(), targets)

    found, misses, leads, still_live = _judge_listings(
        brain_db, listings, targets, history
    )
    clean, flagged = deals.order_and_number(
        found, block.get("max_per_target") or deals.MAX_PER_TARGET
    )
    shown = clean + flagged
    synthesis = await deals.synthesize(
        shown,
        block.get("current_setup", ""),
        block.get("stack_gaps"),
        block.get("advisor"),
    )
    report = deals.render_report(
        shown,
        misses,
        statuses,
        synthesis,
        datetime.now(UTC),
        leads=leads,
        more=deals.overflow_counts(found, shown),
        goal=block.get("goal", ""),
        title=block.get("title") or "Deal rundown",
        still_live=still_live,
    )
    sent, total_msgs = await telegram.notify_long(report)

    counts = (
        f"{len(listings)} listings, {len(clean)} deals, {len(flagged)} flagged, "
        f"{len(leads)} leads, synthesis {'ok' if synthesis else 'off'}"
    )
    status = common._delivery_status(sent, total_msgs, counts)
    common._record_status(brain_db, schedule_id, status)
    if sent < total_msgs:
        logger.warning("homelab_deals: %s; not marking seen", status)
        return
    for d in shown:
        key = f"{d.listing.source}:{d.listing.listing_id}"
        brain_db.mark_seen("deal", key, price=d.total)
    for listing, _t in leads[: deals.MAX_LEADS]:
        brain_db.mark_seen("deal", f"{listing.source}:{listing.listing_id}")
    logger.info("homelab_deals: %s", status)


# ─── Homelab watch ───────────────────────────────────────────────────


NO_HOMELAB_SOURCE = "skipped: no source configured"


def _homelab_config(profile_name: str | None) -> HomelabConfig:
    """The active profile's homelab settings (nothing configured when absent)."""
    return HomelabConfig.from_profile(tenant_profile.load_profile(profile_name))


def _homelab_outage_status(cfg: HomelabConfig, errors: dict, base: str) -> str:
    """Schedule status naming failed sources.

    When every configured source failed it starts with ``error`` so the
    schedule reads as an error; otherwise the failed names ride in the text.
    """
    failed = sorted(src for src in cfg.configured if src in errors)
    if not failed:
        return base
    names = ", ".join(failed)
    if set(failed) == set(cfg.configured):
        return f"error: all sources failed ({names}); {base}"
    return f"{base}; sources failed: {names}"


async def homelab_watch_generator(
    brain_db,
    profile_name: str | None = None,
    schedule_id: str = "homelab_watch",
    **kwargs,
) -> None:
    """Poll the homelab sources and message Telegram only on a new finding.

    Sends nothing when no source is configured. That, source outages and
    alert delivery failures are recorded in the schedule status.
    """
    cfg = _homelab_config(profile_name)
    if not cfg.configured:
        common._record_status(brain_db, schedule_id, NO_HOMELAB_SOURCE)
        logger.info("homelab_watch: no source configured, skipping")
        return
    with telegram.alert_source(homelab_service.WATCH_SOURCE):
        out = await homelab_service.run_watch(brain_db, cfg, notify=telegram.notify)
    errors = out.get("errors") or {}
    status = f"ok ({out.get('alerts', 0)} alerts, {len(errors)} source errors)"
    if out.get("delivered") is False:
        status = f"FAILED telegram alert delivery ({status})"
    status = _homelab_outage_status(cfg, errors, status)
    if out.get("offline"):
        status += "; this machine is offline"
    common._record_status(brain_db, schedule_id, status)
    logger.info("homelab_watch: %s", status)


async def homelab_report_generator(
    brain_db,
    profile_name: str | None = None,
    schedule_id: str = "homelab_report",
    **kwargs,
) -> None:
    """Daily homelab digest: a live observation rendered by deterministic code.

    Sends nothing when no source is configured. Nothing here reaches an LLM.
    """
    cfg = _homelab_config(profile_name)
    if not cfg.configured:
        common._record_status(brain_db, schedule_id, NO_HOMELAB_SOURCE)
        logger.info("homelab_report: no source configured, skipping")
        return
    obs = await homelab_sources.observe(cfg, datetime.now(UTC))
    text = homelab_report.render_report(
        obs,
        homelab_service.load_state(brain_db),
        homelab_service.effective_config(brain_db, cfg).watch,
    )
    sent, total = await telegram.notify_long(text)
    status = common._delivery_status(sent, total, f"{len(obs.errors)} source errors")
    status = _homelab_outage_status(cfg, dict(obs.errors), status)
    common._record_status(brain_db, schedule_id, status)
    logger.info("homelab_report: %s", status)
