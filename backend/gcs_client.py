"""Download diagnostic files from GCS after a collection workflow completes."""

import asyncio
import logging
from pathlib import Path

from google.cloud import storage  # type: ignore
from google.oauth2 import service_account  # type: ignore

from .config import settings

logger = logging.getLogger(__name__)

# Binary files — skip auto-download, parse on demand during AI analysis.
_SKIP_AUTO_DOWNLOAD = {"heap_dump", "jfr_profile"}

# Root dir for all downloaded job files  (cleared on restart)
_DOWNLOAD_ROOT = Path("/tmp/jvm-analyser")


def local_dir(job_id: str) -> Path:
    p = _DOWNLOAD_ROOT / job_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def _parse_gcs_path(gcs_path: str) -> tuple[str, str]:
    """Return (bucket, blob_name) from a gs://bucket/blob path."""
    if not gcs_path.startswith("gs://"):
        raise ValueError(f"Not a GCS path: {gcs_path}")
    without_prefix = gcs_path[5:]
    slash = without_prefix.index("/")
    return without_prefix[:slash], without_prefix[slash + 1:]


_storage_client: storage.Client | None = None


def _gcs_client() -> storage.Client:
    global _storage_client
    if _storage_client is None:
        key_path = settings.gcs_sa_key_path
        if key_path:
            creds = service_account.Credentials.from_service_account_file(key_path)
            _storage_client = storage.Client(credentials=creds)
        else:
            _storage_client = storage.Client()  # fall back to ADC
    return _storage_client


async def download_file(gcs_path: str, dest: Path) -> None:
    """Download a single GCS object to dest (runs in a thread pool)."""
    bucket_name, blob_name = _parse_gcs_path(gcs_path)

    def _do_download() -> None:
        client = _gcs_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        blob.download_to_filename(str(dest))

    await asyncio.to_thread(_do_download)
    logger.info(f"Downloaded {gcs_path} → {dest}")


async def download_text_files(
    job_id: str, gcs_paths: dict[str, str]
) -> dict[str, str]:
    """
    Download all non-binary diagnostics for a job concurrently.
    Returns a mapping of command_type → local file path for every file that succeeded.
    """
    dest_dir = local_dir(job_id)
    tasks = {}

    for command_type, gcs_path in gcs_paths.items():
        if command_type in _SKIP_AUTO_DOWNLOAD:
            continue
        filename = gcs_path.split("/")[-1]
        dest = dest_dir / filename
        tasks[command_type] = (gcs_path, dest)

    results: dict[str, str] = {}

    async def _fetch(cmd: str, gcs_path: str, dest: Path) -> None:
        try:
            await download_file(gcs_path, dest)
            results[cmd] = str(dest)
        except Exception as e:
            logger.warning(f"Failed to download {cmd} ({gcs_path}): {e}")

    await asyncio.gather(*[
        _fetch(cmd, gcs_path, dest)
        for cmd, (gcs_path, dest) in tasks.items()
    ])

    return results


async def download_single(job_id: str, command_type: str, gcs_path: str) -> str:
    """Download one file on demand (used for heap_dump). Returns local path."""
    dest_dir = local_dir(job_id)
    filename = gcs_path.split("/")[-1]
    dest = dest_dir / filename
    if not dest.exists():
        await download_file(gcs_path, dest)
    return str(dest)
