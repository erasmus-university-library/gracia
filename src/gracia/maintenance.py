"""Upkeep of the application, not of a repository: `gracia maintenance` (once a day,
from the cron of the system or a systemd timer, next to `gracia jobs cron daily`, which
starts the jobs of the repositories). It is a function and not a job: a job belongs to
a repository, and what is done here is shared by all of them.
"""

import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from gracia.files import staging_dir, uploads_dir

MAX_AGE_HOURS = 24


@dataclass
class Cleaned:
    removed: list[str] = field(
        default_factory=list
    )  # "uploads/<uuid>", "staging/<hash>"
    failed: dict[str, str] = field(default_factory=dict)  # the same, and why not


def age_of(path: Path) -> float:
    """The time of the last change of a directory and of what is in it (the last write
    to a file, the last name added)."""
    newest = 0.0
    for found in (path, *path.iterdir()):
        newest = max(newest, found.lstat().st_mtime)
    return newest


def clean_uploads(settings, max_age_hours: float = MAX_AGE_HOURS) -> Cleaned:
    """Takes away what uploads leave behind: the directories of the uploads directory
    (a tus upload, finished or not) and of the staging directory (a file that waits for
    the change events worker, under its SHA-512) that nobody has touched for
    `max_age_hours`. What is not a directory (and a link) is not what an upload makes:
    it is left alone."""
    limit = time.time() - max_age_hours * 3600
    cleaned = Cleaned()
    for kind, root in (
        ("uploads", uploads_dir(settings)),
        ("staging", staging_dir(settings)),
    ):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            name = f"{kind}/{entry.name}"
            try:
                if entry.is_symlink() or not entry.is_dir() or age_of(entry) > limit:
                    continue
                shutil.rmtree(entry)
            except FileNotFoundError:
                continue  # taken away meanwhile, by a request that ended it
            except OSError as err:
                cleaned.failed[name] = str(err)
                continue
            cleaned.removed.append(name)
    return cleaned


def run(settings, max_age_hours: float = MAX_AGE_HOURS) -> Cleaned:
    """Everything that is done, in turn (now only the uploads)."""
    return clean_uploads(settings, max_age_hours)
