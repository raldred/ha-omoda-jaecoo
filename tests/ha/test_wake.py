"""Native wake wiring and safety checks, with every vehicle call mocked."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest
from conftest import DOMAIN, VIN, VIN_2
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.omoda_jaecoo import coordinator as coordinator_module
from custom_components.omoda_jaecoo.commands import (
    CommandCancelled,
    CommandClient,
    CommandError,
    CommandOutcomeUnknown,
    WakeQuotaExceeded,
    WakeRejected,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


async def setup(hass, entry, *, enabled=True, pin=True, blocked=False, both=False):
    entry.add_to_hass(hass)
    data = {**entry.data, "pin_blocked": blocked}
    if not pin:
        data.pop("control_pin")
    elif isinstance(pin, str):
        data["control_pin"] = pin
    if both:
        data["selected_vins"] = [VIN, VIN_2]
    hass.config_entries.async_update_entry(
        entry, data=data, options={"enable_controls": enabled}
    )
    client = AsyncMock(spec=CommandClient)
    with patch(f"custom_components.{DOMAIN}.CommandClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    client.async_wake.assert_not_awaited()
    return entry.runtime_data, client


def get_button(hass, vin):
    return er.async_get(hass).async_get_entity_id("button", DOMAIN, f"eu_{vin}_wake")


async def submit(vin, *, on_send):
    on_send()


async def test_real_button_registry_and_press(hass, entry, mock_api, monkeypatch):
    coord, client = await setup(hass, entry, both=True)
    registry = er.async_get(hass)
    button = get_button(hass, VIN)
    other_button = get_button(hass, VIN_2)
    for entity_id in (button, other_button):
        assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None

    await coord.async_refresh()
    await hass.services.async_call(
        DOMAIN, "refresh_status", {"config_entry_id": entry.entry_id}, blocking=True
    )
    client.async_wake.assert_not_awaited()
    registry.async_update_entity(button, disabled_by=None)
    client.async_wake.side_effect = submit
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_DELAYS", ())
    with patch(f"custom_components.{DOMAIN}.CommandClient", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(button).attributes["last_wake_status"] == "not_requested"
    assert hass.states.get(other_button) is None
    client.async_wake.assert_not_awaited()

    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert client.async_wake.await_args.args == (VIN,)
    assert client.async_wake.await_count == 1
    assert hass.states.get(button).attributes["last_wake_status"] == "accepted_unconfirmed"
    assert entry.runtime_data.last_command_status == {}


@pytest.mark.parametrize(
    "opts", [{"enabled": False}, {"pin": False}, {"pin": "123"}, {"blocked": True}, {}]
)
async def test_wake_preflight_blocks_disabled_pin_blocked_and_unselected(
    hass, entry, mock_api, opts
):
    coord, client = await setup(hass, entry, **opts)
    if not opts.get("enabled", True):
        assert get_button(hass, VIN) is None
    assert get_button(hass, VIN_2) is None
    with pytest.raises(HomeAssistantError):
        await coord.async_wake(VIN if opts else VIN_2)
    client.async_wake.assert_not_awaited()


@pytest.mark.parametrize(
    "error, status, cooldown",
    [
        (None, "accepted_unconfirmed", 300),
        (CommandOutcomeUnknown("unknown"), "unknown_outcome", 300),
        (CommandCancelled(), "unknown_outcome", 300),
        (WakeRejected("denied"), "rejected", 300),
        (WakeQuotaExceeded(900), "quota_exceeded", 900),
        (CommandError("Preflight failed"), "not_sent", 0),
    ],
)
async def test_account_cooldown_and_no_retry(
    hass, entry, mock_api, monkeypatch, error, status, cooldown
):
    coord, client = await setup(hass, entry, both=True)
    # Use an exact clock value to test the cooldown boundary without float rounding.
    now = 1_000
    monkeypatch.setattr(
        coordinator_module,
        "time",
        SimpleNamespace(monotonic=lambda: now, time=lambda: 1_800_000_000 + now),
    )
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_DELAYS", ())

    async def outcome(vin, *, on_send):
        if cooldown:
            on_send()
        if error is not None:
            raise error

    client.async_wake.side_effect = outcome
    if error is None:
        await coord.async_wake(VIN)
    else:
        expected = (
            asyncio.CancelledError
            if isinstance(error, asyncio.CancelledError)
            else HomeAssistantError
        )
        with pytest.raises(expected):
            await coord.async_wake(VIN)
    assert coord.last_wake_status[VIN] == status
    assert coord.last_command_status == {}
    with pytest.raises(HomeAssistantError, match="30 seconds"):
        await coord.async_lock(VIN_2, True)
    if cooldown:
        now += cooldown - 1
        with pytest.raises(HomeAssistantError, match="Wait 1s"):
            await coord.async_wake(VIN_2)
        with patch(f"custom_components.{DOMAIN}.CommandClient", return_value=client):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        coord = entry.runtime_data
        with pytest.raises(HomeAssistantError, match="Wait 1s"):
            await coord.async_wake(VIN_2)
        now += 1
    else:
        now += 30
    client.async_wake.assert_awaited_once()
    client.async_lock.assert_not_awaited()
    client.async_wake.side_effect = submit
    await coord.async_wake(VIN_2)
    assert client.async_wake.await_count == 2


@pytest.mark.parametrize("first", ["wake", "lock"])
async def test_wake_and_lock_share_account_lock(hass, entry, mock_api, monkeypatch, first):
    coord, client = await setup(hass, entry, both=True)
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_DELAYS", ())
    monkeypatch.setattr(coordinator_module, "LOCK_STATUS_DELAYS", ())
    started, release = asyncio.Event(), asyncio.Event()

    async def held(*args, on_send=None):
        if on_send:
            on_send()
        started.set()
        await release.wait()

    client.async_lock.side_effect = client.async_wake.side_effect = held

    async def wake():
        await coord.async_wake(VIN)

    async def lock():
        await coord.async_lock(VIN_2, True)

    first_call, second_call = (wake, lock) if first == "wake" else (lock, wake)
    task = asyncio.create_task(first_call())
    try:
        async with asyncio.timeout(2):
            await started.wait()
        with pytest.raises(HomeAssistantError, match="in progress"):
            await second_call()
    finally:
        release.set()
        await task
    assert client.async_wake.await_count + client.async_lock.await_count == 1


def report(when):
    return {"reportTime": when.isoformat(), "dumpEnergy": 70}


@pytest.mark.parametrize("fresh", [True, False])
async def test_wake_feedback_checks_source_time_and_dispatch_baseline(
    hass, entry, mock_api, monkeypatch, fresh
):
    baseline = NOW + timedelta(seconds=1)
    good = NOW + timedelta(seconds=3)
    fetched = NOW + timedelta(seconds=4)
    clock = NOW
    monkeypatch.setattr(coordinator_module, "dt_util", SimpleNamespace(utcnow=lambda: clock))
    mock_api.async_realtime.return_value = report(NOW - timedelta(minutes=5))
    coord, client = await setup(hass, entry)
    coord.last_command_status[VIN] = "state_observed"

    async def preflight(vin, *, on_send):
        nonlocal clock
        # A regular read completed during authority checks, before the real POST.
        coord.data[vin] = coordinator_module.normalize_snapshot(report(baseline), NOW)
        on_send()
        clock = fetched

    replies = [
        report(NOW),  # Equal to request, not after it.
        {**report(baseline), "time": good.isoformat()},  # Explicit report is cached at dispatch.
        {"timestamp": good.isoformat(), "updateTime": good.isoformat(), "dumpEnergy": 70},
        {"reportTime": good.isoformat()},  # No vehicle readings.
        {**report(good), "dumpEnergy": 0, "totalVoltage": 0, "totalCurrent": -1000},
        report(good if fresh else fetched + timedelta(seconds=1)),
    ]
    mock_api.async_realtime.reset_mock()
    mock_api.async_realtime.side_effect = replies
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_DELAYS", (0,) * len(replies))
    client.async_wake.side_effect = preflight
    await coord.async_wake(VIN)
    assert coord.last_wake_status[VIN] == "accepted_unconfirmed"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coord.last_wake_status[VIN] == ("confirmed" if fresh else "accepted_unconfirmed")
    assert coord.last_wake_report.get(VIN) == (good if fresh else None)
    assert coord.last_command_status[VIN] == "state_observed"
    assert mock_api.async_realtime.await_args_list == [call(VIN)] * len(replies)
    mock_api.async_location.assert_not_awaited()
    client.async_climate.assert_not_awaited()
    client.async_wake.assert_awaited_once()


@pytest.mark.parametrize("rate_limited", [True, False])
async def test_wake_readback_stops_on_rate_limit_or_timeout(
    hass, entry, mock_api, api_types, monkeypatch, rate_limited
):
    coord, client = await setup(hass, entry)

    async def unreadable(vin):
        if rate_limited:
            raise api_types.RateLimitError("safe test error")
        await asyncio.Event().wait()

    mock_api.async_realtime.reset_mock()
    mock_api.async_realtime.side_effect = unreadable
    client.async_wake.side_effect = submit
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_DELAYS", (0, 0))
    monkeypatch.setattr(coordinator_module, "WAKE_STATUS_TIMEOUT", 0.05)
    await coord.async_wake(VIN)
    await hass.async_block_till_done(wait_background_tasks=True)
    mock_api.async_realtime.assert_awaited_once_with(VIN)
    client.async_wake.assert_awaited_once()
    assert coord.last_wake_status[VIN] == "accepted_unconfirmed"
    assert not coord._realtime_lock.locked()
