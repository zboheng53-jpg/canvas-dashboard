"""Per-user display preferences for the dashboard overview."""

from storage import locked_json_update, read_json_file
from user_paths import user_dir


TODO_SOURCES = (
    "canvas",
    "haoke",
    "zhixuemeng",
    "zhihuishu",
    "ketangpai",
    "tongjioj",
    "project",
    "custom",
)
COMPLETED_RETENTION_CHOICES = (0, 3, 7, 14, 30)
DEFAULT_COMPLETED_RETENTION_DAYS = 7

_DEFAULTS = {
    "version": 3,
    "visible_todo_sources": list(TODO_SOURCES),
    "completed_retention_days": DEFAULT_COMPLETED_RETENTION_DAYS,
}


def _path(username: str):
    return user_dir(username) / "dashboard_preferences.json"


def _normalize_retention_days(value) -> int:
    if type(value) is int and value in COMPLETED_RETENTION_CHOICES:
        return value
    return DEFAULT_COMPLETED_RETENTION_DAYS


def _normalized(data) -> dict:
    if not isinstance(data, dict):
        return dict(
            _DEFAULTS,
            visible_todo_sources=list(TODO_SOURCES),
            completed_retention_days=DEFAULT_COMPLETED_RETENTION_DAYS,
        )
    visible = data.get("visible_todo_sources")
    if not isinstance(visible, list):
        visible = list(TODO_SOURCES)
    else:
        visible_set = {source for source in visible if source in TODO_SOURCES}
        if int(data.get("version") or 1) < 2:
            visible_set.add("tongjioj")
        visible = [source for source in TODO_SOURCES if source in visible_set]
    return {
        **data,
        "version": 3,
        "visible_todo_sources": visible,
        "completed_retention_days": _normalize_retention_days(data.get("completed_retention_days")),
    }


def load(username: str) -> dict:
    return _normalized(read_json_file(_path(username), _DEFAULTS))


def completed_retention_days(username: str) -> int:
    return int(load(username).get("completed_retention_days", DEFAULT_COMPLETED_RETENTION_DAYS))


def save_preferences(
    username: str,
    *,
    visible_sources: list[str] | None = None,
    completed_retention_days: int | None = None,
) -> dict:
    visible_set = set(visible_sources) if visible_sources is not None else None

    def update(current):
        preferences = _normalized(current)
        if visible_set is not None:
            preferences["visible_todo_sources"] = [
                source for source in TODO_SOURCES if source in visible_set
            ]
        if completed_retention_days is not None:
            preferences["completed_retention_days"] = _normalize_retention_days(completed_retention_days)
        return preferences

    return _normalized(locked_json_update(_path(username), _DEFAULTS, update))


def save_visible_todo_sources(username: str, visible_sources: list[str]) -> dict:
    return save_preferences(username, visible_sources=visible_sources)
