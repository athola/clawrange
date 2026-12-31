"""Schedule generators run by the scheduler, one module per topic.

``GENERATORS`` maps a schedule's kind to its generator and is the one public
name here; import everything else from its topic module. A new generator goes
in its topic module and gets a line below.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from generators import (
    crm_jobs,
    homelab_jobs,
    ideas,
    issue_jobs,
    money,
    morning,
    pulse,
    reflection,
    research_jobs,
    scans,
)

GENERATORS: dict[str, Callable[..., Any]] = {
    "morning_scan": scans.morning_scan_generator,
    "morning_digest": morning.morning_digest_generator,
    "hot_pulse": pulse.hot_pulse_generator,
    "weekly_traffic": scans.weekly_traffic_generator,
    "awesome_lists_watch": scans.awesome_lists_watch_generator,
    "custom_scan": scans.custom_scan_generator,
    "content_idea": ideas.content_idea_generator,
    "comment_draft": ideas.comment_draft_generator,
    "repo_issues": issue_jobs.repo_issues_generator,
    "pipeline": crm_jobs.pipeline_generator,
    "crm_digest": crm_jobs.crm_digest_generator,
    "persona_reflect": reflection.persona_reflect_generator,
    "research_pulse": research_jobs.research_pulse_generator,
    "income_review": money.income_review_generator,
    "paper_sleeves": money.paper_sleeves_generator,
    "homelab_deals": homelab_jobs.homelab_deals_generator,
    "homelab_watch": homelab_jobs.homelab_watch_generator,
    "homelab_report": homelab_jobs.homelab_report_generator,
}
