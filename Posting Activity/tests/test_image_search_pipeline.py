from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from agents.image_search_pipeline import (
    ImageChecker,
    ImageFinder,
    ImageMatcher,
    ImageSearchManager,
    SearchQueryPlan,
)


def _png_bytes(width: int, height: int, color=(25, 90, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_image_checker_filters_small_and_svg_and_keeps_valid(tmp_path):
    small_resp = MagicMock(status_code=200, headers={"content-type": "image/png"}, content=_png_bytes(100, 100))
    svg_resp = MagicMock(status_code=200, headers={"content-type": "image/svg+xml"}, content=b"<svg></svg>" * 1000)
    good_resp = MagicMock(status_code=200, headers={"content-type": "image/png"}, content=_png_bytes(800, 500) + b"\x00" * 9000)

    mock_client = MagicMock()
    mock_client.__enter__.return_value.get.side_effect = [small_resp, svg_resp, good_resp]

    candidates = [
        {"url": "https://example.com/tiny.png", "alt": "tiny", "origin": "test", "query": "ai"},
        {"url": "https://example.com/icon.svg", "alt": "svg", "origin": "test", "query": "ai"},
        {"url": "https://example.com/hero.png", "alt": "AI neural network", "origin": "openverse_chrome", "query": "ai"},
    ]
    with patch("httpx.Client", return_value=mock_client):
        checked = ImageChecker().check_and_download(candidates, temp_dir=tmp_path)

    assert len(checked) == 1
    assert checked[0]["url"] == "https://example.com/hero.png"
    assert (checked[0]["width"], checked[0]["height"]) == (800, 500)
    assert checked[0]["temp_path"].is_file()


def test_image_search_manager_orchestrates_finder_checker_matcher(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.PROJECT_ROOT", tmp_path)
    from config.settings import reset_settings_cache

    reset_settings_cache()

    fake_finder = MagicMock(spec=ImageFinder)
    fake_finder.find_candidates.return_value = [
        {"url": "https://example.com/ai.png", "alt": "AI cluster", "origin": "openverse_chrome", "query": "ai cluster"}
    ]

    temp_img = tmp_path / "cand.png"
    Image.new("RGB", (900, 500), color=(40, 100, 190)).save(temp_img)

    fake_checker = MagicMock(spec=ImageChecker)
    fake_checker.check_and_download.return_value = [
        {
            "url": "https://example.com/ai.png",
            "alt": "AI cluster",
            "origin": "openverse_chrome",
            "query": "ai cluster",
            "temp_path": temp_img,
            "width": 900,
            "height": 500,
            "aspect": 1.8,
        }
    ]

    fake_matcher = MagicMock(spec=ImageMatcher)
    fake_matcher.select_best_match.return_value = {
        "url": "https://example.com/ai.png",
        "alt": "AI cluster",
        "origin": "openverse_chrome",
        "temp_path": temp_img,
        "match_score": 92,
        "match_reason": "Clean AI infrastructure visual",
    }

    mgr = ImageSearchManager(finder=fake_finder, checker=fake_checker, matcher=fake_matcher)
    mgr.build_search_plan = MagicMock(
        return_value=SearchQueryPlan(queries=["ai cluster"], ideal_visual_description="AI hardware")
    )

    out = mgr.run(
        workflow_id="wf-img-test",
        source_url="https://example.com/article",
        headline="AI Cluster Breakthrough",
        summary="New distributed inference cluster.",
        test_mode=True,
    )

    assert out["provider"] == "google_image_search"
    assert out["local_path"].is_file()
    assert out["local_path"].parent == tmp_path / "downloads"
    assert out["match_score"] == 92

    # Verify Google Images JSON/HTML high-res extraction skips watermarked/UI domains
    sample_html = (
        '<script>AF_initDataCallback(["https://example.org/ai-chip.jpg", 1200, 800], '
        '["https://www.shutterstock.com/blocked.jpg", 1000, 600]);</script>'
        '<img src="https://cdn.example.com/diagram.png" />'
        '<img src="https://ssl.gstatic.com/ui/logo.png" />'
    )
    urls = ImageFinder()._extract_google_image_urls(sample_html)
    assert "https://example.org/ai-chip.jpg" in urls
    assert "https://cdn.example.com/diagram.png" in urls
    assert all("shutterstock" not in u and "gstatic" not in u for u in urls)

    # Verify strict ImageMatcher rejects low-score/unrelated images cleanly without blind fallback
    from types import SimpleNamespace
    cand_img = tmp_path / "unrelated.png"
    Image.new("RGB", (800, 500), color=(90, 90, 90)).save(cand_img)
    mock_structured = MagicMock()
    mock_structured.invoke.return_value = SimpleNamespace(
        best_index=0, is_suitable=False, relevance_score=40, reason="Unrelated generic visual."
    )
    mock_chat = MagicMock()
    mock_chat.with_structured_output.return_value = mock_structured
    mock_gem = MagicMock()
    mock_gem.build_chat_model.return_value = mock_chat
    with patch("agents.image_search_pipeline.GeminiService", return_value=mock_gem):
        rejected = ImageMatcher().select_best_match(
            checked_candidates=[{"url": "https://example.com/u.png", "alt": "u", "temp_path": cand_img, "width": 800, "height": 500}],
            headline="OpenAI GPT-5 Release",
            summary="Model architecture update.",
            ideal_visual="OpenAI GPT-5 chart",
            test_mode=False,
        )
    assert rejected is None
    reset_settings_cache()
