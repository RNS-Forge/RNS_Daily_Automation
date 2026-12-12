from __future__ import annotations

import logging
import os
from typing import Any

from config.settings import get_settings

logger = logging.getLogger(__name__)


class LangSmithService:
    """LangSmith observability & trace verification (non-blocking if disabled/unreachable)."""

    def __init__(self):
        self.settings = get_settings()
        self.settings.sync_provider_env()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.LANGSMITH_TRACING and self.settings.LANGSMITH_API_KEY)

    def get_run_config(
        self,
        workflow_id: str,
        thread_id: str,
        agent_name: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Build LangGraph/LangChain RunnableConfig with non-secret trace metadata."""
        metadata: dict[str, Any] = {
            "workflow_id": workflow_id,
            "thread_id": thread_id,
            "project": self.settings.LANGSMITH_PROJECT,
        }
        if agent_name:
            metadata["agent_name"] = agent_name

        return {
            "configurable": {"thread_id": thread_id},
            "tags": tags or ["ai-content-automation", f"wf:{workflow_id}"],
            "metadata": metadata,
            "run_name": f"workflow-{workflow_id}" if not agent_name else f"{agent_name}-{workflow_id}",
        }

    def verify_tracing(self) -> dict[str, Any]:
        """Verify live LangSmith API connectivity and project visibility."""
        if not self.settings.LANGSMITH_TRACING:
            return {"enabled": False, "ok": True, "reason": "LANGSMITH_TRACING=false"}

        if not self.settings.LANGSMITH_API_KEY:
            return {
                "enabled": False,
                "ok": False,
                "reason": "LANGSMITH_API_KEY is not configured; workflow runs without cloud tracing.",
            }

        try:
            from langsmith import Client

            client = Client(
                api_url=self.settings.LANGSMITH_ENDPOINT,
                api_key=self.settings.LANGSMITH_API_KEY,
            )
            project_name = self.settings.LANGSMITH_PROJECT
            projects = list(client.list_projects(name=project_name, limit=1))
            if not projects:
                client.create_project(project_name=project_name)
                projects = list(client.list_projects(name=project_name, limit=1))

            return {
                "enabled": True,
                "ok": True,
                "project": project_name,
                "project_id": str(projects[0].id) if projects else None,
            }
        except Exception as exc:
            logger.warning("LangSmith verification unavailable: %s", exc)
            return {
                "enabled": True,
                "ok": False,
                "error": self.settings.redact_secrets(str(exc)),
            }
