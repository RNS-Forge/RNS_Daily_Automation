from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from config.settings import get_settings

logger = logging.getLogger(__name__)


class StorageService:
    """Supabase Storage with controlled local Windows storage fallback."""

    def __init__(self):
        self.settings = get_settings()

    def store_image(self, local_path: Path, workflow_id: str) -> dict[str, Any]:
        if not local_path.is_file():
            raise FileNotFoundError(f"Image file does not exist: {local_path}")

        file_size = local_path.stat().st_size
        filename = local_path.name
        storage_backend = "local"
        storage_path = str(local_path.resolve())
        remote_url: Optional[str] = None

        if self.settings.SUPABASE_URL and self.settings.SUPABASE_KEY:
            try:
                from supabase import create_client

                client = create_client(self.settings.SUPABASE_URL, self.settings.SUPABASE_KEY)
                bucket = self.settings.SUPABASE_STORAGE_BUCKET
                remote_key = f"{workflow_id}/{filename}"
                with local_path.open("rb") as fh:
                    client.storage.from_(bucket).upload(
                        remote_key,
                        fh,
                        file_options={"content-type": "image/png", "upsert": "true"},
                    )
                remote_url = client.storage.from_(bucket).get_public_url(remote_key)
                storage_backend = "supabase_storage"
                storage_path = f"{bucket}/{remote_key}"
            except Exception as exc:
                logger.warning(
                    "Supabase Storage upload unavailable (%s); keeping controlled local storage at %s",
                    exc,
                    local_path,
                )

        return {
            "filename": filename,
            "storage_path": storage_path,
            "local_path": str(local_path.resolve()),
            "remote_url": remote_url,
            "storage_backend": storage_backend,
            "file_type": "image/png",
            "file_size": file_size,
        }
