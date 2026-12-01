"""Complete archived visual fixtures for workflow tests that mock rendering."""
import base64
import os
from pathlib import Path

from auto_agents_2.browser_cache import cached_controller_browser
from auto_agents_2.design import prototype_routes

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jL1sAAAAASUVORK5CYII=")


def browser_cache_path():
    override = os.environ.get("AA2_BROWSER_CACHE")
    if override:
        return Path(override).expanduser().absolute()
    record = cached_controller_browser()
    if record:
        return Path(record["path"])
    return None


def prototype_rows(directory, actions, artifacts):
    image = artifacts.put(PNG, "screenshot")
    return [{"route": route, "resolved_route": resolved, "viewport": width, "status": 200, "errors": [],
             "actions": [action.model_dump() for action in actions if action.route == route], "image_artifact": image}
            for route, resolved in prototype_routes(directory, actions) for width in (1440, 390)]
