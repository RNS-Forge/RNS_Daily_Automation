from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


class TagUIMonitorAgent:
    """
    TAGUI MONITOR AGENT: Audits every TagUI X publishing execution step-by-step
    (script runs -> X page opened -> textbox clicked -> text pasted -> image uploaded ->
     Post clicked -> post confirmed) and diagnoses exact step errors, root causes, and fixes.
    """

    name = "TagUIMonitorAgent"

    @staticmethod
    def _extract_error_lines(raw_output: str) -> list[str]:
        errs: list[str] = []
        for line in (raw_output or "").splitlines():
            clean = line.strip()
            if not clean:
                continue
            if "ERROR -" in clean or "Permission denied" in clean or "Unable to" in clean or "timed out" in clean.lower():
                errs.append(clean)
        return errs[:8]

    def inspect(
        self,
        workflow_id: str,
        tag_result: dict[str, Any],
        image_path: Optional[str] = None,
    ) -> dict[str, Any]:
        raw = str(tag_result.get("raw_output") or tag_result.get("output") or "")
        err_str = str(tag_result.get("error") or "")
        combined = f"{raw}\n{err_str}"
        in_docker = Path("/.dockerenv").exists() or str(tag_result.get("script_path") or "").startswith("/app/")
        has_image = bool(tag_result.get("has_image") or (image_path and Path(str(image_path)).is_file()))
        tagui_missing = bool(tag_result.get("tagui_missing"))
        ok = bool(tag_result.get("ok"))

        markers = set(re.findall(r"\[TAGUI_STEP:([A-Z0-9_]+)\]", raw))
        error_lines = self._extract_error_lines(combined)

        script_runs = (not tagui_missing) and (
            "SCRIPT_STARTED" in markers
            or "START - automation started" in raw
            or tag_result.get("returncode") is not None
        )

        # Page opened
        if not script_runs:
            page_opened = "NOT_RUN"
        elif "LOGIN_REQUIRED" in markers or "/login" in combined.lower():
            page_opened = "FAIL"
        elif "PAGE_OPENED" in markers or "https://x.com/home" in raw:
            page_opened = "PASS"
        elif "COMPOSER_NOT_FOUND" in markers:
            page_opened = "FAIL"
        else:
            page_opened = "FAIL" if not ok else "PASS"

        # Textbox clicked
        if page_opened != "PASS":
            textbox_clicked = "NOT_RUN"
        elif "TEXTBOX_CLICKED" in markers or "Focus status: TEXTBOX_CLICKED" in raw:
            textbox_clicked = "PASS"
        elif "TEXTBOX_NOT_FOCUSED" in markers or "cannot find //main//textarea" in combined:
            textbox_clicked = "FAIL"
        else:
            textbox_clicked = "PASS" if ok else "FAIL"

        # Text pasted
        if textbox_clicked != "PASS":
            text_pasted = "NOT_RUN"
        elif "TEXT_PASTED" in markers:
            text_pasted = "PASS"
        elif "TEXT_PASTE_FAILED" in markers:
            text_pasted = "FAIL"
        else:
            text_pasted = "PASS" if ok else "FAIL"

        # Image upload
        if not has_image or "IMAGE_SKIPPED_NO_FILE" in markers:
            image_uploaded = "SKIPPED_NO_IMAGE"
        elif text_pasted != "PASS":
            image_uploaded = "NOT_RUN"
        elif "IMAGE_ATTACHED" in markers or "Image status: IMAGE_ATTACHED" in raw:
            image_uploaded = "PASS"
        elif "IMAGE_NOT_ATTACHED" in markers or "Image status: IMAGE_NOT_ATTACHED" in raw:
            image_uploaded = "FAIL"
        else:
            image_uploaded = "PASS" if ok else "FAIL"

        # Post clicked
        upload_blocked = image_uploaded == "FAIL"
        if text_pasted != "PASS" or upload_blocked:
            post_clicked = "NOT_RUN"
        elif "POST_CLICKED" in markers or "Post published successfully" in raw:
            post_clicked = "PASS"
        elif "cannot find" in combined.lower() and "tweetButtonInline" in combined:
            post_clicked = "FAIL"
        else:
            post_clicked = "PASS" if ok else "FAIL"

        # Post confirmed
        if post_clicked != "PASS":
            post_confirmed = "NOT_RUN"
        elif ok and ("POST_CONFIRMED" in markers or "Post published successfully" in raw):
            post_confirmed = "PASS"
        elif "POST_CLICK_UNVERIFIED" in markers:
            post_confirmed = "WARN_UNVERIFIED"
        else:
            post_confirmed = "PASS" if ok else "FAIL"

        steps = {
            "script_runs": "PASS" if script_runs else "FAIL",
            "page_opened": page_opened,
            "textbox_clicked": textbox_clicked,
            "text_pasted": text_pasted,
            "image_uploaded": image_uploaded,
            "post_clicked": post_clicked,
            "post_confirmed": post_confirmed,
        }

        failed_step = "NONE"
        engine_label = "Playwright" if tag_result.get("engine") == "playwright" else "TagUI"
        cause = f"All {engine_label} X publishing steps completed cleanly."
        how_to_fix = "No action needed."

        if not ok:
            if tagui_missing:
                failed_step = "script_runs"
                if in_docker:
                    cause = "Service is running inside the Docker container (/app), where TagUI CLI (/opt/tagui) and X11 desktop DISPLAY=:10.0 are not available."
                    how_to_fix = "Stop Docker (`docker compose down`) and run the Ubuntu host systemd service (`ai-automation-approval`) with `DISPLAY=:10.0`."
                else:
                    cause = "TagUI CLI binary (`tagui`) was not found in PATH or `/opt/tagui/src/tagui`."
                    how_to_fix = "Ensure TagUI is installed at `/opt/tagui` and symlinked to `/usr/local/bin/tagui` with executable permissions for user `ubuntu`."
            elif "Permission denied" in combined or "tagui_chrome.in" in combined:
                failed_step = "script_runs"
                cause = "TagUI lacked write permission inside `/opt/tagui` or `/app/storage/generated_content` (common after Docker created root-owned folders)."
                how_to_fix = "Run `sudo chown -R ubuntu:ubuntu /opt/ai-content-automation /opt/tagui` on EC2."
            elif "display" in combined.lower() or (os.name != "nt" and not tag_result.get("display")):
                failed_step = "script_runs"
                cause = f"X11 DISPLAY is missing or unreachable (`DISPLAY={tag_result.get('display')}`), so Chrome cannot launch on the XFCE desktop."
                how_to_fix = "Set `TAGUI_DISPLAY=:10.0` in `.env` and run under `User=ubuntu` with XRDP active."
            elif "timed out" in combined.lower():
                failed_step = "post_confirmed"
                cause = f"TagUI execution exceeded timeout ({tag_result.get('duration_s')}s)."
                how_to_fix = "Check if Chrome is frozen or prompting a dialog on RDP (`16.179.219.41`), run `pkill -f chrome`, and retry."
            elif page_opened == "FAIL":
                failed_step = "page_opened"
                if "LOGIN_REQUIRED" in markers:
                    cause = "X session is logged out (`x.com` redirected to `/login`)."
                    how_to_fix = "Connect via RDP (`16.179.219.41`), sign in to X once inside Chrome (profile `storage/x_chrome_profile` or default Chrome), and retry."
                else:
                    cause = "X Home (`https://x.com/home`) loaded without showing the inline composer textarea (`COMPOSER_NOT_FOUND`)."
                    how_to_fix = "Increase `TAGUI_WAIT_LOAD_SECONDS` (e.g. 15s) or verify Chrome loads `x.com/home` cleanly over RDP."
            elif textbox_clicked == "FAIL":
                failed_step = "textbox_clicked"
                cause = f"{engine_label} could not click or focus `main textarea[aria-multiline='true']` on X Home."
                how_to_fix = "Wait longer for X to finish rendering (`TAGUI_WAIT_LOAD_SECONDS=15`) and ensure no popup blocks the composer."
            elif text_pasted == "FAIL":
                failed_step = "text_pasted"
                cause = "Text typing into the X composer textarea did not register in the DOM (`TEXT_PASTE_FAILED`)."
                how_to_fix = "Verify the persistent X Chrome session is logged in and not blocked by a modal."
            elif image_uploaded == "FAIL":
                failed_step = "image_uploaded"
                cause = f"{engine_label} file upload did not attach an image preview before timeout (`IMAGE_NOT_ATTACHED`)."
                how_to_fix = "Verify image file exists locally and increase `TAGUI_WAIT_UPLOAD_SECONDS` (currently 20s)."
            elif post_clicked == "FAIL":
                failed_step = "post_clicked"
                cause = f"{engine_label} could not locate or click the X `Post` button (`tweetButtonInline`)."
                how_to_fix = "Check X UI over RDP (or error screenshot in `storage/generated_content/`) to see if a modal or char limit blocked Post."
            else:
                failed_step = "post_confirmed"
                cause = err_str or f"{engine_label} finished without confirming post submission (`Post published successfully` missing)."
                how_to_fix = "Inspect raw logs/error screenshot in `storage/generated_content/`."

        status = "COMPLETED" if ok else "FAILED"
        logger.info(
            "TagUIMonitorAgent [%s]: status=%s failed_step=%s steps=%s",
            workflow_id,
            status,
            failed_step,
            steps,
        )
        return {
            "agent": self.name,
            "engine": engine_label.lower(),
            "workflow_id": workflow_id,
            "status": status,
            "overall_ok": ok,
            "script_path": tag_result.get("script_path"),
            "duration_s": tag_result.get("duration_s"),
            "display": tag_result.get("display"),
            "returncode": tag_result.get("returncode"),
            "steps": steps,
            "failed_step": failed_step,
            "cause": cause,
            "how_to_fix": how_to_fix,
            "error_lines": error_lines,
        }
