"""
Setup flow for Apple TV Remote integration.

:copyright: (c) 2023-2024 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import contextlib
from dataclasses import replace
from enum import IntEnum
import logging
import os
from pathlib import Path
import socket
import traceback
from typing import Any

import pyatv
import pyatv.const
from ucapi import (
    AbortDriverSetup,
    DriverSetupRequest,
    IntegrationSetupError,
    RequestUserConfirmation,
    RequestUserInput,
    SetupAction,
    SetupComplete,
    SetupDriver,
    SetupError,
    UserConfirmationResponse,
    UserDataResponse,
)

import config
from config import AtvDevice, AtvProtocol
import discover
from i18n import __, _a, _af, _am
import tv

_LOG = logging.getLogger(__name__)


class SetupSteps(IntEnum):
    """Enumeration of setup steps to keep track of user data responses."""

    INIT = 0
    WORKFLOW_MODE = 1
    CONFIGURATION_MODE = 2
    DISCOVER = 3
    DEVICE_CHOICE = 4
    PAIRING_AIRPLAY = 5
    PAIRING_DISABLE_PASSWORD = 6
    PAIRING_COMPANION = 7
    RECONFIGURE = 8
    BACKUP_RESTORE = 9


_setup_step = SetupSteps.INIT
_cfg_add_device: bool = False
_manual_address: bool = False
_discovered_atvs: list[pyatv.interface.BaseConfig] | None = None
_pairing_apple_tv: tv.AppleTv | None = None
_reconfigured_device: AtvDevice | None = None
_repairing: bool = False
active_devices: dict[str, tv.AppleTv] = {}
_suspended_device: tv.AppleTv | None = None


def setup_data_schema() -> dict[str, Any]:
    """
    Get the JSON setup data structure for the driver.json file.

    :return: ``setup_data_schema`` json object
    """
    return {
        "title": _a("Integration setup"),
        "settings": [
            {
                "id": "info",
                "label": _a("Setup process"),
                "field": {
                    "label": {
                        "value": _am(
                            __("The integration will discover your Apple TV on your network."),
                            "\n",
                            __(
                                "Apple TV 4 and newer are supported and the device must be on the same network"
                                + " as the remote."
                            ),
                            "\n",
                            __(
                                "During the process, you need to enter multiple PINs that are shown on your Apple TV."
                                + " Please make sure to set AirPlay access to _Anyone on the Same Network_ in Apple"
                                + " TV settings."
                            ),
                            "\n\n",
                            # Translators: Make sure to include the support article link as Markdown. See English text
                            __("Please see our support article for requirements, features and restrictions."),
                        )
                    }
                },
            }
        ],
    }


def _release_suspended_device(*, reconnect: bool) -> None:
    """Release the active device after temporary pairing has ended."""
    global _suspended_device

    device = _suspended_device
    _suspended_device = None
    if device is not None:
        device.resume_after_pairing(reconnect=reconnect)


async def _discard_pairing() -> None:
    """Close temporary pairing resources without modifying the stored device."""
    global _pairing_apple_tv
    global _repairing
    global _setup_step

    pairing = _pairing_apple_tv
    _pairing_apple_tv = None
    _repairing = False
    _setup_step = SetupSteps.INIT
    try:
        if pairing is not None:
            await pairing.disconnect()
    finally:
        _release_suspended_device(reconnect=True)


async def driver_setup_handler(msg: SetupDriver) -> SetupAction:
    """Dispatch setup requests and clean up incomplete pairing attempts."""
    if isinstance(msg, (DriverSetupRequest, AbortDriverSetup)):
        await _discard_pairing()
    try:
        result = await _dispatch_setup(msg)
    except asyncio.CancelledError:
        await _discard_pairing()
        raise
    except Exception as err:  # noqa: BLE001
        # Exception messages from protocol libraries may contain PINs or keys.
        cause = err.__cause__ or err
        frames = traceback.extract_tb(cause.__traceback__)
        location = frames[-1] if frames else None
        _LOG.error(
            "Setup failed during %s: %s (cause %s at %s:%s in %s)",
            _setup_step.name,
            type(err).__name__,
            type(cause).__name__,
            Path(location.filename).name if location else "?",
            location.lineno if location else 0,
            location.name if location else "?",
        )
        result = SetupError()
    if isinstance(result, SetupError):
        await _discard_pairing()
    return result


async def _dispatch_setup(msg: SetupDriver) -> SetupAction:
    """
    Dispatch driver setup requests to corresponding handlers.

    Either start the setup process or handle the selected Apple TV device.

    :param msg: the setup driver request object, either DriverSetupRequest or UserDataResponse
    :return: the setup action on how to continue
    """
    global _setup_step
    global _cfg_add_device
    global _pairing_apple_tv

    if isinstance(msg, DriverSetupRequest):
        _setup_step = SetupSteps.INIT
        _cfg_add_device = False
        return await _handle_driver_setup(msg)

    if isinstance(msg, UserDataResponse):
        _LOG.debug("Received setup input for %s", _setup_step.name)
        match _setup_step:
            case SetupSteps.WORKFLOW_MODE:
                if msg.input_values.get("configuration_mode", "") == "normal":
                    _setup_step = SetupSteps.CONFIGURATION_MODE
                    _LOG.debug("Starting normal setup workflow")
                    return __user_input_discovery()
                _LOG.debug("User requested backup/restore of configuration")
                return await _handle_backup_restore_step()
            case SetupSteps.CONFIGURATION_MODE:
                if "action" in msg.input_values:
                    _LOG.debug("Setup flow starts with existing configuration")
                    return await _handle_configuration_mode(msg)
                if not _manual_address:
                    _LOG.debug("Setup flow in discovery mode")
                    _setup_step = SetupSteps.DISCOVER
                    return await _handle_discovery(msg)
                _LOG.debug("Setup flow configuration mode")
                return await _handle_configuration_mode(msg)
            case SetupSteps.DISCOVER if "address" in msg.input_values:
                return await _handle_discovery(msg)
            case SetupSteps.DEVICE_CHOICE if "choice" in msg.input_values:
                return await _handle_device_choice(msg)
            case SetupSteps.PAIRING_AIRPLAY if "pin_airplay" in msg.input_values:
                return await _handle_user_data_airplay_pin(msg)
            case SetupSteps.PAIRING_COMPANION if "pin_companion" in msg.input_values:
                return await _handle_user_data_companion_pin(msg)
            case SetupSteps.RECONFIGURE:
                return await _handle_device_reconfigure(msg)
            case SetupSteps.BACKUP_RESTORE:
                return await _handle_backup_restore(msg)
            case _:
                pass
        _LOG.error("No or invalid user response for %s", _setup_step.name)
    elif isinstance(msg, UserConfirmationResponse):
        match _setup_step:
            case SetupSteps.PAIRING_AIRPLAY:
                return await _handle_airplay_pin_confirmation(msg)
            case SetupSteps.PAIRING_COMPANION:
                return await _handle_companion_pin_confirmation(msg)
            case _:
                pass
        _LOG.error("No or invalid user confirmation response for %s", _setup_step.name)
    elif isinstance(msg, AbortDriverSetup):
        _LOG.info("Setup was aborted with code: %s", msg.error)
        if _pairing_apple_tv is not None:
            await _pairing_apple_tv.disconnect()
            _pairing_apple_tv = None
        _setup_step = SetupSteps.INIT

    return SetupError()


async def _handle_driver_setup(msg: DriverSetupRequest) -> RequestUserInput | SetupError:
    """
    Start driver setup.

    Initiated by Remote Two to set up the driver. The reconfigure flag determines the setup flow:

    - Reconfigure is True: show the configured devices and ask user what action to perform (add, delete, reset).
    - Reconfigure is False: clear the existing configuration and show device discovery screen.
      Ask user to enter ip-address for manual configuration, otherwise auto-discovery is used.

    :param msg: driver setup request data, only `reconfigure` flag is of interest.
    :return: the setup action on how to continue
    """
    global _setup_step

    reconfigure = msg.reconfigure
    _LOG.debug("Starting driver setup, reconfigure=%s", reconfigure)

    devices = config.get_devices()

    if reconfigure:
        _setup_step = SetupSteps.CONFIGURATION_MODE

        # make sure configuration is up-to-date
        if devices.migration_required():
            await devices.migrate()

        # check after devices change and update configuration if necessary
        await devices.handle_devices_change()

        # get all configured devices for the user to choose from
        dropdown_devices = [
            {"id": device.identifier, "label": {"en": f"{device.name} ({device.identifier})"}}
            for device in devices.all()
        ]

        # build user actions, based on available devices
        dropdown_actions = [
            {
                "id": "add",
                "label": _a("Add a new device"),
            },
        ]

        # add remove, reconfigure & reset actions if there's at least one configured device
        if dropdown_devices:
            dropdown_actions.append(
                {
                    "id": "remove",
                    "label": _a("Delete selected device"),
                },
            )
            dropdown_actions.append(
                {
                    "id": "configure",
                    "label": _a("Configure selected device"),
                },
            )
            dropdown_actions.append(
                {
                    "id": "repair",
                    "label": {
                        "en": "Re-pair selected device (AirPlay and Companion)",
                        "fr": "Réappairer l'appareil sélectionné (AirPlay et Companion)",
                    },
                },
            )
            dropdown_actions.append(
                {
                    "id": "reset",
                    "label": _a("Reset configuration and reconfigure"),
                },
            )
        else:
            # dummy entry if no devices are available
            dropdown_devices.append({"id": "", "label": {"en": "---"}})

        dropdown_actions.append(
            {
                "id": "backup_restore",
                "label": {
                    "en": "Backup or restore devices configuration",
                    "fr": "Sauvegarder ou restaurer la configuration des appareils",
                },
            },
        )

        return RequestUserInput(
            _a("Configuration mode"),
            [
                {
                    "field": {"dropdown": {"value": dropdown_devices[0]["id"], "items": dropdown_devices}},
                    "id": "choice",
                    "label": _a("Configured devices"),
                },
                {
                    "field": {"dropdown": {"value": dropdown_actions[0]["id"], "items": dropdown_actions}},
                    "id": "action",
                    "label": _a("Action"),
                },
            ],
        )

    # Initial setup, make sure we have a clean configuration
    devices.clear()  # triggers device instance removal
    _setup_step = SetupSteps.WORKFLOW_MODE
    return __workflow_mode()


async def _handle_configuration_mode(
    msg: UserDataResponse,
) -> RequestUserInput | RequestUserConfirmation | SetupComplete | SetupError:
    """
    Process user data response from the configuration mode screen.

    User input data:

    - ``choice`` contains identifier of selected device
    - ``action`` contains the selected action identifier

    :param msg: user input data from the configuration mode screen.
    :return: the setup action on how to continue
    """
    global _setup_step
    global _cfg_add_device
    global _reconfigured_device

    action = msg.input_values["action"]

    # workaround for web-configurator not picking up first response
    await asyncio.sleep(1)

    match action:
        case "add":
            _cfg_add_device = True
        case "remove":
            choice = msg.input_values["choice"]
            devices = config.get_devices()
            if not devices.remove(choice):
                _LOG.warning("Could not remove device from configuration: %s", choice)
                return SetupError(error_type=IntegrationSetupError.OTHER)
            devices.store()
            return SetupComplete()
        case "repair":
            return await _handle_repair(msg.input_values.get("choice", ""))
        case "configure":
            # Reconfigure device if the identifier has changed
            choice = msg.input_values["choice"]
            devices = config.get_devices()
            selected_device = devices.get(choice)
            if not selected_device:
                _LOG.warning("Can not configure device from configuration: %s", choice)
                return SetupError(error_type=IntegrationSetupError.OTHER)

            discovered_atvs = await discover.apple_tvs(asyncio.get_event_loop())
            dropdown_items = []

            # Found mac address/identifier of selected AppleTV upon detection
            found_selected_device_id = ""
            for discovered_atv in discovered_atvs:
                if discovered_atv.identifier is None:
                    _LOG.warning("Skipping device: no identifier! %s", discovered_atv)
                    continue
                # List of detected AppleTVs : exclude already configured ones except the one the user selected
                identifier = discovered_atv.identifier
                selected_ids = (selected_device.identifier, selected_device.mac_address)
                if identifier not in selected_ids and devices.contains(identifier):
                    _LOG.info("Skipping device %s: already configured", identifier)
                    continue
                if identifier in [selected_device.identifier, selected_device.mac_address]:
                    found_selected_device_id = identifier
                label = f"{discovered_atv.name} ({discovered_atv.address})"
                dropdown_items.append({"id": identifier, "label": {"en": f"{label} ({identifier})"}})

            dropdown_items.append(
                {
                    "id": "",
                    "label": _a("Manual MAC address (below)"),
                }
            )

            _setup_step = SetupSteps.RECONFIGURE
            _reconfigured_device = selected_device
            mac_address = selected_device.mac_address or ""
            address = selected_device.address or ""
            global_volume = selected_device.global_volume if selected_device.global_volume is not None else True

            return RequestUserInput(
                _af("Configure your Apple TV (configured mac address {mac_address})", mac_address=mac_address),
                [
                    {
                        "field": {"dropdown": {"value": found_selected_device_id, "items": dropdown_items}},
                        "id": "mac_address",
                        "label": _a("MAC address"),
                    },
                    {
                        "field": {"text": {"value": mac_address}},
                        "id": "manual_mac_address",
                        "label": _a("Manual MAC address"),
                    },
                    {
                        "field": {"text": {"value": address}},
                        "id": "address",
                        "label": _a("IP address (optional)"),
                    },
                    __global_volume(enabled=global_volume),
                    __media_browsing(enabled=bool(_reconfigured_device.media_browsing)),
                    __media_browsing_port(_reconfigured_device.media_browsing_port),
                    __media_search_catalog(enabled=_reconfigured_device.media_search_catalog),
                ],
            )

        case "reset":
            config.get_devices().clear()  # triggers device instance removal
        case "backup_restore":
            return await _handle_backup_restore_step()
        case _:
            _LOG.error("Invalid configuration action: %s", action)
            return SetupError(error_type=IntegrationSetupError.OTHER)

    _setup_step = SetupSteps.DISCOVER
    return __user_input_discovery()


async def _handle_repair(identifier: str) -> RequestUserInput | RequestUserConfirmation | SetupError:
    """Re-pair an existing Apple TV while preserving its stable entity identifier."""
    global _pairing_apple_tv
    global _repairing
    global _suspended_device

    selected = config.get_devices().get(identifier)
    if selected is None:
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    device_identifier = selected.mac_address or selected.identifier
    hosts = [selected.address] if selected.address else None
    loop = asyncio.get_running_loop()
    candidates = await discover.apple_tvs(loop, identifier=device_identifier, hosts=hosts)
    matches = [atv for atv in candidates if device_identifier in atv.all_identifiers]
    if len(matches) != 1:
        _LOG.warning("Cannot uniquely discover Apple TV %s for re-pairing", selected.name)
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    atv = matches[0]
    protocols = (pyatv.const.Protocol.AirPlay, pyatv.const.Protocol.Companion)
    if any(atv.get_service(protocol) is None for protocol in protocols):
        _LOG.warning("Both AirPlay and Companion must be available to re-pair %s", selected.name)
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    # Stop the existing connection supervisor before sending any pairing requests.
    _suspended_device = active_devices.get(identifier)
    if _suspended_device is not None:
        await _suspended_device.suspend_for_pairing()

    # Never mutate the active device or persist a partially completed pairing.
    device = replace(selected, credentials=[], mac_address=atv.identifier or device_identifier)
    _pairing_apple_tv = tv.AppleTv(device, loop=loop, pairing_atv=atv)
    _repairing = True
    return await _start_airplay_pairing()


async def _handle_discovery(msg: UserDataResponse) -> RequestUserInput | SetupError:
    """
    Process user data response from the first setup process screen.

    If ``address`` field is set by the user: try connecting to device and retrieve device information.
    Otherwise, start Apple TV discovery and present the found devices to the user to choose from.

    :param msg: response data from the requested user data
    :return: the setup action on how to continue
    """
    global _pairing_apple_tv
    global _setup_step
    global _manual_address
    global _discovered_atvs

    # clear all configured devices and any previous pairing attempt
    if _pairing_apple_tv:
        await _pairing_apple_tv.disconnect()
        _pairing_apple_tv = None

    search_hosts: list[str] | None = None
    dropdown_items = []
    address = msg.input_values["address"]

    if address:
        _LOG.debug("Starting manual driver setup for: %s", address)
        _manual_address = True
        # Connect to specific device and retrieve name
        search_hosts = [address]
    else:
        _LOG.debug("Starting driver setup with Apple TV discovery")
        _manual_address = False

    _discovered_atvs = await discover.apple_tvs(asyncio.get_event_loop(), hosts=search_hosts)

    for device in _discovered_atvs:
        _LOG.info(
            "Found: %s, %s (%s)",
            device.device_info,
            device.name,
            device.address,
        )
        if device.identifier is None:
            continue
        # if we are adding a new device: make sure it's not already configured
        if _cfg_add_device and config.get_devices().contains(device.identifier):
            _LOG.info("Skipping found device %s: already configured", device.identifier)
            continue

        label = f"{device.name} ({device.address})"
        dropdown_items.append({"id": device.identifier, "label": {"en": label}})

    if not dropdown_items:
        _LOG.warning("No Apple TVs found")
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    _setup_step = SetupSteps.DEVICE_CHOICE
    return RequestUserInput(
        _a("Please choose your Apple TV"),
        [
            {
                "field": {"dropdown": {"value": dropdown_items[0]["id"], "items": dropdown_items}},
                "id": "choice",
                "label": _a("Choose your Apple TV"),
            },
            __global_volume(enabled=True),
            __media_browsing(enabled=False),
            __media_browsing_port(),
            __media_search_catalog(enabled=True),
        ],
    )


async def _handle_backup_restore_step() -> RequestUserInput:
    global _setup_step
    _setup_step = SetupSteps.BACKUP_RESTORE
    current_config = config.get_devices().export()

    _LOG.debug("Handle backup/restore step")

    return RequestUserInput(
        {
            "en": "Backup or restore devices configuration (all existing devices will be removed)",
            "fr": (
                "Sauvegarder ou restaurer la configuration des appareils (tous les appareils "
                + "existants seront supprimés)"
            ),
        },
        [
            {
                "field": {
                    "textarea": {
                        "value": current_config,
                    }
                },
                "id": "config",
                "label": {
                    "en": "Devices configuration",
                    "fr": "Configuration des appareils",
                },
            },
        ],
    )


async def _handle_device_choice(msg: UserDataResponse) -> RequestUserInput | RequestUserConfirmation | SetupError:
    """
    Process user data device choice response in a setup process.

    Driver setup callback to provide requested user data during the setup process.

    :param msg: response data from the requested user data
    :return: the setup action on how to continue.
    """
    global _pairing_apple_tv

    choice = msg.input_values["choice"]
    global_volume = msg.input_values.get("global_volume", "true") == "true"
    media_browsing = msg.input_values.get("media_browsing", "false") == "true"
    media_browsing_port = 8000
    with contextlib.suppress(ValueError):
        media_browsing_port = int(msg.input_values.get("media_browsing_port", "8000"))
    media_search_catalog = msg.input_values.get("media_search_catalog", "true") == "true"

    atv = _discovered_atv_from_identifier(choice)
    if atv is None:
        _LOG.error("Chosen Apple TV not found in discovery: %s", choice)
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    _LOG.debug("Chosen Apple TV: %s", choice)

    # Create a new AppleTv object
    # TODO exception handling?
    # Manual entry: prefer to use the provided IP as filter - fallback to broad discovery
    # Automatic entry: relies on 100% mDNS
    search_hosts = [str(atv.address)] if _manual_address else None
    atvs = await discover.apple_tvs(asyncio.get_event_loop(), identifier=choice, hosts=search_hosts)
    if not atvs:
        _LOG.error("Cannot connect the chosen Apple TV: %s", choice)
        return SetupError(error_type=IntegrationSetupError.NOT_FOUND)

    atv = atvs[0]
    _pairing_apple_tv = tv.AppleTv(
        AtvDevice(
            identifier=choice,
            name=atv.name,
            credentials=[],
            address=str(atv.address) if _manual_address else None,
            mac_address=choice,
            global_volume=global_volume,
            media_browsing=media_browsing,
            media_browsing_port=media_browsing_port,
            media_search_catalog=media_search_catalog,
        ),
        loop=asyncio.get_event_loop(),
        pairing_atv=atv,
    )

    return await _start_airplay_pairing()


def _request_pairing_pin(protocol: pyatv.const.Protocol) -> RequestUserInput:
    """Use a text field so the Remote preserves leading zeros in a four-digit PIN."""
    if protocol == pyatv.const.Protocol.AirPlay:
        title = _a("Please enter the shown AirPlay-Code on your Apple TV")
        field_id = "pin_airplay"
        label = _a("Apple TV AirPlay-Code")
    else:
        title = _a("Please enter the shown PIN on your Apple TV")
        field_id = "pin_companion"
        label = _a("Apple TV PIN")
    return RequestUserInput(title, [{"field": {"text": {"value": ""}}, "id": field_id, "label": label}])


def _parse_pairing_pin(value: str) -> int | None:
    """Validate decimal digits; pyatv restores any omitted leading zeros with zfill(4)."""
    value = value.strip()
    if not 1 <= len(value) <= 4 or not value.isascii() or not value.isdecimal():
        return None
    return int(value)


async def _start_airplay_pairing() -> RequestUserInput | RequestUserConfirmation | SetupError:
    """Start the shared AirPlay/Companion pairing flow."""
    global _setup_step

    if _pairing_apple_tv is None:
        return SetupError()

    _LOG.debug("Pairing process begin")
    name = os.getenv("UC_CLIENT_NAME", socket.gethostname().split(".", 1)[0])
    res = await _pairing_apple_tv.start_pairing(pyatv.const.Protocol.AirPlay, f"{name} Airplay")
    if res is None:
        return SetupError()

    if res == 0:
        _LOG.debug("Device provides AirPlay-Code")
        _setup_step = SetupSteps.PAIRING_AIRPLAY
        return _request_pairing_pin(pyatv.const.Protocol.AirPlay)

    _LOG.debug("We provide AirPlay-Code")
    _setup_step = SetupSteps.PAIRING_AIRPLAY
    return RequestUserConfirmation(_af("Please enter the following AirPlay-Code on your Apple TV: {pin}", pin=res))


async def _handle_user_data_airplay_pin(
    msg: UserDataResponse,
) -> RequestUserInput | RequestUserConfirmation | SetupError:
    """
    Process user data airplay pairing pin response in a setup process.

    Driver setup callback to provide requested user data during the setup process.

    :param msg: response data from the requested user data
    :return: the setup action on how to continue
    """

    _LOG.debug("User has entered the AirPlay PIN")

    if _pairing_apple_tv is None:
        _LOG.error("Pairing Apple TV device no longer available after entering AirPlay pin. Aborting setup")
        return SetupError()

    pin = _parse_pairing_pin(msg.input_values["pin_airplay"])
    if pin is None:
        _LOG.warning("Invalid AirPlay PIN format; requesting it again")
        return _request_pairing_pin(pyatv.const.Protocol.AirPlay)
    await _pairing_apple_tv.enter_pin(pin)
    return await _finish_airplay_pairing()


async def _handle_airplay_pin_confirmation(
    msg: UserConfirmationResponse,
) -> RequestUserInput | RequestUserConfirmation | SetupError:
    """Finish AirPlay pairing after the generated PIN was entered on the Apple TV."""
    if not msg.confirm:
        _LOG.info("User did not confirm AirPlay PIN entry. Aborting setup")
        return SetupError()
    return await _finish_airplay_pairing()


async def _finish_airplay_pairing() -> RequestUserInput | RequestUserConfirmation | SetupError:
    """Store AirPlay credentials and start Companion pairing."""
    global _setup_step

    if _pairing_apple_tv is None:
        _LOG.error("Pairing Apple TV device no longer available while finishing AirPlay pairing")
        return SetupError()

    pairing_result = await _pairing_apple_tv.finish_pairing()
    if pairing_result is None or pairing_result.credentials is None:
        return SetupError()

    _pairing_apple_tv.add_credentials({AtvProtocol.AIRPLAY: pairing_result.credentials})

    _LOG.info("AirPlay pairing succeeded; starting Companion pairing")
    _setup_step = SetupSteps.PAIRING_COMPANION
    name = os.getenv("UC_CLIENT_NAME", socket.gethostname().split(".", 1)[0])
    pairing_pin = await _pairing_apple_tv.start_pairing(pyatv.const.Protocol.Companion, f"{name} Companion")
    if pairing_pin is None:
        return SetupError()

    if pairing_pin == 0:
        _LOG.debug("Device provides PIN")
        return _request_pairing_pin(pyatv.const.Protocol.Companion)

    _LOG.debug("We provide companion PIN")
    return RequestUserConfirmation(
        _af("Please enter the following companion PIN on your Apple TV: {pin}", pin=pairing_pin)
    )


async def _handle_user_data_companion_pin(msg: UserDataResponse) -> RequestUserInput | SetupComplete | SetupError:
    """
    Process user data companion pairing pin response in a setup process.

    Driver setup callback to provide requested user data during the setup process.

    :param msg: response data from the requested user data
    :return: the setup action on how to continue: SetupComplete if a valid Apple TV device was chosen.
    """
    _LOG.debug("User has entered the Companion PIN")

    if _pairing_apple_tv is None:
        _LOG.error("Pairing Apple TV device no longer available after entering companion pin. Aborting setup")
        return SetupError()

    pin = _parse_pairing_pin(msg.input_values["pin_companion"])
    if pin is None:
        _LOG.warning("Invalid Companion PIN format; requesting it again")
        return _request_pairing_pin(pyatv.const.Protocol.Companion)
    await _pairing_apple_tv.enter_pin(pin)

    return await _finish_pairing()


async def _handle_companion_pin_confirmation(msg: UserConfirmationResponse) -> SetupComplete | SetupError:
    """Finish Companion pairing after the user entered the generated PIN on the Apple TV."""
    global _pairing_apple_tv
    global _setup_step

    if not msg.confirm:
        _LOG.info("User did not confirm Companion PIN entry. Aborting setup")
        if _pairing_apple_tv is not None:
            await _pairing_apple_tv.disconnect()
            _pairing_apple_tv = None
        _setup_step = SetupSteps.INIT
        return SetupError()

    _LOG.debug("User has confirmed Companion PIN entry")
    return await _finish_pairing()


async def _finish_pairing() -> SetupComplete | SetupError:
    global _pairing_apple_tv
    global _repairing
    global _setup_step

    if _pairing_apple_tv is None:
        _LOG.error("Pairing Apple TV device no longer available after entering companion pin. Aborting setup")
        return SetupError()

    res = await _pairing_apple_tv.finish_pairing()
    await _pairing_apple_tv.disconnect()

    if res is None or res.credentials is None:
        _pairing_apple_tv = None
        _LOG.error("Error while registering Apple TV device")
        return SetupError()

    _pairing_apple_tv.add_credentials({AtvProtocol.COMPANION: res.credentials})
    device = _pairing_apple_tv.device_config
    devices = config.get_devices()

    if _repairing:
        if not devices.update(device):
            _LOG.error("Could not save new pairing credentials for %s", device.name)
            return SetupError()
    else:
        devices.add_or_update(device)

    # Release the guard without reconnecting with the old credentials: the update callback reconnects.
    _release_suspended_device(reconnect=False)
    # The existing device is reconnected through the configuration update callback.
    _pairing_apple_tv = None
    _repairing = False
    _setup_step = SetupSteps.INIT
    await asyncio.sleep(1)

    _LOG.info("Setup successfully completed for %s", device.name)

    return SetupComplete()


async def _handle_device_reconfigure(msg: UserDataResponse) -> SetupComplete | SetupError:
    """
    Process reconfiguration of a registered Apple TV device.

    :param msg: response data from the requested user data
    :return: the setup action on how to continue: SetupComplete after updating configuration
    """
    if _reconfigured_device is None:
        return SetupError()

    mac_address = msg.input_values["mac_address"]
    manual_mac_address = msg.input_values["manual_mac_address"]
    global_volume = msg.input_values.get("global_volume", "true") == "true"
    media_browsing = msg.input_values.get("media_browsing", "false") == "true"
    media_browsing_port = 8000
    with contextlib.suppress(ValueError):
        media_browsing_port = int(msg.input_values.get("media_browsing_port", "8000"))
    media_search_catalog = msg.input_values.get("media_search_catalog", "true") == "true"

    if mac_address == "" and manual_mac_address == "":
        _LOG.error("MAC address is mandatory, no changes applied")
        return SetupError()
    address = msg.input_values["address"]
    if address == "":
        address = None
    if mac_address == "":
        mac_address = manual_mac_address

    _LOG.debug("User has changed configuration")
    _reconfigured_device.mac_address = mac_address
    _reconfigured_device.address = address
    _reconfigured_device.global_volume = global_volume
    _reconfigured_device.media_browsing = media_browsing
    _reconfigured_device.media_browsing_port = media_browsing_port
    _reconfigured_device.media_search_catalog = media_search_catalog

    config.get_devices().add_or_update(_reconfigured_device)  # triggers ATV instance update

    await asyncio.sleep(1)
    new_identifier = _reconfigured_device.mac_address or _reconfigured_device.identifier
    _LOG.info("Setup successfully completed for %s with new identifier : %s", _reconfigured_device.name, new_identifier)

    return SetupComplete()


async def _handle_backup_restore(msg: UserDataResponse) -> SetupComplete | SetupError:
    """
    Process import of configuration

    :param msg: response data from the requested user data
    :return: the setup action on how to continue: SetupComplete after updating configuration
    """
    # flake8: noqa:F824
    # pylint: disable=W0602
    _LOG.debug("Handle backup/restore")
    updated_config = msg.input_values["config"]
    _LOG.info("Replacing device configuration")
    devices = config.get_devices()
    res = devices.import_config(updated_config)
    if res == config.ConfigImportResult.ERROR:
        _LOG.error("Setup error, unable to import updated configuration")
        return SetupError(error_type=IntegrationSetupError.OTHER)
    if res == config.ConfigImportResult.WARNINGS:
        _LOG.error("Setup warning, configuration imported with warnings : %s", devices)
    _LOG.debug("Configuration imported successfully")

    await asyncio.sleep(1)
    return SetupComplete()


def _discovered_atv_from_identifier(identifier: str) -> pyatv.interface.BaseConfig | None:
    """
    Get discovery information from identifier.

    :param identifier: ATV identifier
    :return: Device configuration if found, None otherwise
    """
    if _discovered_atvs is None:
        return None
    for atv in _discovered_atvs:
        if atv.identifier == identifier:
            return atv
    return None


def __workflow_mode():
    return RequestUserInput(
        {"en": "Configuration mode", "de": "Konfigurations-Modus"},
        [
            {
                "field": {
                    "dropdown": {
                        "value": "normal",
                        "items": [
                            {
                                "id": "normal",
                                "label": {
                                    "en": "Start the configuration of the integration",
                                    "fr": "Démarrer la configuration de l'intégration",
                                },
                            },
                            {
                                "id": "backup_restore",
                                "label": {
                                    "en": "Backup or restore devices configuration",
                                    "fr": "Sauvegarder ou restaurer la configuration des appareils",
                                },
                            },
                        ],
                    }
                },
                "id": "configuration_mode",
                "label": {
                    "en": "Configuration mode",
                    "fr": "Mode de configuration",
                },
            }
        ],
    )


def __user_input_discovery():
    return RequestUserInput(
        _a("Setup mode"),
        [
            {
                "id": "info",
                "label": _a("Discover or connect to Apple TV device"),
                "field": {
                    "label": {
                        "value": _am(
                            # Translators: Markdown can be used for formatting
                            __("Leave blank to use auto-discovery and click _Next_."),
                            "\n\n",
                            __("The device must be on the same network as the remote."),
                        )
                    }
                },
            },
            {
                "id": "address",
                "label": _a("IP address (same network only)"),
                "field": {"text": {"value": ""}},
            },
        ],
    )


def __global_volume(*, enabled: bool) -> dict[str, Any]:
    return {
        "id": "global_volume",
        "label": _a("Change volume on all connected devices"),
        "field": {"checkbox": {"value": enabled}},
    }


def __media_browsing(*, enabled: bool) -> dict[str, Any]:
    return {
        "id": "media_browsing",
        "label": _a("Enable media browsing (experimental & requires a community app on Apple TV"),
        "field": {"checkbox": {"value": enabled}},
    }


def __media_browsing_port(value: int = 8000):
    return {
        "field": {"number": {"max": 9999, "min": 0, "value": value}},
        "id": "media_browsing_port",
        "label": _a("Apple TV listening port for Media Browsing"),
    }


def __media_search_catalog(*, enabled: bool = True) -> dict[str, Any]:
    return {
        "id": "media_search_catalog",
        "label": _a("Search media in catalog, else in user library"),
        "field": {"checkbox": {"value": enabled}},
    }
