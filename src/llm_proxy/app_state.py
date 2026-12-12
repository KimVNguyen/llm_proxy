"""Typed application state container and FastAPI Depends provider."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from fastapi import Depends, Request

from llm_proxy.config import Settings
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol

if TYPE_CHECKING:
    from llm_proxy.db import NodeSelector
    from llm_proxy.ui.status_cache import NodeStatusCache


@dataclass
class AppState:
    """Typed runtime dependencies attached to FastAPI application state."""

    settings: Settings
    db: DatabaseProtocol
    http_client: httpx.AsyncClient
    power_manager: PowerManagerProtocol
    batch_enqueue_fn: Any
    node_selector: "NodeSelector"
    status_cache: "NodeStatusCache"


def get_app_state(request: Request) -> AppState:
    """Return the typed AppState container from FastAPI request.app.state."""
    container = getattr(request.app.state, "container", None)
    if isinstance(container, AppState):
        return container
    from llm_proxy.db import NodeSelector
    from llm_proxy.ui.status_cache import NodeStatusCache

    raw = request.app.state
    return AppState(
        settings=raw.settings,
        db=raw.db,
        http_client=raw.http_client,
        power_manager=raw.power_manager,
        batch_enqueue_fn=getattr(raw, "batch_enqueue_fn", None),
        node_selector=getattr(raw, "node_selector", None) or NodeSelector(raw.db),
        status_cache=getattr(raw, "status_cache", None) or NodeStatusCache(),
    )


AppStateDep = Annotated[AppState, Depends(get_app_state)]
