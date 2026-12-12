from __future__ import annotations

from typing import Any

from graph.state import WorkflowState


class ManagerOrchestratorAgent:
    """AGENT 1: Central LangGraph manager/orchestrator controlling stage transitions and policies."""

    name = "ManagerOrchestratorAgent"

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
