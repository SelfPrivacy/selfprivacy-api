import asyncio

from selfprivacy_api.jobs import Jobs, JobStatus
from selfprivacy_api.jobs.upgrade_system import SYSTEM_JOBS, rebuild_system
from selfprivacy_api.migrations.migration import Migration

_observers: set[asyncio.Task] = set()


class CheckForSystemRebuildJobs(Migration):
    """Check if there are unfinished system rebuild jobs and finish them"""

    def get_migration_name(self) -> str:
        return "check_for_system_rebuild_jobs"

    def get_migration_description(self) -> str:
        return "Check if there are unfinished system rebuild jobs and finish them"

    async def is_migration_needed(self) -> bool:
        return any(self._unfinished(job) for job in Jobs.get_jobs())

    @staticmethod
    def _unfinished(job):
        return job.type_id in SYSTEM_JOBS and job.status in (
            JobStatus.CREATED,
            JobStatus.RUNNING,
        )

    async def migrate(self) -> None:
        for job in Jobs.get_jobs():
            if self._unfinished(job):
                recovery = rebuild_system(
                    job, job.type_id == "system.nixos.upgrade", resume=True
                )
                if job.rebuild_invocation is None:
                    await recovery
                else:
                    observer = asyncio.create_task(recovery)
                    _observers.add(observer)
                    observer.add_done_callback(_observers.discard)
