from __future__ import annotations

import logging
from typing import Any, Optional

from agents.db_manager_agent import DBManagerAgent
from graph.state import WorkflowState

logger = logging.getLogger(__name__)


class BrainManagerAgent:
    """
    MAIN BRAIN AGENT: Coordinates planning, DB-backed memory governance (via DBManagerAgent),
    unique topic selection (no duplicates ever + 2-day related-topic cooldown),
    non-repeating template selection, and minimal-API execution policies.
    """

    name = "BrainManagerAgent"

    def __init__(self, db_manager: Optional[DBManagerAgent] = None):
        self.db_manager = db_manager or DBManagerAgent()

    def initialize(self, state: WorkflowState) -> dict[str, Any]:
        command = (state.get("command") or "start").lower()
        if command == "linkedin":
            platforms = ["linkedin"]
        elif command == "twitter":
            platforms = ["x"]
        else:
            platforms = state.get("selected_platforms") or ["linkedin", "x"]

        return {
            "current_agent": self.name,
            "current_stage": "ORCHESTRATION_INITIALIZED",
            "workflow_status": "RUNNING",
            "selected_platforms": platforms,
            "fact_check_loops": state.get("fact_check_loops", 0),
            "revision_loops": state.get("revision_loops", 0),
            "approval_status": state.get("approval_status", "PENDING"),
        }

    def choose_topic(
        self,
        discovered_topics: list[dict[str, Any]],
        test_mode: bool = False,
    ) -> tuple[Optional[dict[str, Any]], list[str]]:
        """Rank candidates and select the top topic that passes DB duplicate + 2-day cooldown checks."""
        if not discovered_topics:
            return None, ["no_discovered_topics"]

        eligible, skipped = self.db_manager.filter_eligible_candidates(discovered_topics)
        if eligible:
            return eligible[0], [f"db_guard_skipped:{len(skipped)}"] if skipped else []

        if test_mode:
            ranked = sorted(discovered_topics, key=lambda x: float(x.get("topic_score", 0.0)), reverse=True)
            return ranked[0], ["brain_test_mode_cooldown_bypassed"]

        logger.warning("BrainManagerAgent blocked all %s candidate(s): %s", len(discovered_topics), skipped[:3])
        return None, skipped

    def pick_fresh_linkedin_template(
        self,
        workflow_id: str,
        available_templates: list[dict[str, str]],
        template_override: Optional[str] = None,
    ) -> dict[str, str]:
        """Choose a LinkedIn template not used in the last few posts."""
        if template_override:
            for tmpl in available_templates:
                if tmpl["id"] == template_override:
                    return tmpl

        memory = self.db_manager.load_memory()
        recent = memory.get("recent_templates") or []
        fresh_pool = [t for t in available_templates if t["id"] not in recent[:3]]
        pool = fresh_pool or available_templates
        idx = abs(hash(workflow_id)) % len(pool)
        return pool[idx]

    def finalize(self, state: WorkflowState) -> dict[str, Any]:
        from services.reporting_service import compute_overall_status

        overall = compute_overall_status(state)
        wf_status = state.get("workflow_status", "COMPLETED")
        if wf_status == "RUNNING":
            if overall == "FAILED":
                wf_status = "FAILED"
            elif overall == "PARTIAL_SUCCESS":
                wf_status = "PARTIAL_SUCCESS"
            elif overall == "AWAITING_APPROVAL":
                wf_status = "AWAITING_APPROVAL"
            else:
                wf_status = "COMPLETED"

        return {
            "current_agent": self.name,
            "current_stage": "WORKFLOW_FINALIZED",
            "workflow_status": wf_status,
            "overall_result": overall,
        }


# Backwards-compatible alias for existing imports/logs
ManagerOrchestratorAgent = BrainManagerAgent
