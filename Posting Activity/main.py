from __future__ import annotations

import argparse
import logging
import sys
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from config.settings import get_settings, reset_settings_cache
from graph.workflow import resume_workflow, start_workflow
from publishers.linkedin_publisher import LinkedInPublisher
from publishers.x_publisher import XPublisher
from repositories.agent_log_repository import AgentLogRepository
from repositories.content_repository import ContentRepository
from repositories.email_repository import EmailRepository
from repositories.workflow_repository import WorkflowRepository
from services.database_service import get_db_service
from services.gemini_service import GeminiService
from services.langsmith_service import LangSmithService
from tools.browser_tools import ChromeBrowserTool
from tools.image_tools import import_downloaded_image
from tools.linkedin_oauth import run_linkedin_oauth_flow
from tools.platform_tools import open_gemini_chat_for_image, open_manual_publish_in_chrome

console = Console()


def configure_logging() -> None:
    settings = get_settings()
    log_file = settings.logs_dir / "automation.log"
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    if not root.handlers:
        root.setLevel(logging.INFO)
        fh = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(formatter)
        root.addHandler(fh)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(formatter)
        root.addHandler(sh)


def startup_checks(test_mode: bool = False) -> bool:
    console.print("[bold cyan]Validating system configuration...[/bold cyan]")
    db = get_db_service()
    db_health = db.health_check()
    if not db_health.get("ok"):
        console.print(f"[bold red]Supabase PostgreSQL check failed:[/bold red] {db_health.get('error')}")
        return False
    db.run_migrations()
    console.print(
        f"[green]Supabase PostgreSQL connected:[/green] {db_health['host']}:{db_health['port']} ({db_health['version']})"
    )

    chrome_info = ChromeBrowserTool().health_check()
    if chrome_info["chrome_found"]:
        console.print(f"[green]Google Chrome detected:[/green] {chrome_info['chrome_path']}")
    else:
        console.print("[yellow]Warning: Google Chrome executable not found. Set CHROME_EXECUTABLE_PATH in .env.[/yellow]")

    settings = get_settings()
    if settings.MINIMAL_API_CALLS and not test_mode:
        if settings.active_gemini_key or settings.active_groq_key:
            backup_note = f" + Groq backup ({settings.GROQ_MODEL})" if settings.active_groq_key else ""
            console.print(
                f"[green]LLM API configured (minimal-API mode, ping skipped):[/green] {settings.GEMINI_MODEL}{backup_note}"
            )
        else:
            console.print("[bold red]LLM API validation failed:[/bold red] Neither GEMINI_API_KEY nor GROQ_API_KEY is configured.")
            return False
    else:
        gem_health = GeminiService().validate_connection()
        if gem_health.get("ok"):
            console.print(f"[green]Gemini API validated:[/green] {gem_health['model']}")
        else:
            msg = gem_health.get("error", "Unknown error")
            if test_mode:
                console.print(f"[yellow]Gemini validation failed in test mode (using test-mode mock fallback):[/yellow] {msg}")
            else:
                console.print(f"[bold red]Gemini API validation failed:[/bold red] {msg}")
                console.print("[yellow]Tip: Update GEMINI_API_KEY in .env or run with --test-mode to test the full pipeline.[/yellow]")
                return False

    ls_health = LangSmithService().verify_tracing()
    if ls_health.get("ok") and ls_health.get("enabled"):
        console.print(f"[green]LangSmith tracing active:[/green] project={ls_health.get('project')}")
    else:
        console.print(f"[yellow]LangSmith status:[/yellow] {ls_health.get('reason') or ls_health.get('error')}")
    return True


def _extract_interrupt_payload(outcome: dict[str, Any]) -> Optional[dict[str, Any]]:
    tasks = outcome.get("tasks") or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", None) or ()
        if interrupts:
            val = getattr(interrupts[0], "value", None)
            if isinstance(val, dict):
                return val
    return None


def _prompt_human_approval(payload: dict[str, Any]) -> dict[str, str]:
    topic = payload.get("selected_topic") or {}
    console.print("\n")
    console.print(
        Panel.fit(
            f"[bold]Topic:[/bold] {topic.get('article_title', 'N/A')}\n"
            f"[bold]Source:[/bold] {topic.get('source_name', '')} ({topic.get('source_url', '')})\n"
            f"[bold]Fact-Check Status:[/bold] {payload.get('fact_check_status', 'N/A')}\n"
            f"[bold]Quality-Review Status:[/bold] {payload.get('quality_review_status', 'N/A')}\n"
            f"[bold]Image Location:[/bold] {payload.get('image_path', 'None')}\n\n"
            f"[bold]Research Summary:[/bold]\n{payload.get('research_summary', '')}",
            title="HUMAN APPROVAL REQUIRED",
            border_style="yellow",
        )
    )
    if payload.get("linkedin_content"):
        console.print(Panel(str(payload["linkedin_content"]), title="LinkedIn Draft", border_style="cyan"))
    if payload.get("x_content"):
        x_txt = str(payload["x_content"])
        console.print(Panel(f"{x_txt}\n\n[dim]({len(x_txt)} / 280 chars)[/dim]", title="X Draft", border_style="magenta"))

    choices = {
        "1": "APPROVE_BOTH",
        "2": "APPROVE_LINKEDIN_ONLY",
        "3": "APPROVE_X_ONLY",
        "4": "REVISE_CONTENT",
        "5": "SAVED_AS_DRAFT",
        "6": "CANCELLED",
        "APPROVE BOTH": "APPROVE_BOTH",
        "APPROVE LINKEDIN ONLY": "APPROVE_LINKEDIN_ONLY",
        "APPROVE X ONLY": "APPROVE_X_ONLY",
        "REVISE CONTENT": "REVISE_CONTENT",
        "SAVE AS DRAFT": "SAVED_AS_DRAFT",
        "CANCEL": "CANCELLED",
    }
    console.print(
        "[bold]Choices:[/bold]\n"
        "  1) APPROVE BOTH\n"
        "  2) APPROVE LINKEDIN ONLY\n"
        "  3) APPROVE X ONLY\n"
        "  4) REVISE CONTENT\n"
        "  5) SAVE AS DRAFT\n"
        "  6) CANCEL"
    )
    raw = Prompt.ask("Select approval action", default="1").strip().upper()
    decision = choices.get(raw, "CANCELLED")
    notes = ""
    if decision == "REVISE_CONTENT":
        notes = Prompt.ask("Enter revision instructions", default="Improve clarity and tighten hooks.")
    return {"approval_status": decision, "notes": notes}


def _print_final_summary(state: dict[str, Any]) -> None:
    console.print(
        Panel.fit(
            f"[bold]Workflow ID:[/bold] {state.get('workflow_id')}\n"
            f"[bold]Overall Result:[/bold] {state.get('overall_result')}\n"
            f"[bold]Workflow Status:[/bold] {state.get('workflow_status')}\n"
            f"[bold]Topic:[/bold] {(state.get('selected_topic') or {}).get('article_title', 'N/A')}\n"
            f"[bold]LinkedIn Publication:[/bold] {state.get('linkedin_publication_status', 'N/A')} "
            f"({(state.get('publication_urls') or {}).get('linkedin', '-')})\n"
            f"[bold]X Publication:[/bold] {state.get('x_publication_status', 'N/A')} "
            f"({(state.get('publication_urls') or {}).get('x', '-')})\n"
            f"[bold]Image Path:[/bold] {state.get('image_path', 'None')}\n"
            f"[bold]Email Report Status:[/bold] {state.get('email_report_status', 'N/A')}\n"
            f"[bold]Retries:[/bold] {state.get('retry_count', 0)} | "
            f"[bold]Errors:[/bold] {len(state.get('agent_errors') or [])}",
            title="EXECUTION SUMMARY",
            border_style="green" if state.get("overall_result") in ("SUCCESS", "DRAFT_ONLY") else "yellow",
        )
    )


def _handle_manual_chrome_publish(state: dict[str, Any]) -> dict[str, Any]:
    """
    When official API credentials are absent, guide the user through safe manual posting
    in their already-logged-in Google Chrome browser (clipboard + Chrome tab + Explorer image reveal).
    """
    wf_id = state.get("workflow_id", "")
    li_status = state.get("linkedin_publication_status")
    x_status = state.get("x_publication_status")
    pending = []
    if li_status == "MANUAL_PENDING" and (state.get("linkedin_content") or {}).get("post_content"):
        pending.append(("linkedin", state["linkedin_content"]))
    if x_status == "MANUAL_PENDING" and (state.get("x_content") or {}).get("post_content"):
        pending.append(("x", state["x_content"]))

    if not pending:
        return state

    console.print(
        Panel.fit(
            "Official API tokens are not configured in .env.\n"
            "Per platform policy, the CLI will open your already-logged-in Chrome browser,\n"
            "copy each approved post to your Windows clipboard, and reveal the image in Explorer.",
            title="ASSISTED CHROME PUBLISHING",
            border_style="cyan",
        )
    )

    updated = dict(state)
    pub_urls = dict(updated.get("publication_urls") or {})
    image_path = updated.get("image_path")

    for platform, content in pending:
        choice = Prompt.ask(
            f"Open Chrome & copy {platform.upper()} post to clipboard now? (yes/skip)",
            default="yes",
        ).strip().lower()
        if choice in ("skip", "n", "no"):
            continue

        launch = open_manual_publish_in_chrome(
            platform=platform,
            post_text=content["post_content"],
            image_path=image_path,
        )
        console.print(
            f"[green]Opened Chrome ({launch['url']}) | Clipboard copied: {launch['clipboard'].get('ok')} | "
            f"Image in Explorer: {launch['image_revealed']}[/green]"
        )
        console.print("[dim]Press Ctrl+V in Chrome, attach the image if desired, and click Post.[/dim]")
        confirm = Prompt.ask(
            f"Once posted on {platform.upper()}, paste the post URL (or type 'yes' to confirm, 'skip' to leave pending)",
            default="yes",
        ).strip()
        if confirm.lower() in ("skip", "no", "n"):
            continue

        pub_url = confirm if confirm.startswith("http") else None
        if platform == "linkedin":
            LinkedInPublisher().confirm_manual_publish(wf_id, content.get("id"), content["post_content"], pub_url)
            updated["linkedin_publication_status"] = "PUBLISHED"
        else:
            XPublisher().confirm_manual_publish(wf_id, content.get("id"), content["post_content"], pub_url)
            updated["x_publication_status"] = "PUBLISHED"
        if pub_url:
            pub_urls[platform] = pub_url

    updated["publication_urls"] = pub_urls
    if pending:
        from services.reporting_service import compute_overall_status

        overall = compute_overall_status(updated)
        updated["overall_result"] = overall
        wf_status = "COMPLETED" if overall == "SUCCESS" else overall
        updated["workflow_status"] = wf_status
        WorkflowRepository().update_workflow(
            workflow_id=wf_id,
            workflow_status=wf_status,
            overall_result=overall,
            state_snapshot={
                "overall_result": overall,
                "linkedin_publication_status": updated.get("linkedin_publication_status"),
                "x_publication_status": updated.get("x_publication_status"),
                "publication_urls": pub_urls,
                "image_path": image_path,
            },
        )
    return updated


def _print_step_update(node_name: str, node_out: dict[str, Any]) -> None:
    agent = node_out.get("current_agent") or node_name
    stage = node_out.get("current_stage") or node_name.upper()
    extras: list[str] = []
    if node_out.get("discovered_topics") and node_name == "trend_discovery":
        extras.append(f"discovered={len(node_out['discovered_topics'])}")
    if node_out.get("selected_topic"):
        extras.append(f"topic={node_out['selected_topic'].get('article_title', '')[:60]}")
    if node_out.get("fact_check_status"):
        extras.append(f"fact_check={node_out['fact_check_status']}")
    if node_out.get("linkedin_content"):
        extras.append("linkedin_draft_ready")
    if node_out.get("x_content"):
        extras.append(f"x_draft_ready ({node_out['x_content'].get('char_count', '?')} chars)")
    if node_out.get("image_status"):
        extras.append(f"image={node_out['image_status']}")
    if node_out.get("quality_review_status"):
        extras.append(f"quality={node_out['quality_review_status']}")
    if node_out.get("agent_errors"):
        extras.append(f"errors={len(node_out['agent_errors'])}")
    detail = f" ({', '.join(extras)})" if extras else ""
    console.print(f"[dim]  -> [{stage}] {agent}{detail}[/dim]")
    for err in node_out.get("agent_errors") or []:
        console.print(f"[red]     Error [{err.get('category', 'ERROR')}]: {err.get('message', '')}[/red]")


def _prompt_gemini_chat_image(payload: dict[str, Any]) -> dict[str, Any]:
    prompt_text = str(payload.get("prompt") or "")
    downloads_dir = Path(str(payload.get("downloads_dir") or get_settings().downloads_dir))
    console.print("\n")
    console.print(
        Panel(
            f"[bold]Topic:[/bold] {payload.get('headline', '')}\n\n"
            f"[bold]Generated Image Prompt (copied to clipboard):[/bold]\n{prompt_text}\n\n"
            f"[dim]Target dated folder: {downloads_dir}[/dim]",
            title="GEMINI CHAT IMAGE GENERATION",
            border_style="magenta",
        )
    )
    since_ts = time.time()
    launch = open_gemini_chat_for_image(prompt=prompt_text, downloads_dir=downloads_dir)
    console.print(
        f"[green]Opened Gemini Chat in Chrome ({launch['url']}) | "
        f"Prompt copied to clipboard: {launch['clipboard'].get('ok')}[/green]"
    )
    console.print(
        "[dim]Paste (Ctrl+V) in Gemini Chat, generate and download the image "
        "(to Windows Downloads or Posting Activity\\downloads).[/dim]"
    )

    while True:
        user_input = Prompt.ask(
            "Press Enter once image is downloaded (or paste full file path, or type 'fallback')",
            default="",
        ).strip()
        if user_input.lower() in ("fallback", "skip"):
            return {"mode": "fallback"}

        imported = import_downloaded_image(
            since_ts=since_ts,
            explicit_path=user_input or None,
            downloads_dir=downloads_dir,
        )
        if imported:
            console.print(
                f"[bold green]Image imported & renamed with date:[/bold green] "
                f"{imported['local_path']} ({imported['width']}x{imported['height']})"
            )
            return {"mode": "downloaded", "image_path": str(imported["local_path"])}

        console.print(
            "[yellow]No newly downloaded image found yet in Windows Downloads or "
            f"{downloads_dir}. Finish downloading in Chrome and press Enter, or type 'fallback'.[/yellow]"
        )


def _handle_interrupt(
    interrupt_payload: dict[str, Any],
    auto_approve: Optional[str] = None,
) -> dict[str, Any]:
    if interrupt_payload.get("type") == "image_prompt_assist":
        if auto_approve:
            return {"mode": "fallback"}
        return _prompt_gemini_chat_image(interrupt_payload)
    if auto_approve:
        return {"approval_status": auto_approve, "notes": "Auto-approved in CLI test mode."}
    return _prompt_human_approval(interrupt_payload)


def _save_dated_post_bundle(state: dict[str, Any]) -> Optional[Path]:
    """Save ready-to-publish LinkedIn/X posts + image path into Posting Activity/downloads."""
    li_text = (state.get("linkedin_content") or {}).get("post_content")
    x_text = (state.get("x_content") or {}).get("post_content")
    if not li_text and not x_text:
        return None
    from datetime import datetime

    dl_dir = get_settings().downloads_dir
    wf_id = state.get("workflow_id", "wf")
    date_str = datetime.now().strftime("%Y-%m-%d")
    bundle_path = dl_dir / f"{date_str}_{wf_id}_posts.txt"
    topic = (state.get("selected_topic") or {}).get("article_title", "")
    source_url = (state.get("selected_topic") or {}).get("source_url", "")
    bundle_body = "\n".join(
        [
            f"Workflow ID: {wf_id}",
            f"Topic: {topic}",
            f"Source: {source_url}",
            f"Image Path: {state.get('image_path') or 'None'}",
            "",
            "=== LINKEDIN POST ===",
            li_text or "N/A",
            "",
            "=== X POST ===",
            x_text or "N/A",
        ]
    )
    bundle_path.write_text(bundle_body, encoding="utf-8")
    return bundle_path


def _prepare_chrome_and_downloads_no_prompt(state: dict[str, Any]) -> None:
    """
    Zero-prompt desktop prep when platform API tokens are missing:
    opens Chrome compose tabs, copies post text to clipboard, and opens Explorer
    selecting the dated image in Posting Activity/downloads.
    """
    pending = []
    if state.get("linkedin_publication_status") == "MANUAL_PENDING" and (state.get("linkedin_content") or {}).get("post_content"):
        pending.append(("linkedin", state["linkedin_content"]["post_content"]))
    if state.get("x_publication_status") == "MANUAL_PENDING" and (state.get("x_content") or {}).get("post_content"):
        pending.append(("x", state["x_content"]["post_content"]))

    if not pending:
        return

    image_path = state.get("image_path")
    for idx, (platform, text) in enumerate(pending):
        # Reveal Explorer once on the first platform; copy first text last or print bundle path
        open_manual_publish_in_chrome(
            platform=platform,
            post_text=text,
            image_path=image_path if idx == 0 else None,
        )
    console.print(
        f"[cyan]Prepared Chrome + Windows Explorer in downloads folder for {len(pending)} pending platform(s) (no prompts).[/cyan]"
    )


def run_command_workflow(
    command: str,
    test_mode: bool = False,
    auto_approve: Optional[str] = None,
    unattended: bool = False,
    force_review: bool = False,
) -> int:
    if not startup_checks(test_mode=test_mode):
        return 1

    wf_id = f"wf-{uuid.uuid4().hex[:10]}"
    settings = get_settings()
    if force_review:
        require_approval = True
    elif unattended:
        require_approval = False
    else:
        require_approval = settings.REQUIRE_HUMAN_APPROVAL or (auto_approve is not None)

    console.print(
        f"[cyan]Starting workflow {wf_id} (command={command}, test_mode={test_mode}, approval_prompt={require_approval})...[/cyan]"
    )
    console.print("[dim]Scanning AI sources in Google Chrome (typically 30-60s)...[/dim]")
    outcome = start_workflow(
        workflow_id=wf_id,
        command=command,
        test_mode=test_mode,
        require_human_approval=require_approval,
        unattended=unattended,
        on_update=_print_step_update,
    )

    while True:
        interrupt_payload = _extract_interrupt_payload(outcome)
        if not interrupt_payload:
            break
        resume_payload = _handle_interrupt(interrupt_payload, auto_approve=auto_approve)
        outcome = resume_workflow(workflow_id=wf_id, resume_payload=resume_payload, on_update=_print_step_update)

    final_state = outcome.get("result") or {}
    bundle = _save_dated_post_bundle(final_state)
    if bundle:
        console.print(f"[dim]Saved post bundle & image reference: {bundle}[/dim]")
    if not test_mode and auto_approve is None:
        if require_approval:
            final_state = _handle_manual_chrome_publish(final_state)
        else:
            _prepare_chrome_and_downloads_no_prompt(final_state)
    _print_final_summary(final_state)
    return 0


def cmd_status() -> int:
    db = get_db_service()
    if not db.health_check().get("ok"):
        console.print("[red]Database unavailable.[/red]")
        return 1
    wf = WorkflowRepository().get_latest_workflow()
    if not wf:
        console.print("[yellow]No workflows recorded yet.[/yellow]")
        return 0
    logs = AgentLogRepository().get_logs_for_workflow(wf["workflow_id"])
    console.print(
        Panel.fit(
            f"[bold]Workflow ID:[/bold] {wf['workflow_id']}\n"
            f"[bold]Command:[/bold] {wf['command']}\n"
            f"[bold]Status:[/bold] {wf['workflow_status']}\n"
            f"[bold]Approval:[/bold] {wf.get('approval_status')}\n"
            f"[bold]Selected Topic:[/bold] {wf.get('selected_topic') or 'N/A'}\n"
            f"[bold]Overall Result:[/bold] {wf.get('overall_result') or 'N/A'}\n"
            f"[bold]Agent Steps Logged:[/bold] {len(logs)}",
            title="LATEST WORKFLOW STATUS",
        )
    )
    return 0


def cmd_history() -> int:
    workflows = WorkflowRepository().list_workflows(limit=15)
    table = Table(title="Workflow History (Supabase PostgreSQL)")
    table.add_column("Workflow ID")
    table.add_column("Command")
    table.add_column("Status")
    table.add_column("Result")
    table.add_column("Topic")
    table.add_column("Started")
    for wf in workflows:
        table.add_row(
            wf["workflow_id"],
            wf["command"],
            wf["workflow_status"],
            wf.get("overall_result") or "-",
            (wf.get("selected_topic") or "-")[:45],
            str(wf["started_at"])[:19],
        )
    console.print(table)
    return 0


def cmd_report() -> int:
    rep = EmailRepository().get_latest_report()
    if not rep:
        console.print("[yellow]No execution reports saved yet.[/yellow]")
        return 0
    console.print(
        Panel(
            f"[bold]Subject:[/bold] {rep['subject']}\n"
            f"[bold]Recipient:[/bold] {rep['recipient']}\n"
            f"[bold]Delivery Status:[/bold] {rep['delivery_status']} (attempts: {rep['attempt_count']})\n"
            f"[bold]Error:[/bold] {rep.get('error_message') or 'None'}\n\n"
            f"{rep['report_body_text'][:3000]}",
            title="LATEST EXECUTION REPORT",
        )
    )
    return 0


def cmd_retry(test_mode: bool = False) -> int:
    wf = WorkflowRepository().get_latest_resumable_workflow()
    if not wf:
        console.print("[yellow]No interrupted, failed, or awaiting-approval workflow found to retry.[/yellow]")
        return 0
    wf_id = wf["workflow_id"]
    console.print(f"[cyan]Resuming workflow {wf_id} from PostgreSQL checkpoint...[/cyan]")
    outcome = resume_workflow(workflow_id=wf_id, resume_payload=None, on_update=_print_step_update)
    while True:
        interrupt_payload = _extract_interrupt_payload(outcome)
        if not interrupt_payload:
            break
        resume_payload = _handle_interrupt(interrupt_payload)
        outcome = resume_workflow(workflow_id=wf_id, resume_payload=resume_payload, on_update=_print_step_update)
    _print_final_summary(outcome.get("result") or {})
    return 0


def cmd_stop() -> int:
    wf = WorkflowRepository().get_latest_workflow()
    if not wf:
        console.print("[yellow]No active workflow found.[/yellow]")
        return 0
    if wf["workflow_status"] in ("RUNNING", "AWAITING_APPROVAL"):
        WorkflowRepository().update_workflow(wf["workflow_id"], workflow_status="STOPPED")
        console.print(
            f"[green]Safely stopped workflow {wf['workflow_id']} and preserved PostgreSQL checkpoint.[/green]"
        )
    else:
        console.print(f"[dim]Latest workflow {wf['workflow_id']} is already '{wf['workflow_status']}'.[/dim]")
    return 0


def cmd_publish_manual() -> int:
    wf = WorkflowRepository().get_latest_workflow()
    if not wf:
        console.print("[yellow]No workflows found.[/yellow]")
        return 0
    wf_id = wf["workflow_id"]
    contents = ContentRepository().get_content_by_workflow(wf_id)
    if not contents:
        console.print(f"[yellow]No generated content found for workflow {wf_id}.[/yellow]")
        return 0
    snapshot = wf.get("state_snapshot") or {}
    state = {
        "workflow_id": wf_id,
        "command": wf["command"],
        "approval_status": wf.get("approval_status", "APPROVE_BOTH"),
        "selected_platforms": list(contents.keys()),
        "linkedin_publication_status": snapshot.get("linkedin_publication_status") or ("MANUAL_PENDING" if "linkedin" in contents else "NOT_STARTED"),
        "x_publication_status": snapshot.get("x_publication_status") or ("MANUAL_PENDING" if "x" in contents else "NOT_STARTED"),
        "linkedin_content": contents.get("linkedin"),
        "x_content": contents.get("x"),
        "image_path": (contents.get("linkedin") or contents.get("x") or {}).get("image_path") or snapshot.get("image_path"),
        "publication_urls": snapshot.get("publication_urls") or {},
    }
    updated = _handle_manual_chrome_publish(state)
    _print_final_summary(updated)
    return 0


def cmd_linkedin_auth() -> int:
    console.print("[cyan]Starting official LinkedIn OAuth 2.0 connection in Google Chrome...[/cyan]")
    try:
        res = run_linkedin_oauth_flow()
        if res.get("ok"):
            console.print(
                f"[bold green]LinkedIn connected![/bold green] Member URN: {res['person_urn']} "
                "(token saved in .env). Official API publishing is now enabled."
            )
            return 0
        console.print(f"[yellow]{res.get('error')}[/yellow]")
        return 1
    except Exception as exc:
        console.print(f"[bold red]LinkedIn OAuth failed:[/bold red] {exc}")
        return 1


def cmd_sync_x_tagui(test_mode: bool = False) -> int:
    """Publish any email-approved EC2 X drafts waiting in Supabase using local Windows TagUI."""
    from repositories.publication_repository import PublicationRepository

    settings = get_settings()
    pending = PublicationRepository().get_pending_x_publications(limit=5)
    if not pending:
        console.print("[dim]No email-approved pending X posts waiting for TagUI publishing.[/dim]")
        return 0

    for item in pending:
        wf_id = item["workflow_id"]
        local_img = item.get("image_path")
        if not (local_img and Path(str(local_img)).is_file()):
            src_img = (item.get("image_metadata") or {}).get("source_image_url")
            if src_img and str(src_img).startswith("http"):
                try:
                    import httpx
                    from io import BytesIO
                    from PIL import Image

                    resp = httpx.get(str(src_img), timeout=15.0, follow_redirects=True)
                    if resp.status_code < 400:
                        target = settings.downloads_dir / f"{wf_id}_x.png"
                        with Image.open(BytesIO(resp.content)) as im:
                            im.convert("RGB").save(target, format="PNG", optimize=True)
                        local_img = str(target)
                except Exception as exc:
                    console.print(f"[yellow]Could not download image for {wf_id}: {exc}[/yellow]")

        console.print(f"[cyan]Publishing pending X post via TagUI for {wf_id}...[/cyan]")
        res = XPublisher().publish(
            workflow_id=wf_id,
            content_id=str(item["content_id"]) if item.get("content_id") else None,
            text=item["post_content"],
            image_path=local_img,
            test_mode=test_mode,
        )
        console.print(f"[bold]X result ({wf_id}):[/bold] {res.get('publication_status')} {res.get('error_message') or ''}")
        if res.get("publication_status") == "PUBLISHED":
            wf_row = WorkflowRepository().get_workflow(wf_id) or {}
            snap = dict(wf_row.get("state_snapshot") or {})
            snap["x_publication_status"] = "PUBLISHED"
            li_done = snap.get("linkedin_publication_status") in ("PUBLISHED", "MOCK_PUBLISHED", "NOT_STARTED", None)
            WorkflowRepository().update_workflow(
                workflow_id=wf_id,
                workflow_status="COMPLETED" if li_done else wf_row.get("workflow_status"),
                overall_result="SUCCESS" if li_done else wf_row.get("overall_result"),
                state_snapshot=snap,
            )
    return 0


def cmd_daily_run(test_mode: bool = False) -> int:
    if not startup_checks(test_mode=test_mode):
        return 1
    from approval_server import run_daily_job

    result = run_daily_job(test_mode=test_mode)
    console.print(
        Panel.fit(
            f"[bold]Daily Scheduled Run[/bold]\n"
            f"Workflow ID: {result.get('workflow_id')}\n"
            f"Status: {result.get('workflow_status')}\n"
            f"Topic: {result.get('topic') or 'N/A'}\n"
            f"Next Paused Node: {', '.join(result.get('next') or []) or 'None'}",
            border_style="cyan",
        )
    )
    return 0 if result.get("ok", True) else 1


def cmd_serve_aws() -> int:
    settings = get_settings()
    if not startup_checks(test_mode=False):
        return 1
    import uvicorn

    evening_note = (
        f" + evening {settings.DAILY_EVENING_WINDOW_START}-{settings.DAILY_EVENING_WINDOW_END}"
        if (settings.DAILY_RANDOM_WINDOW_ENABLED and getattr(settings, "DAILY_SECOND_SLOT_ENABLED", False))
        else ""
    )
    sched_desc = (
        f"random {settings.DAILY_WINDOW_START}-{settings.DAILY_WINDOW_END}{evening_note} ({settings.DAILY_TIMEZONE})"
        if settings.DAILY_RANDOM_WINDOW_ENABLED
        else f"{settings.DAILY_RUN_TIME} {settings.DAILY_TIMEZONE}"
    )
    console.print(
        f"[bold cyan]Starting AWS Approval & Daily Scheduler server on "
        f"http://{settings.APPROVAL_SERVER_HOST}:{settings.APPROVAL_SERVER_PORT} "
        f"(daily_schedule={settings.DAILY_SCHEDULE_ENABLED} @ {sched_desc})[/bold cyan]"
    )
    uvicorn.run(
        "approval_server:app",
        host=settings.APPROVAL_SERVER_HOST,
        port=settings.APPROVAL_SERVER_PORT,
        log_level="info",
    )
    return 0


def interactive_shell(test_mode: bool = False) -> int:
    console.print(
        Panel.fit(
            "[bold]AI Multi-Agent Social Media Automation CLI[/bold]\n"
            "Commands: start | auto | linkedin | twitter | daily-run | serve-aws | sync-x-tagui | linkedin-auth | publish-manual | status | history | report | retry | stop | exit",
            border_style="cyan",
        )
    )
    while True:
        try:
            raw = Prompt.ask("\n[bold green]ai-automation>[/bold green]").strip().lower()
        except (EOFError, KeyboardInterrupt):
            console.print("\nExiting safely.")
            break
        parts = raw.split()
        if not parts:
            continue
        cmd = parts[0]
        args_rest = parts[1:]
        flags = set(args_rest)
        use_test = test_mode or ("--test-mode" in flags)
        use_auto = "--auto" in flags
        use_review = "--review" in flags
        reset_settings_cache()

        if cmd in ("exit", "quit"):
            console.print("Goodbye.")
            break
        elif cmd == "auto":
            run_command_workflow("start", test_mode=use_test, unattended=True)
        elif cmd in ("start", "linkedin", "twitter"):
            target_cmd = cmd
            if cmd == "start":
                if "linkedin" in args_rest:
                    target_cmd = "linkedin"
                elif "twitter" in args_rest or "x" in args_rest:
                    target_cmd = "twitter"
            run_command_workflow(target_cmd, test_mode=use_test, unattended=use_auto, force_review=use_review)
        elif cmd == "daily-run":
            cmd_daily_run(test_mode=use_test)
        elif cmd == "serve-aws":
            cmd_serve_aws()
        elif cmd == "sync-x-tagui":
            cmd_sync_x_tagui(test_mode=use_test)
        elif cmd == "linkedin-auth":
            cmd_linkedin_auth()
        elif cmd == "publish-manual":
            cmd_publish_manual()
        elif cmd == "status":
            cmd_status()
        elif cmd == "history":
            cmd_history()
        elif cmd == "report":
            cmd_report()
        elif cmd == "retry":
            cmd_retry(test_mode=use_test)
        elif cmd == "stop":
            cmd_stop()
        elif cmd == "help":
            console.print(
                "Available commands: start, auto, linkedin, twitter, daily-run, serve-aws, sync-x-tagui, linkedin-auth, publish-manual, status, history, report, retry, stop, exit "
                "(use 'auto' or '--auto' for zero-prompt execution; '--test-mode' for mocked publishing)"
            )
        else:
            console.print(f"[red]Unknown command:[/red] {raw}")
    return 0


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description="AI Multi-Agent Social Media Automation CLI")
    parser.add_argument(
        "command",
        nargs="?",
        choices=[
            "start",
            "auto",
            "linkedin",
            "twitter",
            "daily-run",
            "serve-aws",
            "sync-x-tagui",
            "linkedin-auth",
            "publish-manual",
            "status",
            "history",
            "report",
            "retry",
            "stop",
            "exit",
            "shell",
        ],
        default="shell",
    )
    parser.add_argument("--test-mode", action="store_true", help="Run with mocked social publishing and test-mode fallbacks")
    parser.add_argument("--auto", action="store_true", help="Run hands-free without interactive approval/manual prompts")
    parser.add_argument(
        "--auto-approve",
        choices=["APPROVE_BOTH", "APPROVE_LINKEDIN_ONLY", "APPROVE_X_ONLY", "SAVED_AS_DRAFT"],
        default=None,
        help="Optional non-interactive approval decision for automated tests",
    )
    args = parser.parse_args()

    try:
        if args.command == "shell":
            return interactive_shell(test_mode=args.test_mode)
        if args.command == "auto":
            return run_command_workflow("start", test_mode=args.test_mode, auto_approve=args.auto_approve, unattended=True)
        if args.command in ("start", "linkedin", "twitter"):
            return run_command_workflow(
                args.command,
                test_mode=args.test_mode,
                auto_approve=args.auto_approve,
                unattended=args.auto,
            )
        if args.command == "daily-run":
            return cmd_daily_run(test_mode=args.test_mode)
        if args.command == "serve-aws":
            return cmd_serve_aws()
        if args.command == "sync-x-tagui":
            return cmd_sync_x_tagui(test_mode=args.test_mode)
        if args.command == "linkedin-auth":
            return cmd_linkedin_auth()
        if args.command == "publish-manual":
            return cmd_publish_manual()
        if args.command == "status":
            return cmd_status()
        if args.command == "history":
            return cmd_history()
        if args.command == "report":
            return cmd_report()
        if args.command == "retry":
            return cmd_retry(test_mode=args.test_mode)
        if args.command == "stop":
            return cmd_stop()
        return 0
    finally:
        get_db_service().close()


if __name__ == "__main__":
    sys.exit(main())
