# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument

from uuid import uuid4

import pytest

from selfprivacy_api.jobs import Jobs, JobStatus
from selfprivacy_api.jobs.upgrade_system import rebuild_system
from selfprivacy_api.migrations.check_for_system_rebuild_jobs import (
    CheckForSystemRebuildJobs,
)


@pytest.mark.parametrize("operation", ["rebuild", "upgrade"])
async def test_queued_job_starts_after_api_restart(jobs, mocker, operation):
    job = jobs.add(operation, f"system.nixos.{operation}", "", progress=None)
    invocation = uuid4().hex
    start = mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.start_unit", new_callable=mocker.AsyncMock
    )
    mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.unit_state",
        side_effect=[(None, None), (invocation, "rebuild"), (invocation, "success")],
    )

    migration = CheckForSystemRebuildJobs()
    await migration.migrate()
    assert Jobs.get_job(str(job.uid)) == job
    assert await migration.is_migration_needed() is False
    start.assert_not_awaited()

    def check_running(_unit):
        assert Jobs.get_job(str(job.uid)).status == JobStatus.RUNNING

    start.side_effect = check_running
    await rebuild_system(job, upgrade=operation == "upgrade")
    start.assert_awaited_once_with(f"sp-nixos-{operation}.service")
    assert Jobs.get_job(str(job.uid)).status == JobStatus.FINISHED


async def test_finishes_unfinished_system_jobs(jobs):
    running_upgrade = jobs.add(
        type_id="system.nixos.upgrade",
        name="Upgrade",
        description="",
        status=JobStatus.RUNNING,
    )
    finished_rebuild = jobs.add(
        type_id="system.nixos.rebuild",
        name="Old rebuild",
        description="",
        status=JobStatus.FINISHED,
    )
    running_backup = jobs.add(
        type_id="backups.backup",
        name="Backup",
        description="",
        status=JobStatus.RUNNING,
    )
    migration = CheckForSystemRebuildJobs()

    assert await migration.is_migration_needed() is True

    await migration.migrate()

    updated = Jobs.get_job(str(running_upgrade.uid))
    assert updated is not None
    assert updated.status == JobStatus.ERROR
    assert updated.result is None
    assert updated.progress is None

    untouched_backup = Jobs.get_job(str(running_backup.uid))
    assert untouched_backup is not None
    assert untouched_backup.status == JobStatus.RUNNING

    untouched_finished = Jobs.get_job(str(finished_rebuild.uid))
    assert untouched_finished is not None
    assert untouched_finished.result is None

    assert await migration.is_migration_needed() is False


async def test_not_needed_with_no_jobs(jobs):
    assert await CheckForSystemRebuildJobs().is_migration_needed() is False


async def test_not_needed_when_system_jobs_finished(jobs):
    jobs.add(
        type_id="system.nixos.rebuild",
        name="Rebuild",
        description="",
        status=JobStatus.FINISHED,
    )
    jobs.add(
        type_id="system.nixos.upgrade",
        name="Upgrade",
        description="",
        status=JobStatus.ERROR,
    )

    assert await CheckForSystemRebuildJobs().is_migration_needed() is False


@pytest.mark.parametrize("activating", [False, True])
async def test_resume_matching_invocation(jobs, mocker, activating):
    import asyncio

    invocation = uuid4().hex
    job = jobs.add("Rebuild", "system.nixos.rebuild", "", progress=57)
    job.rebuild_invocation = invocation
    Jobs.update(job, JobStatus.RUNNING)
    start = mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.start_unit", new_callable=mocker.AsyncMock
    )
    mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.activation_started",
        return_value=activating,
    )
    state = mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.unit_state",
        return_value=(invocation, "rebuild"),
    )
    await CheckForSystemRebuildJobs().migrate()
    async with asyncio.timeout(5):
        while Jobs.get_job(str(job.uid)).progress == 57:
            await asyncio.sleep(0.05)
    resumed = Jobs.get_job(str(job.uid))
    assert resumed.status == JobStatus.RUNNING
    assert resumed.progress is None
    assert resumed.status_text == (
        "Activating the new system configuration..."
        if activating
        else "Rebuilding the system..."
    )
    state.return_value = (invocation, "success")
    async with asyncio.timeout(5):
        while Jobs.get_job(str(job.uid)).status == JobStatus.RUNNING:
            await asyncio.sleep(0.05)
    assert Jobs.get_job(str(job.uid)).progress == 100
    start.assert_not_called()


async def test_recover_result_after_later_invocation(jobs, mocker, tmp_path):
    import asyncio

    invocation = uuid4().hex
    job = jobs.add("Rebuild", "system.nixos.rebuild", "", progress=99)
    job.rebuild_invocation = invocation
    Jobs.update(job, JobStatus.RUNNING)
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / invocation).write_text("exit-code")
    (tmp_path / "sp-nixos-rebuild.service").write_text(f"{uuid4().hex} success")
    mocker.patch("selfprivacy_api.jobs.upgrade_system.STATE_DIR", tmp_path)
    await CheckForSystemRebuildJobs().migrate()
    async with asyncio.timeout(5):
        while Jobs.get_job(str(job.uid)).status == JobStatus.RUNNING:
            await asyncio.sleep(0.05)
    recovered = Jobs.get_job(str(job.uid))
    assert recovered.status == JobStatus.ERROR
    assert recovered.progress == 99
