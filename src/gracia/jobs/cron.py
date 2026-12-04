"""`DailyCron`: starts the stages that say `schedule = "daily"`, each as a job.

Nothing in gracia keeps time: something else calls `gracia jobs cron daily` once a day
(the cron of the system, a systemd timer; `gracia maintenance` is the other call, for
what belongs to no repository). A job is made for each stage that is scheduled, in each
repository.
"""

from pathlib import Path

from gracia.jobs import procs
from gracia.jobs.db import JobsDb
from gracia.jobs.job import validate_spec
from gracia.jobs.stage import Stage


class DailyCron:
    when = "daily"

    def __init__(self, repositories: list[str]):
        self.repositories = sorted(repositories)

    def specs(self) -> list[dict]:
        """The jobs of the day: a spec for each stage that is scheduled, in each of the
        repositories that it needs one in."""
        Stage.load_modules()
        found = []
        if not self.repositories:
            return found
        for cls in Stage.scheduled(self.when):
            for repo in self.repositories:
                found.append(
                    validate_spec(
                        {
                            "repo": repo,
                            "job": f"{self.when}_{cls.__name__}",
                            "stages": [{"stage": cls.__name__, "params": {}}],
                        }
                    )
                )
        return found

    def run(
        self,
        db: JobsDb,
        directory: Path,
        config: str | None = None,
        database: str | None = None,
        start: bool = True,
    ) -> list[str]:
        """Makes the jobs (and starts them): their ids."""
        ids = []
        for spec in self.specs():
            job_id = db.create(spec)
            (directory / job_id).mkdir(parents=True, exist_ok=True)
            if start:
                procs.start_job(db, job_id, directory, config, database)
            ids.append(job_id)
        return ids
