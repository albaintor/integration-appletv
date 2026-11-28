"""Regression tests for re-pairing an existing Apple TV."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pyatv.const import Protocol
from pyatv.protocols.airplay.pairing import AirPlayPairingHandler
from pyatv.protocols.companion.pairing import CompanionPairingHandler
import pytest
from ucapi import RequestUserInput, SetupComplete, SetupError, UserDataResponse

import config
import setup_flow


@pytest.fixture
def configured_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create a configured device whose stable entity ID differs from its discovery ID."""
    update = Mock()
    devices = config.Devices(str(tmp_path), None, None, update)
    device = config.AtvDevice(
        identifier="stable-id",
        name="Cinema",
        credentials=[
            {"protocol": "airplay", "credentials": "old-airplay"},
            {"protocol": "companion", "credentials": "old-companion"},
        ],
        mac_address="current-id",
        global_volume=False,
        media_browsing=True,
        media_browsing_port=9000,
        media_search_catalog=False,
    )
    devices.add_or_update(device)
    monkeypatch.setattr(config, "devices", devices)
    monkeypatch.setattr(setup_flow, "_setup_step", setup_flow.SetupSteps.CONFIGURATION_MODE)
    monkeypatch.setattr(setup_flow, "_pairing_apple_tv", None)
    monkeypatch.setattr(setup_flow, "_repairing", False)
    monkeypatch.setattr(setup_flow, "_suspended_device", None)
    monkeypatch.setattr(setup_flow, "active_devices", {})

    discovered = SimpleNamespace(
        identifier="current-id",
        all_identifiers={"current-id"},
        get_service=Mock(return_value=object()),
    )
    monkeypatch.setattr(setup_flow.discover, "apple_tvs", AsyncMock(return_value=[discovered]))
    airplay = Mock(
        begin=AsyncMock(),
        finish=AsyncMock(),
        close=AsyncMock(),
        has_paired=True,
        device_provides_pin=True,
        service=SimpleNamespace(credentials="new-airplay"),
    )
    companion = Mock(
        begin=AsyncMock(),
        finish=AsyncMock(),
        close=AsyncMock(),
        has_paired=True,
        device_provides_pin=True,
        service=SimpleNamespace(credentials="new-companion"),
    )
    pairing = AsyncMock(side_effect=[airplay, companion])
    monkeypatch.setattr(setup_flow.pyatv, "pair", pairing)
    return devices, device, update, airplay, companion, pairing


@pytest.mark.asyncio
async def test_repair_preserves_device_and_replaces_both_credentials(configured_device):
    """Persist both new credentials only after the second successful PIN."""
    devices, original, update, airplay, companion, pairing = configured_device
    assert isinstance(await setup_flow._handle_repair(original.identifier), RequestUserInput)  # noqa: SLF001
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "1234"})), RequestUserInput
    )
    assert devices.get(original.identifier) == original
    update.assert_not_called()
    result = await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": "5678"}))
    assert isinstance(result, SetupComplete)
    saved = devices.get(original.identifier)
    assert saved is not None
    assert saved.identifier == original.identifier
    assert saved.mac_address == original.mac_address
    assert saved.address == original.address
    assert saved.global_volume == original.global_volume
    assert saved.media_browsing == original.media_browsing
    assert saved.media_browsing_port == original.media_browsing_port
    assert saved.media_search_catalog == original.media_search_catalog
    assert saved.credentials == [
        {"protocol": "airplay", "credentials": "new-airplay"},
        {"protocol": "companion", "credentials": "new-companion"},
    ]
    assert [call.args[1] for call in pairing.await_args_list] == [Protocol.AirPlay, Protocol.Companion]
    airplay.close.assert_awaited_once()
    companion.close.assert_awaited_once()
    update.assert_called_once_with(saved)


@pytest.mark.asyncio
async def test_failed_companion_keeps_previous_credentials(configured_device):
    """A failed second pairing closes its session and leaves the original device untouched."""
    devices, original, update, airplay, companion, _ = configured_device
    await setup_flow._handle_repair(original.identifier)  # noqa: SLF001
    await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "1234"}))
    companion.finish.side_effect = RuntimeError("pairing failed")
    result = await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": "5678"}))
    assert isinstance(result, SetupError)
    assert devices.get(original.identifier) == original
    update.assert_not_called()
    airplay.close.assert_awaited_once()
    companion.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_after_airplay_preserves_configuration(configured_device):
    """Discard the temporary credentials and close the pending Companion session."""
    devices, original, update, _, companion, _ = configured_device
    await setup_flow._handle_repair(original.identifier)  # noqa: SLF001
    await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "1234"}))
    await setup_flow._discard_pairing()  # noqa: SLF001
    assert devices.get(original.identifier) == original
    companion.close.assert_awaited_once()
    update.assert_not_called()


def test_failed_save_does_not_replace_device(configured_device, monkeypatch: pytest.MonkeyPatch):
    """A failed persistence operation must not publish new credentials or add a duplicate."""
    devices, original, update, _, _, _ = configured_device
    replacement = devices.get(original.identifier)
    assert replacement is not None
    replacement.credentials = []
    monkeypatch.setattr(devices, "store", Mock(return_value=False))
    assert not devices.update(replacement)
    devices.add_or_update(replacement)
    assert list(devices.all()) == [original]
    update.assert_not_called()
    assert json.loads(devices.export())[0]["credentials"] == original.credentials


@pytest.mark.asyncio
async def test_repair_pauses_live_device_until_success(configured_device, monkeypatch):
    devices, original, _, airplay, companion, _ = configured_device
    active = Mock(suspend_for_pairing=AsyncMock())
    monkeypatch.setattr(setup_flow, "active_devices", {original.identifier: active})
    await setup_flow._handle_repair(original.identifier)  # noqa: SLF001
    active.suspend_for_pairing.assert_awaited_once()
    await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "1234"}))
    active.resume_after_pairing.assert_not_called()
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": "5678"})), SetupComplete
    )
    active.resume_after_pairing.assert_called_once_with(reconnect=False)
    assert devices.get(original.identifier).credentials[0]["credentials"] == "new-airplay"
    airplay.close.assert_awaited_once()
    companion.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_airplay_failure_resumes_live_device(configured_device, monkeypatch):
    devices, original, update, airplay, _, _ = configured_device
    active = Mock(suspend_for_pairing=AsyncMock())
    monkeypatch.setattr(setup_flow, "active_devices", {original.identifier: active})
    await setup_flow._handle_repair(original.identifier)  # noqa: SLF001
    airplay.finish.side_effect = RuntimeError("pairing failed")
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "1234"})), SetupError
    )
    active.resume_after_pairing.assert_called_once_with(reconnect=True)
    assert devices.get(original.identifier) == original
    update.assert_not_called()
    airplay.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("airplay_pin", "companion_pin"), [("0123", "0042"), ("123", "42"), ("0000", "0001")])
async def test_repair_preserves_four_digit_pins(configured_device, airplay_pin, companion_pin):
    """Exercise the actual pyatv PIN normalization for both protocols."""
    _, original, _, airplay, companion, _ = configured_device
    airplay_state = SimpleNamespace(pin_code=None)
    companion_state = SimpleNamespace(pin_code=None)
    airplay.pin.side_effect = lambda pin: AirPlayPairingHandler.pin(airplay_state, pin)
    companion.pin.side_effect = lambda pin: CompanionPairingHandler.pin(companion_state, pin)
    assert isinstance(await setup_flow._handle_repair(original.identifier), RequestUserInput)  # noqa: SLF001
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": airplay_pin})), RequestUserInput
    )
    assert airplay_state.pin_code == airplay_pin.zfill(4)
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": companion_pin})), SetupComplete
    )
    assert companion_state.pin_code == companion_pin.zfill(4)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_pin", ["", "12ab", "12345", "-1", "１２３４"])
async def test_invalid_pin_can_be_reentered(configured_device, invalid_pin):
    """Malformed input must not consume the active pairing session."""
    _, original, _, airplay, companion, _ = configured_device
    await setup_flow._handle_repair(original.identifier)  # noqa: SLF001
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": invalid_pin})), RequestUserInput
    )
    airplay.pin.assert_not_called()
    airplay.finish.assert_not_awaited()
    await setup_flow.driver_setup_handler(UserDataResponse({"pin_airplay": "0123"}))
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": invalid_pin})), RequestUserInput
    )
    companion.pin.assert_not_called()
    companion.finish.assert_not_awaited()
    assert isinstance(
        await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": "0042"})), SetupComplete
    )
