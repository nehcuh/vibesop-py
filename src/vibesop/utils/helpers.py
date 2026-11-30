"""Common helper functions for VibeSOP.

This module provides utility functions that are used across
multiple modules, promoting code reuse and consistency.
"""

import shutil
import stat
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from vibesop.constants import FileSystemSettings


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree, handling read-only files on Windows.

    Windows refuses to delete read-only files (e.g. git pack files), so
    retry them after clearing the read-only bit.

    Args:
        path: Directory tree to remove
    """

    def _onerror(_func: Any, _path: str, _excinfo: Any) -> None:
        # Change read-only files to writable and retry
        Path(_path).chmod(stat.S_IWRITE)
        _func(_path)

    shutil.rmtree(path, onexc=_onerror)


def normalize_path(path: Path) -> Path:
    """Normalize a file path.

    Resolves user home directory (~) and converts to absolute path.

    Args:
        path: Path to normalize

    Returns:
        Normalized absolute path
    """
    expanded = path.expanduser()
    resolved = expanded.resolve()
    return resolved


def ensure_directory(path: Path) -> Path:
    """Ensure a directory exists, creating it if necessary.

    Args:
        path: Directory path to ensure exists

    Returns:
        The directory path
    """
    path = normalize_path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_yaml_safe(path: Path) -> dict[str, Any]:
    """Load a YAML file safely with error handling.

    Args:
        path: Path to YAML file

    Returns:
        Parsed YAML data as dictionary

    Raises:
        FileNotFoundError: If file doesn't exist
        ValueError: If YAML parsing fails
        OSError: If file cannot be read
    """
    path = normalize_path(path)

    if not path.exists():
        raise FileNotFoundError(f"YAML file not found: {path}")

    try:
        yaml_parser = YAML()
        with path.open(encoding=FileSystemSettings.DEFAULT_ENCODING) as f:
            data = yaml_parser.load(f)
            return data if isinstance(data, dict) else {}

    except OSError as e:
        raise OSError(f"Failed to read YAML file {path}: {e}") from e

    except Exception as e:
        raise ValueError(f"Failed to parse YAML file {path}: {e}") from e


def write_yaml_safe(path: Path, data: dict[str, Any]) -> None:
    """Write data to YAML file safely.

    Args:
        path: Path to YAML file
        data: Data to write

    Raises:
        ValueError: If data serialization fails
        OSError: If file cannot be written
    """
    from vibesop.constants import FileSystemSettings
    from vibesop.utils.atomic_writer import write_text

    path = normalize_path(path)

    # Ensure parent directory exists
    ensure_directory(path.parent)

    try:
        from io import StringIO

        yaml_parser = YAML()
        yaml_parser.default_flow_style = False
        yaml_parser.representer.sort_base_mapping_type_on_output = False  # type: ignore[attr-defined]

        string_stream = StringIO()
        yaml_parser.dump(data, string_stream)
        yaml_content = string_stream.getvalue()

        write_text(path, yaml_content, encoding=FileSystemSettings.DEFAULT_ENCODING)

    except Exception as e:
        raise ValueError(f"Failed to serialize data to YAML: {e}") from e


def get_cache_path(base_dir: Path, *path_parts: str) -> Path:
    """Get a path within the cache directory (``<base_dir>/.vibe/cache``).

    Args:
        base_dir: Base directory for cache
        *path_parts: Additional path components

    Returns:
        Path within cache directory
    """
    from vibesop.constants import FileSystemSettings

    cache_dir = base_dir / FileSystemSettings.CONFIG_DIR / FileSystemSettings.CACHE_DIR
    return cache_dir.joinpath(*path_parts)


def get_config_path(base_dir: Path, *path_parts: str) -> Path:
    """Get a path within the configuration directory.

    Args:
        base_dir: Base directory for config
        *path_parts: Additional path components

    Returns:
        Path within config directory
    """
    from vibesop.constants import FileSystemSettings

    config_dir = base_dir / FileSystemSettings.CONFIG_DIR
    return config_dir.joinpath(*path_parts)


def merge_dicts(base: dict[str, Any], *overlays: dict[str, Any]) -> dict[str, Any]:
    """Deep merge multiple dictionaries.

    Later dictionaries override earlier ones. Nested dictionaries are
    merged recursively rather than replaced.

    Args:
        base: Base dictionary
        *overlays: Dictionaries to overlay on base

    Returns:
        Merged dictionary
    """
    result = base.copy()

    for overlay in overlays:
        for key, value in overlay.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = merge_dicts(result[key], value)
            else:
                result[key] = value

    return result


def truncate_text(text: str, max_length: int = 100, suffix: str = "...") -> str:
    """Truncate text to maximum length.

    Args:
        text: Text to truncate
        max_length: Maximum length
        suffix: Suffix to add if truncated

    Returns:
        Truncated text
    """
    if len(text) <= max_length:
        return text

    return text[: max_length - len(suffix)] + suffix


def format_timestamp(timestamp: float) -> str:
    """Format a timestamp as human-readable string.

    Args:
        timestamp: Unix timestamp

    Returns:
        Formatted timestamp string
    """
    from datetime import datetime

    dt = datetime.fromtimestamp(timestamp)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def calculate_age(timestamp: float) -> str:
    """Calculate human-readable age from timestamp.

    Args:
        timestamp: Unix timestamp

    Returns:
        Human-readable age string (e.g., "2 days ago")
    """
    from datetime import datetime

    dt = datetime.fromtimestamp(timestamp)
    delta = datetime.now() - dt

    seconds = delta.total_seconds()

    if seconds < 60:
        return f"{int(seconds)} seconds ago"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes} minute{'s' if minutes > 1 else ''} ago"
    elif seconds < 86400:
        hours = int(seconds / 3600)
        return f"{hours} hour{'s' if hours > 1 else ''} ago"
    else:
        days = int(seconds / 86400)
        return f"{days} day{'s' if days > 1 else ''} ago"
