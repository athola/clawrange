"""Boot-time seeding of projects, schedules and approved learnings from the
tenant profile. Called by the app's startup, not by a schedule.
"""

from __future__ import annotations

import json
import logging
import sqlite3

import persona_learning as pl

logger = logging.getLogger("clawrange.generators")


# ─── Profile-Driven Seeds ──────────────────────────────────────────
#
# Seeds (tracked projects + baseline schedules) now live in the active
# tenant profile (config/profiles/<name>/profile.yaml), not in code. The
# marketing profile reproduces the original hardcoded set exactly
# (regression-locked by tests/test_profile.py). seed_from_profile is the
# entry point; the app lifespan passes the active profile
# (CLAWRANGE_PROFILE, default "starter", which seeds nothing).


def _deleted(brain_db, kind: str, key: str) -> bool:
    """Whether the owner deleted this seed; adding it again undoes that."""
    if not brain_db.was_removed(kind, key):
        return False
    logger.info("seed: %s %s was deleted by the owner, not created", kind, key)
    return True


def _seed_schedules_from_profile(brain_db, profile) -> list[dict]:
    """Idempotently register the profile's baseline schedules.

    Only inserts when the schedule_id is missing so hand-edits to cron,
    kwargs, or paused state via the /sched API survive reboots, and never one
    the owner deleted. A name the
    operator already uses for another schedule skips only that one: this
    runs in startup, where raising would keep the API that can undo it down.
    """
    out: list[dict] = []
    for spec in profile.schedules:
        existing = brain_db.get_schedule(spec["id"])
        if existing is None and _deleted(brain_db, "schedule", spec["id"]):
            continue
        if existing is None:
            try:
                row = brain_db.upsert_schedule(
                    spec["id"],
                    spec["name"],
                    spec["kind"],
                    spec["cron"],
                    spec.get("kwargs"),
                )
            except sqlite3.IntegrityError as exc:
                logger.warning(
                    "seed_schedules: schedule %s not created, its name %r is taken: %s",
                    spec["id"],
                    spec["name"],
                    exc,
                )
                continue
            out.append(row)
            logger.info("seed_schedules: created %s", spec["id"])
        else:
            out.append(existing)
    return out


def _unpin_reflections(brain_db, profile) -> None:
    """Let stored persona_reflect schedules follow the active profile.

    Rows written by older versions name the profile that seeded them. After a
    switch to a copy, proposals went to the old name, where none can be
    approved.
    """
    for row in brain_db.list_schedules():
        if row["kind"] != "persona_reflect":
            continue
        kwargs = json.loads(row.get("kwargs") or "{}")
        if kwargs.pop("profile_name", profile.name) != profile.name:
            brain_db.upsert_schedule(
                row["id"], row["name"], row["kind"], row["cron"], kwargs
            )


def seed_from_profile(brain_db, profile) -> list[dict]:
    """Idempotently seed projects + schedules from a tenant profile.

    Safe to call on every boot; upsert_project uses ON CONFLICT to preserve
    hand-edits to topics/subreddits/posture. Also registers the profile's
    baseline schedules so a fresh deploy gets its standing jobs without
    manual /sched setup. A repo already tracked under another slug skips
    that project and seeds the rest.
    """
    out: list[dict] = []
    for spec in profile.projects:
        existing = brain_db.get_project(spec["slug"])
        if existing is None and _deleted(brain_db, "project", spec["slug"]):
            continue
        if existing is None:
            try:
                row = brain_db.upsert_project(
                    spec["slug"],
                    spec["owner"],
                    spec["repo"],
                    topics=spec.get("topics", []),
                    subreddits=spec.get("subreddits", []),
                    search_terms=spec.get("search_terms", []),
                    posture=spec.get("posture", ""),
                )
            except sqlite3.IntegrityError as exc:
                logger.warning(
                    "seed_from_profile: project %s not created, %s/%s is "
                    "already tracked: %s",
                    spec["slug"],
                    spec["owner"],
                    spec["repo"],
                    exc,
                )
                continue
            out.append(row)
            logger.info("seed_from_profile: created project %s", spec["slug"])
        else:
            out.append(existing)
    _seed_schedules_from_profile(brain_db, profile)
    try:
        _unpin_reflections(brain_db, profile)
    except Exception as exc:  # never crash boot on one bad row
        logger.warning("seed_from_profile: reflection schedules: %s", exc)

    # Seed approved persona learnings from the profile's learned.yaml overlay
    # (the git-portable projection of the brain's approved meta-learnings).
    try:
        pl.seed_overlay(brain_db, profile.name, pl.load_overlay(profile.name))
    except Exception as exc:  # never crash boot on a bad overlay
        logger.warning("seed_from_profile: learned overlay skipped: %s", exc)

    return out
