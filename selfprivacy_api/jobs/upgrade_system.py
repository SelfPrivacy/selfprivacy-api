"""Start and observe the systemd invocation that applies a NixOS generation."""

import asyncio
import fcntl
import gettext
import logging
from pathlib import Path
from uuid import UUID

from pydantic import ByteSize
from systemd import journal

from selfprivacy_api.jobs import Job, Jobs, JobStatus
from selfprivacy_api.jobs.nix_progress import NixProgress
from selfprivacy_api.utils.huey import huey, huey_async_helper
from selfprivacy_api.utils.systemd import start_unit

_ = gettext.gettext
START_TIMEOUT = 60 * 5
RUN_TIMEOUT = 60 * 60
STATE_DIR = Path("/run/sp-rebuild-state")
logger = logging.getLogger(__name__)
SYSTEM_JOBS = {"system.nixos.rebuild", "system.nixos.upgrade"}


def unit_state(unit):
    try:
        invocation, phase = (STATE_DIR / unit).read_text().split()
        return UUID(invocation).hex, phase
    except FileNotFoundError:
        return None, None


def summary(counters):
    if "builds" in counters and "bytes" in counters:
        return _(
            "Builds: %(builds)s/%(builds_total)s. Downloaded: %(bytes)s/%(bytes_total)s."
        )
    if "builds" in counters:
        return _("Builds: %(builds)s/%(builds_total)s.")
    if "bytes" in counters:
        return _("Downloaded: %(bytes)s/%(bytes_total)s.")
    return _("Rebuilding the system...")


def uncertain(job):
    Jobs.update(
        job,
        JobStatus.ERROR,
        error=_("Could not confirm the system rebuild result."),
        **({"progress": None} if job.type_id in SYSTEM_JOBS else {}),
    )


async def observe(job, unit, reader):
    progress = NixProgress()
    previous = None
    while True:
        invocation, phase = unit_state(unit)
        if invocation != job.rebuild_invocation:
            try:
                invocation_id = UUID(job.rebuild_invocation).hex
                phase = (STATE_DIR / "results" / invocation_id).read_text().strip()
            except (FileNotFoundError, ValueError):
                uncertain(job)
                return
        if phase not in ("prepare", "rebuild"):
            if phase == "success":
                if job.type_id in SYSTEM_JOBS:
                    Jobs.update(
                        job,
                        JobStatus.FINISHED,
                        status_text="",
                        result=_("System rebuilt."),
                    )
            else:
                Jobs.update(
                    job,
                    JobStatus.ERROR,
                    status_text="",
                    error=_("System rebuild failed in %(unit)s (%(reason)s)."),
                    error_args={"unit": unit, "reason": phase},
                )
            return
        # Bound each drain so that terminal state and cancellation are checked
        # even when the producer continuously fills the journal.
        if not progress.incomplete:
            try:
                reader.process()
                for index, entry in enumerate(reader):
                    progress.feed(entry.get("MESSAGE"))
                    if index >= 4095:
                        break
            except (OSError, ValueError):
                logger.exception("Could not read rebuild activity for %s", unit)
                progress.incomplete = True
        percent, counters = progress.snapshot()
        message = (
            _("Updating flake inputs...") if phase == "prepare" else summary(counters)
        )
        status_args = {
            key: (
                ByteSize(value).human_readable(separator=" ")
                if key in ("bytes", "bytes_total")
                else value
            )
            for key, value in counters.items()
        }
        if (percent, status_args, message) != previous:
            args = {"progress": percent} if job.type_id in SYSTEM_JOBS else {}
            Jobs.update(
                job,
                JobStatus.RUNNING,
                status_text=message,
                status_text_args=status_args,
                **args,
            )
            previous = percent, status_args, message
        await asyncio.sleep(0.5)


async def rebuild_system(job: Job, upgrade: bool = False, *, resume=False):
    unit = "sp-nixos-upgrade.service" if upgrade else "sp-nixos-rebuild.service"
    try:
        # Invocation filtering permits replay from the beginning even for a
        # worker that attached after the first Nix activities were emitted.
        STATE_DIR.mkdir(exist_ok=True)
        with (STATE_DIR / (unit + ".lock")).open(
            "a"
        ) as lock, journal.Reader() as reader:
            while True:
                current = Jobs.get_job(str(job.uid))
                if current is None or current.status not in (
                    JobStatus.CREATED,
                    JobStatus.RUNNING,
                ):
                    return
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not resume:
                        Jobs.update(
                            job,
                            JobStatus.ERROR,
                            error=_("A system rebuild is already running."),
                        )
                        return
                    if not job.rebuild_invocation:
                        return
                    await asyncio.sleep(0.5)
            if resume:
                job = current
            if resume and not job.rebuild_invocation:
                uncertain(job)
                return
            if not resume:
                before, _phase = unit_state(unit)
                if current.status == JobStatus.CREATED:
                    Jobs.update(job, JobStatus.RUNNING)
                await start_unit(unit)
                async with asyncio.timeout(START_TIMEOUT):
                    while True:
                        invocation, _phase = unit_state(unit)
                        if invocation and invocation != before:
                            break
                        await asyncio.sleep(0.1)
                job.rebuild_invocation = invocation
                Jobs.update(job, JobStatus.RUNNING)
            reader.add_match(_SYSTEMD_INVOCATION_ID=job.rebuild_invocation)
            reader.seek_head()
            async with asyncio.timeout(RUN_TIMEOUT):
                await observe(job, unit, reader)
    except TimeoutError:
        Jobs.update(
            job,
            JobStatus.ERROR,
            error=_("System rebuild timed out waiting for %(unit)s."),
            error_args={"unit": unit},
        )
    except Exception:
        logger.exception("Could not observe %s for job %s", unit, job.uid)
        uncertain(job)


@huey.task()
def rebuild_system_task(job: Job, upgrade: bool = False):
    huey_async_helper.run_async(rebuild_system(job, upgrade))
