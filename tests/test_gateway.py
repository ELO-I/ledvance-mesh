"""Gateway: several Bluetooth links used together, with fake BLE clients."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bleak import BleakError
from bluetooth_data_tools import monotonic_time_coarse
import pytest

from custom_components.ledvance_mesh.gateway import GatewayError, MeshGateway
from custom_components.ledvance_mesh.mesh import GattService, MeshNetwork, MeshTimeoutError
from custom_components.ledvance_mesh.mesh.messages import Opcode, lightness_get
from tests.fake_lamp import CLIENT_ADDRESS, DEVICE_KEY, KEYS, FakeLamp
from tests.mesh.fakes import Counter

GATEWAY = "custom_components.ledvance_mesh.gateway"
NEAR, FAR = "F0:D1:B8:00:00:01", "F0:D1:B8:00:00:02"


class FakeBleClient:
    """Connected lamp; its `GattBearer` is replaced by the fake bearer of the lamp."""

    def __init__(self, address, on_disconnected) -> None:
        self.address, self.is_connected, self._on_disconnected = address, True, on_disconnected
        self.cache_cleared = False

    async def clear_cache(self) -> bool:
        self.cache_cleared = self.is_connected
        return True

    async def disconnect(self) -> None:
        if self.is_connected:
            self.is_connected = False
            self._on_disconnected(self)


@pytest.fixture
def radio():
    """Two lamps that do not hear each other: each only answers over its own link."""
    lamps = {NEAR: FakeLamp(0x0010), FAR: FakeLamp(0x0014)}
    state = SimpleNamespace(clients={}, heard=dict.fromkeys(lamps, -60), connected=0)
    state.heard[FAR] = -80

    async def connect(_class, _device, address, *, disconnected_callback, **_kwargs):
        state.clients[address] = FakeBleClient(address, disconnected_callback)
        return state.clients[address]

    async def nothing():
        return None

    # One bearer per lamp: its sequence numbers go on from one connection to the next.
    bearers = {address: lamp.bearer() for address, lamp in lamps.items()}
    for fake in bearers.values():
        fake.start = nothing

    def bearer(client, _service):
        return bearers[client.address]

    def last_info(_hass, address, connectable):
        if address not in state.heard:
            return None
        return SimpleNamespace(time=monotonic_time_coarse(), rssi=state.heard[address])

    def on_connected():
        state.connected += 1

    state.gateway = MeshGateway(
        None,
        MeshNetwork(KEYS, CLIENT_ADDRESS, Counter(1)),
        on_message=lambda _message: None,
        on_beacon=lambda _beacon: None,
        on_connected=on_connected,
    )
    for address, lamp in lamps.items():
        state.gateway.register_node(lamp.unicast, address, DEVICE_KEY)
    with (
        patch(f"{GATEWAY}.establish_connection", connect),
        patch(f"{GATEWAY}.GattBearer", bearer),
        patch(f"{GATEWAY}.bluetooth.async_ble_device_from_address"),
        patch(f"{GATEWAY}.bluetooth.async_last_service_info", last_info),
    ):
        yield state


async def _ask(gateway: MeshGateway, unicast: int) -> bytes:
    client = await gateway.async_get_client(unicast)
    return await client.request(
        unicast, lightness_get(), Opcode.LIGHTNESS_STATUS, timeout=0.05, attempts=1
    )


async def test_direct_link_reaches_a_lamp_the_mesh_does_not(radio) -> None:
    gateway = radio.gateway
    await _ask(gateway, 0x0010)
    assert gateway.linked_addresses == [NEAR]
    with pytest.raises(MeshTimeoutError):
        await _ask(gateway, 0x0014)

    assert await gateway.async_link(0x0014) is True
    assert await gateway.async_link(0x0014) is False
    await _ask(gateway, 0x0014)
    await _ask(gateway, 0x0010)  # the first link is still in use
    assert gateway.linked_addresses == [NEAR, FAR] and radio.connected == 1


async def test_lost_links_are_replaced(radio) -> None:
    gateway = radio.gateway
    await _ask(gateway, 0x0010)
    await gateway.async_link(0x0014)

    await radio.clients[FAR].disconnect()
    assert gateway.linked_addresses == [NEAR] and not gateway._disconnected.is_set()
    await _ask(gateway, 0x0014)  # its direct link is opened again without being asked for

    await radio.clients[NEAR].disconnect()
    await _ask(gateway, 0x0014)
    await radio.clients[FAR].disconnect()
    assert not gateway.connected and gateway._disconnected.is_set()
    await _ask(gateway, 0x0010)
    assert radio.connected == 2
    await gateway.async_stop()
    assert not gateway.connected


async def test_silent_lamp_gets_no_direct_link(radio) -> None:
    await _ask(radio.gateway, 0x0010)
    del radio.heard[FAR]
    with pytest.raises(GatewayError):
        await radio.gateway.async_link(0x0014)
    assert radio.gateway.linked_addresses == [NEAR]


async def test_stale_services_cache_is_cleared_and_the_connection_retried(radio):
    """ESPHome proxies always reuse cached services, which change when a lamp is paired."""
    clients = []

    def bearer(client, _service):
        async def start():
            clients.append(client)
            if len(clients) == 1:
                raise BleakError("Invalid handle")

        return SimpleNamespace(start=start)

    with patch(f"{GATEWAY}.GattBearer", bearer):
        await radio.gateway._async_start_bearer(NEAR, GattService.PROXY)
    stale, fresh = clients
    assert stale.cache_cleared and not stale.is_connected
    assert fresh.is_connected and not fresh.cache_cleared


async def test_services_cache_is_cleared_after_pairing(radio):
    with patch(f"{GATEWAY}.Provisioner") as provisioner:
        provisioner.return_value.provision = AsyncMock()
        await radio.gateway.async_provision(FAR, lambda _count: 0x0020)
    assert radio.clients[FAR].cache_cleared and not radio.clients[FAR].is_connected
