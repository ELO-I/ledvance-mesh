"""Bluetooth gateway: keeps a connection open with one or more proxy nodes of the network.

The connection is permanent: the states published by the lamps arrive through it. When it drops,
it is reopened towards the best received lamp. Lamps that cannot be reached through the mesh get
a direct link of their own, kept open next to the first one. All connections go through the Home
Assistant Bluetooth stack, so the server adapter and ESPHome Bluetooth proxies both work.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import cast

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from bluetooth_data_tools import monotonic_time_coarse

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import ADVERTISEMENT_MAX_AGE
from .mesh import (
    AccessMessage,
    BearerGroup,
    GattBearer,
    GattService,
    MeshClient,
    MeshError,
    MeshNetwork,
    Provisioner,
    ProvisioningResult,
    SecureNetworkBeacon,
)

_LOGGER = logging.getLogger(__name__)

_CONNECT_ATTEMPTS = 3
_UNKNOWN_RSSI = -127
# Delay between two reconnection attempts: it doubles on every failure, up to the maximum.
_RECONNECT_DELAY_MIN = 5.0
_RECONNECT_DELAY_MAX = 60.0


class GatewayError(HomeAssistantError):
    """No Bluetooth connection could be established with the network."""


class MeshGateway:
    """Persistent connection to a proxy node of the network, and pairing of new lamps."""

    def __init__(
        self,
        hass: HomeAssistant,
        network: MeshNetwork,
        *,
        on_message: Callable[[AccessMessage], None],
        on_beacon: Callable[[SecureNetworkBeacon], None],
        on_connected: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._network = network
        self._on_message = on_message
        self._on_beacon = on_beacon
        self._on_connected = on_connected
        self._node_addresses: dict[int, str] = {}  # mesh address -> Bluetooth address
        self._lock = asyncio.Lock()
        self._disconnected = asyncio.Event()
        self._links: dict[str, tuple[BleakClient, GattBearer]] = {}  # per Bluetooth address
        self._bearers = BearerGroup()
        self._client: MeshClient | None = None
        self._direct: set[int] = set()  # nodes only reachable through a link of their own

    def register_node(self, unicast: int, address: str, device_key: bytes) -> None:
        """Declare a lamp of the network (proxy candidate, whose device key is known)."""
        self._node_addresses[unicast] = address
        self._network.device_keys[unicast] = device_key

    def unregister_node(self, unicast: int, element_count: int) -> None:
        """Forget a lamp removed from the network."""
        self._node_addresses.pop(unicast, None)
        self._direct.discard(unicast)
        self._network.forget_node(unicast, element_count)

    @property
    def connected(self) -> bool:
        """True if at least one proxy connection is open."""
        return bool(self.linked_addresses)

    @property
    def linked_addresses(self) -> list[str]:
        """Bluetooth addresses of the lamps a connection is open with."""
        return [address for address, (client, _) in self._links.items() if client.is_connected]

    async def async_run(self) -> None:
        """Keep the connection open, forever (background task)."""
        delay = _RECONNECT_DELAY_MIN
        while True:
            try:
                await self.async_get_client()
            except GatewayError as err:
                _LOGGER.debug("%s; retrying in %d s", err, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECONNECT_DELAY_MAX)
                continue
            delay = _RECONNECT_DELAY_MIN
            await self._disconnected.wait()

    async def async_get_client(self, unicast: int | None = None) -> MeshClient:
        """Return the mesh client, connecting to the best received lamp if needed.

        `unicast`: the lamp to talk to; its direct link is reopened first if it needs one.
        """
        if unicast in self._direct:
            try:
                await self.async_link(unicast)
            except GatewayError as err:
                _LOGGER.debug("%s", err)
        if self._client is not None and self.connected:
            return self._client
        async with self._lock:
            if self._client is not None and self.connected:
                return self._client
            await self._async_close()
            for address in self._candidate_addresses():
                try:
                    client = await self._async_open_link(address)
                except (BleakError, TimeoutError, OSError, MeshError, GatewayError) as err:
                    _LOGGER.debug("cannot connect to %s: %s", address, err)
                    continue
                self._on_connected()
                return client
        raise GatewayError("no lamp of the network is reachable over Bluetooth")

    async def async_link(self, unicast: int) -> bool:
        """Open a direct link with a lamp the mesh does not reach; False if already open."""
        async with self._lock:
            address = self._node_addresses.get(unicast)
            if address in self.linked_addresses:
                return False
            if address is None or not self._heard_recently(address):
                raise GatewayError(f"lamp {unicast:#06x} is out of Bluetooth range")
            try:
                await self._async_open_link(address)
            except (BleakError, TimeoutError, OSError, MeshError) as err:
                raise GatewayError(f"no direct link with {address}: {err}") from err
            self._direct.add(unicast)
            return True

    async def async_stop(self) -> None:
        """Release the Bluetooth connection."""
        async with self._lock:
            await self._async_close()

    async def async_provision(
        self, address: str, allocate_address: Callable[[int], int]
    ) -> ProvisioningResult:
        """Provision the unprovisioned lamp `address` into the network."""
        ble_client, bearer = await self._async_start_bearer(address, GattService.PROVISIONING)
        try:
            return await Provisioner(bearer).provision(
                self._network.keys.net_key, self._network.iv, allocate_address
            )
        finally:
            # The lamp exposes another service from now on.
            await self._async_clear_cache(ble_client)
            await self._async_disconnect(ble_client)

    # --- Connections ------------------------------------------------------------------------

    async def _async_open_link(self, address: str) -> MeshClient:
        """Connect to a lamp and add this link to those of the mesh client."""
        ble_client, bearer = await self._async_start_bearer(address, GattService.PROXY)
        try:
            if self._client is None:
                self._client = MeshClient(
                    self._bearers,
                    self._network,
                    on_message=self._on_message,
                    on_beacon=self._on_beacon,
                )
            client = self._client
            self._bearers.add(bearer)
            self._links[address] = (ble_client, bearer)
            self._disconnected.clear()
            await client.start(bearer)
            if address not in self.linked_addresses:
                raise GatewayError(f"connection to {address} lost")
        except BaseException:
            self._forget_link(address)
            await self._async_disconnect(ble_client)
            raise
        _LOGGER.info("Connected to the mesh network through lamp %s", address)
        return client

    async def _async_start_bearer(
        self, address: str, service: GattService
    ) -> tuple[BleakClient, GattBearer]:
        """Connect to a lamp and enable its notifications.

        Tries again once without the services cache, stale if the lamp was paired or reset.
        """
        for retry in (True, False):
            ble_client = await self._async_connect(address)
            bearer = GattBearer(ble_client, service)
            try:
                await bearer.start()
            except BaseException as err:
                await self._async_clear_cache(ble_client)
                await self._async_disconnect(ble_client)
                if not retry or not isinstance(err, BleakError):
                    raise
                _LOGGER.debug("%s: %s; trying again without services cache", address, err)
            else:
                return ble_client, bearer
        raise AssertionError("unreachable")

    async def _async_connect(self, address: str) -> BleakClient:
        """Open a GATT connection through the Home Assistant Bluetooth stack."""

        def current_device() -> BLEDevice:
            device = bluetooth.async_ble_device_from_address(self._hass, address, connectable=True)
            if device is None:
                raise GatewayError(f"{address} is out of range")
            return device

        return await establish_connection(
            BleakClientWithServiceCache,
            current_device(),
            address,
            disconnected_callback=self._on_ble_disconnected,
            max_attempts=_CONNECT_ATTEMPTS,
            ble_device_callback=current_device,
            # The exposed service changes after provisioning: do not trust the cache.
            # ESPHome proxies ignore this, hence `_async_clear_cache`.
            use_services_cache=False,
        )

    def _on_ble_disconnected(self, ble_client: BleakClient) -> None:
        for address, (client, _bearer) in list(self._links.items()):
            if client is ble_client:
                _LOGGER.info("Connection to the mesh network through lamp %s lost", address)
                self._forget_link(address)

    def _forget_link(self, address: str) -> None:
        """Stop using a link; without any link left, the mesh client is closed."""
        if (link := self._links.pop(address, None)) is not None:
            self._bearers.remove(link[1])
        if not self._links:
            if self._client is not None:
                self._client.close()
            self._client = None
            self._disconnected.set()

    async def _async_close(self) -> None:
        for address, (ble_client, _bearer) in list(self._links.items()):
            self._forget_link(address)
            await self._async_disconnect(ble_client)

    @staticmethod
    async def _async_clear_cache(ble_client: BleakClient) -> None:
        """Forget the services of a lamp, so that the next connection discovers them again."""
        try:
            await cast(BleakClientWithServiceCache, ble_client).clear_cache()
        except (BleakError, TimeoutError, OSError) as err:
            _LOGGER.debug("services cache not cleared: %s", err)

    @staticmethod
    async def _async_disconnect(ble_client: BleakClient) -> None:
        try:
            await ble_client.disconnect()
        except (BleakError, TimeoutError, OSError) as err:
            _LOGGER.debug("disconnection: %s", err)

    def _candidate_addresses(self) -> list[str]:
        """Bluetooth addresses of visible lamps: recently heard first, then by signal strength."""
        now = monotonic_time_coarse()
        visible = []
        for address in self._node_addresses.values():
            info = bluetooth.async_last_service_info(self._hass, address, connectable=True)
            if info is not None:
                recent = now - info.time <= ADVERTISEMENT_MAX_AGE
                rssi = info.rssi if info.rssi is not None else _UNKNOWN_RSSI
                visible.append((recent, rssi, address))
        return [address for _recent, _rssi, address in sorted(visible, reverse=True)]

    def _heard_recently(self, address: str) -> bool:
        info = bluetooth.async_last_service_info(self._hass, address, connectable=True)
        return info is not None and monotonic_time_coarse() - info.time <= ADVERTISEMENT_MAX_AGE
