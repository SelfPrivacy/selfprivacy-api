import json

import pytest
from sdbus.exceptions import SdBusUnmappedMessageError

from selfprivacy_api.graphql.subscriptions.jobs import job_updates
from selfprivacy_api.jobs import JobStatus
from selfprivacy_api.jobs.nix_progress import NixProgress
from selfprivacy_api.jobs.upgrade_system import observe
from tests.test_graphql.test_jobs import api_jobs
from tests.test_jobs import jobs  # noqa: F401  fixture


def test_revised_totals_and_terminal_cap():
    progress = NixProgress()

    def feed(**event):
        progress.feed("@nix " + json.dumps(event))

    def snapshot(key, done, expected):
        feed(action="result", id=key, type=105, fields=[done, expected, 0, 0])
        return progress.snapshot()[0]

    assert progress.snapshot()[0] is None
    feed(action="start", id=1, type=104)
    feed(action="start", id=2, type=101)
    assert snapshot(1, 1, 2) == 50
    assert snapshot(2, 90, 100) == 70
    assert snapshot(1, 1, 4) == 57
    assert snapshot(2, 100, 100) == 62
    assert snapshot(1, 4, 4) == 99
    assert snapshot(3, 0, 1) is None


@pytest.mark.parametrize(
    ("result", "status", "percent"),
    [("success", JobStatus.FINISHED, 100), ("exit-code", JobStatus.ERROR, 99)],
)
async def test_worker_progress(jobs, mocker, result, status, percent):  # noqa: F811
    job = jobs.add("Rebuild", "system.nixos.rebuild", "", progress=None)
    job.rebuild_invocation = "test-run"
    proxy = mocker.patch("selfprivacy_api.utils.systemd.systemd_proxy")
    proxy.return_value.get_unit_processes = mocker.AsyncMock(
        side_effect=[
            SdBusUnmappedMessageError("Unit not available"),
            [("/system.slice/example", 41, "systemd-run --unit=unrelated")],
        ]
    )
    reader = mocker.MagicMock()
    reader.__iter__.side_effect = [
        iter(
            [
                {"MESSAGE": '@nix {"action":"start","id":2,"type":101}'},
                {
                    "MESSAGE": '@nix {"action":"result","id":2,"type":105,"fields":[1572864,3145728,1,0]}'
                },
            ]
        ),
        iter(
            [
                {"MESSAGE": '@nix {"action":"start","id":1,"type":104}'},
                {
                    "MESSAGE": '@nix {"action":"result","id":2,"type":105,"fields":[3145728,3145728,0,0]}'
                },
                {
                    "MESSAGE": '@nix {"action":"result","id":1,"type":105,"fields":[2,2,0,0]}'
                },
            ]
        ),
    ]
    mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.unit_state",
        side_effect=[("test-run", phase) for phase in ("rebuild", "rebuild", result)],
    )
    sleep = mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.asyncio.sleep",
        new_callable=mocker.AsyncMock,
    )
    updates = []

    def record_progress(_delay):
        saved = jobs.get_job(str(job.uid))
        updates.append((saved.progress, saved.status_text % saved.status_text_args))

    sleep.side_effect = record_progress

    await observe(job, "sp-nixos-rebuild.service", reader)

    assert updates == [
        (50, "Downloaded: 1.5 MiB/3.0 MiB."),
        (99, "Builds: 2/2. Downloaded: 3.0 MiB/3.0 MiB."),
    ]
    saved = jobs.get_job(str(job.uid))
    assert (saved.status, saved.progress) == (status, percent)


@pytest.mark.parametrize(
    ("operation", "result", "status", "percent"),
    [
        ("rebuild", "success", JobStatus.FINISHED, 100),
        ("upgrade", "exit-code", JobStatus.ERROR, None),
    ],
)
async def test_activation_progress(
    jobs,  # noqa: F811
    mocker,
    operation,
    result,
    status,
    percent,
):
    unit = f"sp-nixos-{operation}.service"
    job = jobs.add(operation, f"system.nixos.{operation}", "", progress=99)
    job.rebuild_invocation = "test-run"
    jobs.update(job, JobStatus.RUNNING)
    mocker.patch(
        "selfprivacy_api.jobs.upgrade_system.unit_state",
        side_effect=[("test-run", phase) for phase in ("rebuild", "rebuild", result)],
    )
    proxy = mocker.patch("selfprivacy_api.utils.systemd.systemd_proxy")
    processes = mocker.AsyncMock(
        return_value=[
            (
                f"/system.slice/{unit}",
                42,
                (
                    "/run/current-system/sw/bin/systemd-run --pipe "
                    "--unit=nixos-rebuild-switch-to-configuration "
                    "/nix/store/example/bin/switch-to-configuration switch"
                ),
            )
        ]
    )
    proxy.return_value.get_unit_processes = processes
    reader = mocker.MagicMock()
    updates = []

    async def record(_delay):
        saved = jobs.get_job(str(job.uid))
        updates.append((saved.status, saved.progress, saved.status_text))

    mocker.patch("selfprivacy_api.jobs.upgrade_system.asyncio.sleep", record)
    await observe(job, unit, reader)
    activation = (JobStatus.RUNNING, None, "Activating the new system configuration...")
    assert updates == [activation, activation]
    processes.assert_awaited_once_with(unit)
    reader.process.assert_not_called()
    saved = jobs.get_job(str(job.uid))
    assert (saved.status, saved.progress) == (status, percent)


async def test_job_progress_through_query_and_subscription(
    authorized_client,
    jobs,  # noqa: F811
    mocker,
):
    async def notifications():
        while True:
            yield {}

    mocker.patch(
        "selfprivacy_api.graphql.subscriptions.jobs.job_notifications", notifications
    )
    job = jobs.add("Rebuild", "system.nixos.rebuild", "", progress=None)
    stream = job_updates("en")
    try:
        for value in (None, 70, 57, None, 99, 100):
            if value == 100:
                jobs.update(job, JobStatus.FINISHED)
            else:
                jobs.update(job, JobStatus.RUNNING, progress=value)
            assert api_jobs(authorized_client)[0]["progress"] == value
            assert (await anext(stream))[0].progress == value
    finally:
        await stream.aclose()


def test_expected_contributions_are_replaced_and_removed_on_stop():
    progress = NixProgress()
    for event in [
        {"id": 0, "action": "start", "type": 0},
        {"id": 0, "action": "result", "type": 106, "fields": [104, 8]},
        {"id": 0, "action": "result", "type": 106, "fields": [104, 6]},
        {"id": 1, "action": "start", "type": 104},
        {"id": 1, "action": "result", "type": 105, "fields": [2, 4, 1, 0]},
        {"id": 1, "action": "result", "type": 105, "fields": [2, 4, 1, 0]},
    ]:
        progress.feed("@nix " + json.dumps(event))
    assert progress.snapshot() == (33, {"builds": 2, "builds_total": 6})
    progress.feed('@nix {"id": 0, "action": "stop"}')
    assert progress.snapshot()[0] == 50
    progress.feed('@nix {"id": 1, "action": "stop"}')
    assert progress.snapshot() == (99, {"builds": 2, "builds_total": 2})
