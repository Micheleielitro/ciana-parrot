"""Gemini CLI bridge package."""

import logging

from .bridge import GeminiBridge

logger = logging.getLogger(__name__)


async def setup_bridge(config, channel) -> None:
    """Wire Gemini CLI bridge to a channel, if enabled.

    Handles bridge creation, availability check, and mode handler registration.
    """
    if not config.gemini_cli.enabled:
        return

    # Lazy import to avoid circular deps
    from ...channels.telegram.handlers.gemini import GeminiHandler

    bridge = GeminiBridge(config)
    available, version = await bridge.check_available()
    if available:
        logger.info("Gemini CLI bridge ready: %s", version)
    else:
        logger.warning("Gemini CLI bridge not reachable: %s", version)

    channel.register_mode_handler(lambda app, send: GeminiHandler(bridge, app, send))
