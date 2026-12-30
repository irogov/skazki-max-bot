import logging
from pathlib import Path
import random

logger = logging.getLogger(__name__)

BUNDLED_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
FONTS_DIR = BUNDLED_ASSETS_DIR / "fonts"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

_extra_dirs: list[Path] = []


def configure_assets_dirs(extra_dirs: tuple[Path, ...] | list[Path]) -> None:
    """Registers persistent data directories (e.g. /app/data/assets, /app/data) with priority."""
    global _extra_dirs
    _extra_dirs = [Path(d) for d in extra_dirs]
    logger.info("Assets search order: %s", [str(d) for d in _all_search_dirs()])


def _all_search_dirs() -> list[Path]:
    dirs: list[Path] = []
    for d in [*_extra_dirs, BUNDLED_ASSETS_DIR]:
        if d not in dirs:
            dirs.append(d)
    return dirs


def _list_images_in_dir(directory: Path, prefix: str | None = None) -> list[Path]:
    if not directory.is_dir():
        return []
    result: list[Path] = []
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        if prefix is None or path.stem.lower().startswith(f"{prefix.lower()}_"):
            result.append(path)
    return sorted(result)


def _find_candidates(prefix: str | None = None) -> list[Path]:
    """Collects matching images from persistent dirs first; falls back to bundled assets/."""
    persistent_hits: list[Path] = []
    for d in _extra_dirs:
        persistent_hits.extend(_list_images_in_dir(d, prefix))
    if persistent_hits:
        return persistent_hits
    return _list_images_in_dir(BUNDLED_ASSETS_DIR, prefix)


def pick_illustration(
    topic: str,
    exclude_filenames: set[str] | None = None,
) -> Path | None:
    """
    Приоритет подбора картинки:
    1) Тематическая (sleep_1..5, food_1..5, tidy_1..5 и т.д.) — сначала в /app/data/assets и /app/data, затем в assets/
    2) Универсальная сказочная (magic_1..5)
    3) Любая доступная картинка
    По возможности исключает файлы из exclude_filenames, чтобы иллюстрации не повторялись у одного пользователя.
    """
    candidates = _find_candidates(topic)
    if not candidates and topic != "magic":
        candidates = _find_candidates("magic")
    if not candidates:
        candidates = _find_candidates(None)
    if not candidates:
        return None

    if exclude_filenames:
        fresh = [p for p in candidates if p.name not in exclude_filenames]
        if fresh:
            return random.choice(fresh)

    return random.choice(candidates)


def resolve_illustration(filename: str | None, fallback_topic: str = "magic") -> Path | None:
    """Safely resolves a stored image filename inside configured assets directories only."""
    if isinstance(filename, str):
        clean_name = filename.strip()
        if (
            clean_name
            and "/" not in clean_name
            and "\\" not in clean_name
            and clean_name not in {".", ".."}
            and Path(clean_name).name == clean_name
            and Path(clean_name).suffix.lower() in IMAGE_EXTENSIONS
        ):
            for directory in _all_search_dirs():
                if not directory.is_dir():
                    continue
                try:
                    base_resolved = directory.resolve()
                    candidate = (directory / clean_name).resolve()
                    if candidate.is_relative_to(base_resolved) and candidate.is_file():
                        return candidate
                except OSError:
                    continue
    return pick_illustration(fallback_topic)
