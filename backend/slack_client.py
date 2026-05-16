"""HTTP client that calls the Slack trigger bot /api/trigger endpoint."""

import logging
from urllib.parse import unquote

import httpx

from .config import settings

logger = logging.getLogger(__name__)

# Maps environment names to Slack bot command names (as registered in app.py)
_ENV_TO_COMMAND = {
    "prod": "/sre-prod",
    "staging": "/sre-staging",
    "dev": "/sre-dev",
}


def _build_collect_text(
    csp: str,
    cluster: str,
    pod: str,
    container: str | None,
    commands: list[str] | None = None,
) -> str:
    text = f"memory-metrics collect --cluster={csp}/{cluster} --pod={pod}"
    if container:
        text += f" --container={container}"
    if commands is not None:
        text += f" --commands={','.join(commands)}"
    return text


async def trigger_collection(
    env: str,
    csp: str,
    cluster: str,
    pod: str,
    container: str | None,
    commands: list[str] | None = None,
) -> dict[str, str]:
    """
    POST to /api/trigger on the slack bot and return the gcs_paths dict from the result.

    Blocks until the workflow finishes (or times out). Call this inside an asyncio task.
    """
    command = _ENV_TO_COMMAND.get(env, "/sre-staging")
    text = _build_collect_text(csp, cluster, pod, container, commands)

    payload = {
        "command": command,
        "text": text,
        "user_id": settings.slack_bot_user_id,
        "user_name": settings.slack_bot_user_name,
        "channel_name": settings.slack_bot_channel_name,
    }

    url = f"{settings.slack_bot_url}/api/trigger"
    logger.info("Outgoing request:\n  POST %s\n  payload: %s", url, payload)

    async with httpx.AsyncClient(timeout=settings.trigger_timeout_seconds) as client:
        response = await client.post(url, json=payload)

    logger.info(
        "Response: %s %s\n  body: %s",
        response.status_code,
        response.reason_phrase,
        response.text[:2000],
    )
    response.raise_for_status()

    body = response.json()

    return _extract_gcs_paths(body)


def _extract_gcs_paths(body: dict) -> dict[str, str]:
    """
    Parse the Slack response JSON produced by MemoryMetricsResponse.json().

    The response embeds GCS paths inside Slack block-kit `actions` blocks as button URLs.
    We also handle the case where the caller inlines gcs_paths directly (for future use).
    """
    # Direct gcs_paths field (non-Slack callers may return this)
    if "gcs_paths" in body:
        return body["gcs_paths"]

    gcs_paths: dict[str, str] = {}

    # The MemoryMetricsResponse encodes each GCS path as a button URL in an actions block.
    # Button text is "View {label} in GCS"; we reverse the label → command_type mapping.
    for block in body.get("blocks", []):
        if block.get("type") != "actions":
            continue
        for element in block.get("elements", []):
            label_text: str = element.get("text", {}).get("text", "")
            url: str = element.get("url", "")
            if label_text.startswith("View ") and label_text.endswith(" in GCS") and url:
                label = label_text[len("View "):-len(" in GCS")]
                command_type = label.replace("-", "_")
                gcs_paths[command_type] = _console_url_to_gcs_path(url)

    return gcs_paths


def _console_url_to_gcs_path(console_url: str) -> str:
    """
    Convert a GCS console URL back to a gs:// path.

    Console URL format:
    https://console.cloud.google.com/storage/browser/_details/{bucket}/{object};project=...
    """
    marker = "/storage/browser/_details/"
    idx = console_url.find(marker)
    if idx == -1:
        return console_url

    path = console_url[idx + len(marker):]
    path = path.split(";")[0]  # strip ;project=...
    path = unquote(path)       # decode %2B → + etc. so GCS SDK doesn't double-encode
    return f"gs://{path}"
