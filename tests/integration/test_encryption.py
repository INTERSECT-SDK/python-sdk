"""
Integration tests for end-to-end encryption, with actual Services and Clients.

To run these tests, you will need a connection to the registry services, the brokers, and MINIO.
Every test uses its own service names, so tests can't receive messages from each other.
"""

import json
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from intersect_sdk_common import ControlPlaneManager
from intersect_sdk_common.control_plane.messages.userspace import (
    create_userspace_message_headers,
    encryption_context,
    validate_userspace_message_headers,
)
from intersect_sdk_common.data_plane.minio_utils import get_minio_object
from intersect_sdk_common.encryption import IntersectKeyRing, decrypt_payload, encrypt_payload

from intersect_sdk import (
    INTERSECT_JSON_VALUE,
    IntersectBaseCapabilityImplementation,
    IntersectClient,
    IntersectClientCallback,
    IntersectClientConfig,
    IntersectDataHandler,
    IntersectDirectMessageParams,
    IntersectService,
    IntersectServiceConfig,
    intersect_message,
    intersect_status,
)

from ..fixtures.registry import (
    AMQP_REGISTRY,
    CLIENT_API_KEY,
    MQTT_REGISTRY,
    SERVICE_API_KEY,
    make_message_interceptor,
)

RSA = 'RSA_AES_2048'
SECRET = 'the-secret-value'  # noqa: S105 (not a password)


class Secrets(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = 'Secrets'

    def __init__(self) -> None:
        super().__init__()
        self.calls = []

    @intersect_message
    def echo(self, param: str) -> str:
        self.calls.append(param)
        return f'echo {param}'

    @intersect_message
    def double(self, param: int) -> int:
        self.calls.append(param)
        return param * 2

    @intersect_message(encryption_schemes={RSA})
    def only_encrypted(self, param: str) -> str:
        self.calls.append(param)
        return param

    @intersect_message(encryption_schemes={'NONE'})
    def only_unencrypted(self, param: str) -> str:
        self.calls.append(param)
        return param

    @intersect_message(
        request_content_type='application/octet-stream',
        response_content_type='application/octet-stream',
    )
    def reverse_bytes(self, param: bytes) -> bytes:
        return param[::-1]


class StoredSecrets(IntersectBaseCapabilityImplementation):
    """Needs a data store, so this can't be used with AMQP_REGISTRY."""

    intersect_sdk_capability_name = 'StoredSecrets'

    @intersect_message(response_data_transfer_handler=IntersectDataHandler.MINIO)
    def echo_minio(self, param: str) -> str:
        return f'echo {param}'


class Forwarder(IntersectBaseCapabilityImplementation):
    """Calls another Service."""

    intersect_sdk_capability_name = 'Forwarder'

    def __init__(self) -> None:
        super().__init__()
        self.responses = []

    @intersect_status
    def status(self) -> str:
        return 'Up'

    def forward(self, address: str, operation: str = 'Secrets.echo', payload: object = SECRET):
        self.intersect_sdk_call_service(
            message(address, operation, payload),
            lambda *args: self.responses.append(args),
        )


def message(
    address: str, operation: str = 'Secrets.echo', payload: object = SECRET, **kwargs
) -> IntersectDirectMessageParams:
    return IntersectDirectMessageParams(
        **{
            'destination': address,
            'operation': operation,
            'payload': payload,
            'encryption_scheme': RSA,
            **kwargs,
        }
    )


def wait_for(condition: Callable[[], object], timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, 'timed out'
        time.sleep(0.05)


@contextmanager
def running_service(
    name: str,
    registry: str = MQTT_REGISTRY,
    capability: IntersectBaseCapabilityImplementation | None = None,
    **config,
) -> Iterator[IntersectService]:
    service = IntersectService(
        [capability or Secrets()],
        IntersectServiceConfig(
            registry_service_url=registry, api_key=SERVICE_API_KEY, service_name=name, **config
        ),
    )
    service.startup()
    time.sleep(1.0)
    try:
        yield service
    finally:
        service.shutdown()


class Received(list):
    """Responses of a client. Can be told what to send next."""

    def __init__(self) -> None:
        super().__init__()
        self.next_messages = []

    def callback(
        self, source: str, operation: str, has_error: bool, payload: INTERSECT_JSON_VALUE
    ) -> IntersectClientCallback | None:
        self.append((source, operation, has_error, payload))
        if self.next_messages:
            return IntersectClientCallback(messages_to_send=[self.next_messages.pop(0)])
        return None


@contextmanager
def running_client(
    *messages: IntersectDirectMessageParams, registry: str = MQTT_REGISTRY, **config
) -> Iterator[tuple[IntersectClient, Received]]:
    received = Received()
    client = IntersectClient(
        IntersectClientConfig(
            registry_service_url=registry,
            api_key=CLIENT_API_KEY,
            initial_message_event_config=IntersectClientCallback(messages_to_send=list(messages)),
            **config,
        ),
        user_callback=received.callback,
    )
    client.startup()
    try:
        yield client, received
    finally:
        client.shutdown()


@contextmanager
def sniffer(*addresses: str) -> Iterator[tuple[ControlPlaneManager, list]]:
    """See all messages which are sent to these addresses (MQTT only)."""
    seen = []
    manager = make_message_interceptor()
    for address in addresses:
        for kind in ('request', 'response'):
            manager.add_subscription_channel(
                f'{address}/{kind}',
                {
                    lambda payload, _content_type, headers: seen.append(
                        (payload, validate_userspace_message_headers(headers))
                    )
                },
                False,
                f'sniffer-{uuid4()}',
            )
    manager.connect()
    time.sleep(0.5)
    try:
        yield manager, seen
    finally:
        manager.disconnect()


def make_pem(password: bytes | None = None) -> str:
    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password)
            if password
            else serialization.NoEncryption(),
        )
        .decode()
    )


# CLIENT <-> SERVICE ###################


@pytest.mark.parametrize('registry', [AMQP_REGISTRY, MQTT_REGISTRY], ids=['amqp', 'mqtt'])
def test_encrypted_request_and_response(registry: str) -> None:
    name = f'enc-basic-{registry[-1]}'
    address = f'example-system/{name}'
    with (
        running_service(name, registry),
        running_client(message(address), registry=registry) as (_, received),
    ):
        wait_for(lambda: received)
    assert received == [(address, 'Secrets.echo', False, f'echo {SECRET}')]


def test_payloads_are_not_readable_on_the_broker() -> None:
    address = 'example-system/enc-sniffed'
    client_address = 'example-system/enc-sniffer'
    keys = IntersectKeyRing()
    with sniffer(address, client_address) as (manager, seen), running_service('enc-sniffed'):
        with running_client(message(address)) as (_, received):
            wait_for(lambda: received)
        requests = {h.operation_id: (p, h) for p, h in seen}
        # asking for the public key can't be encrypted
        assert requests['intersect_sdk.get_public_key'][1].encryption_scheme == 'NONE'
        payload, headers = requests['Secrets.echo']
        assert headers.encryption_scheme == RSA
        assert headers.requester_public_key
        assert SECRET.encode() not in payload

        # be our own client, so that we can see the response
        seen.clear()
        service_key = received_public_key(manager, seen, client_address, address)
        seen.clear()
        send_encrypted(manager, client_address, address, service_key, keys)
        wait_for(lambda: len(seen) == 2)
        payload, headers = seen[1]
        assert headers.source == address
        assert headers.message_state == 'COMPLETE'
        assert headers.encryption_scheme == RSA
        assert SECRET.encode() not in payload
        assert (
            decrypt_payload(payload, keys, encryption_context(headers))
            == json.dumps(f'echo {SECRET}').encode()
        )


def received_public_key(
    manager: ControlPlaneManager, seen: list, client_address: str, address: str
) -> str:
    manager.publish_message_bulk(
        f'{address}/request',
        b'null',
        'application/json',
        create_userspace_message_headers(
            source=client_address,
            destination=address,
            operation_id='intersect_sdk.get_public_key',
            data_handler=IntersectDataHandler.MESSAGE,
            campaign_id=uuid4(),
            request_id=uuid4(),
        ),
        False,
    )
    wait_for(lambda: len(seen) == 2)
    return json.loads(seen[1][0])['public_key']


def send_encrypted(
    manager: ControlPlaneManager,
    client_address: str,
    address: str,
    service_key: str,
    keys: IntersectKeyRing,
    *,
    operation: str = 'Secrets.echo',
    payload: bytes = json.dumps(SECRET).encode(),
    context: bytes | None = None,
    **headers,
) -> None:
    raw_headers = create_userspace_message_headers(
        **{
            'source': client_address,
            'destination': address,
            'operation_id': operation,
            'data_handler': IntersectDataHandler.MESSAGE,
            'campaign_id': uuid4(),
            'request_id': uuid4(),
            'encryption_scheme': RSA,
            'requester_public_key': keys.public_key,
            **headers,
        }
    )
    manager.publish_message_bulk(
        f'{address}/request',
        encrypt_payload(payload, service_key, context or encryption_context(raw_headers)),
        'application/json',
        raw_headers,
        False,
    )


def test_data_store_only_contains_encrypted_data() -> None:
    address = 'example-system/enc-minio'
    client_address = 'example-system/enc-minio-client'
    params = message(address, 'StoredSecrets.echo_minio', data_handler=IntersectDataHandler.MINIO)
    keys = IntersectKeyRing()

    def stored_object(service: IntersectService, pointer: bytes) -> bytes:
        return get_minio_object(
            service._data_plane_manager._minio_providers[0], json.loads(pointer)
        )

    with sniffer(address, client_address) as (manager, seen), ExitStack() as stack:
        with running_service('enc-minio', capability=StoredSecrets()) as service:
            running = running_client(params)
            client, received = running.__enter__()
            stack.push(running)
            wait_for(lambda: received)
            assert received == [(address, 'StoredSecrets.echo_minio', False, f'echo {SECRET}')]

            # objects are deleted once they're read, so be our own client to look at the response
            seen.clear()
            service_key = received_public_key(manager, seen, client_address, address)
            seen.clear()
            send_encrypted(
                manager,
                client_address,
                address,
                service_key,
                keys,
                operation='StoredSecrets.echo_minio',
            )
            wait_for(lambda: len(seen) == 2)
            pointer, headers = seen[1]
            assert headers.data_handler == IntersectDataHandler.MINIO
            assert headers.encryption_scheme == RSA
            stored = stored_object(service, pointer)
            assert SECRET.encode() not in stored
            assert (
                decrypt_payload(stored, keys, encryption_context(headers))
                == json.dumps(f'echo {SECRET}').encode()
            )

        # the service is no longer running, so it won't read the request
        seen.clear()
        client._send_userspace_message(params)
        wait_for(lambda: seen)
        pointer, headers = seen[0]
        assert headers.data_handler == IntersectDataHandler.MINIO
        assert headers.encryption_scheme == RSA
        stored = stored_object(service, pointer)
        assert stored
        assert SECRET.encode() not in stored


def test_binary_payload() -> None:
    address = 'example-system/enc-binary'
    data = bytes(range(256))
    params = message(
        address, 'Secrets.reverse_bytes', data, content_type='application/octet-stream'
    )
    with running_service('enc-binary'), running_client(params) as (_, received):
        wait_for(lambda: received)
    assert received == [(address, 'Secrets.reverse_bytes', False, data[::-1])]


def test_endpoints_can_enforce_encryption_schemes() -> None:
    address = 'example-system/enc-enforced'
    capability = Secrets()
    with (
        running_service('enc-enforced', capability=capability),
        running_client(
            message(address, 'Secrets.only_encrypted', encryption_scheme='NONE'),
            message(address, 'Secrets.only_unencrypted'),
            message(address, 'Secrets.only_encrypted', 'allowed 1'),
            message(address, 'Secrets.only_unencrypted', 'allowed 2', encryption_scheme='NONE'),
        ) as (_, received),
    ):
        wait_for(lambda: len(received) == 4)
        errors = [r for r in received if r[2]]
        assert sorted(r[1] for r in errors) == [
            'Secrets.only_encrypted',
            'Secrets.only_unencrypted',
        ]
        assert all(b'encryption scheme' in r[3] for r in errors)
        assert sorted(capability.calls) == ['allowed 1', 'allowed 2']


def test_error_messages_do_not_leak_the_request() -> None:
    """Validation errors contain the invalid value, which was encrypted by the client."""
    address = 'example-system/enc-errors'
    client_address = 'example-system/enc-errors-client'
    keys = IntersectKeyRing()
    with (
        sniffer(address, client_address) as (manager, seen),
        running_service('enc-errors'),
    ):
        with running_client(message(address, 'Secrets.double')) as (_, received):
            wait_for(lambda: received)
        assert received[0][2] is True
        assert SECRET.encode() in received[0][3]

        seen.clear()
        service_key = received_public_key(manager, seen, client_address, address)
        seen.clear()
        send_encrypted(
            manager, client_address, address, service_key, keys, operation='Secrets.double'
        )
        wait_for(lambda: len(seen) == 2)
        payload, headers = seen[1]
        assert headers.message_state == 'ERROR'
        assert headers.encryption_scheme == RSA
        assert SECRET.encode() not in payload
        assert SECRET.encode() in decrypt_payload(payload, keys, encryption_context(headers))


def test_invalid_encrypted_requests_are_not_executed() -> None:
    address = 'example-system/enc-invalid'
    client_address = 'example-system/enc-invalid-client'
    keys = IntersectKeyRing()
    capability = Secrets()
    with (
        sniffer(address, client_address) as (manager, seen),
        running_service('enc-invalid', capability=capability),
    ):
        service_key = received_public_key(manager, seen, client_address, address)
        for problem in (
            # encrypted for somebody else
            {'service_key': IntersectKeyRing().public_key},
            # copied from a different message
            {'context': b'some other message'},
            # response can't be encrypted
            {'requester_public_key': None},
            {'requester_public_key': 'AAAA'},
        ):
            seen.clear()
            send_encrypted(
                manager,
                client_address,
                address,
                **{'service_key': service_key, **problem},
                keys=keys,
            )
            wait_for(lambda: len(seen) == 2)
            assert seen[1][1].message_state == 'ERROR', problem
            assert seen[1][1].encryption_scheme == 'NONE'
            assert capability.calls == []


@contextmanager
def fake_service(address: str, public_key: str) -> Iterator[list[str]]:
    """Something which can publish on the broker, but which can't decrypt anything.

    Returns the operations it has responded to.
    """
    answered = []
    manager = make_message_interceptor()

    def respond(_payload: bytes, _content_type: str, raw_headers: dict[str, str]) -> None:
        headers = validate_userspace_message_headers(raw_headers)
        manager.publish_message_bulk(
            f'{headers.source}/response',
            json.dumps({'public_key': public_key}).encode()
            if headers.operation_id == 'intersect_sdk.get_public_key'
            else b'"forged"',
            'application/json',
            create_userspace_message_headers(
                source=address,
                destination=headers.source,
                operation_id=headers.operation_id,
                data_handler=IntersectDataHandler.MESSAGE,
                campaign_id=headers.campaign_id,
                request_id=headers.request_id,
            ),
            False,
        )
        answered.append(headers.operation_id)

    manager.add_subscription_channel(f'{address}/request', {respond}, False, f'fake-{uuid4()}')
    manager.connect()
    time.sleep(0.5)
    try:
        yield answered
    finally:
        manager.disconnect()


def test_unencrypted_response_to_encrypted_request_is_ignored() -> None:
    address = 'example-system/enc-downgrade'
    forwarder = Forwarder()
    with (
        fake_service(address, IntersectKeyRing().public_key) as answered,
        running_service('enc-downgrade-caller', capability=forwarder),
        running_client(message(address)) as (_, received),
    ):
        forwarder.forward(address)
        wait_for(lambda: answered.count('Secrets.echo') == 2)
        time.sleep(1.0)
        assert received == []
        assert forwarder.responses == []


def test_invalid_public_key_is_reported_as_error() -> None:
    address = 'example-system/enc-bad-public-key'
    forwarder = Forwarder()
    with (
        fake_service(address, 'AAAA') as answered,
        running_service('enc-bad-public-key-caller', capability=forwarder),
        running_client(message(address)) as (_, received),
    ):
        forwarder.forward(address)
        wait_for(lambda: received and forwarder.responses)
    error = (address, 'Secrets.echo', True, b'Could not get the public key of the Service')
    assert received == [error]
    assert forwarder.responses == [error]
    # nothing has been sent without encryption
    assert set(answered) == {'intersect_sdk.get_public_key'}


# KEY MANAGEMENT #######################


def test_client_can_send_encrypted_messages_from_its_callback() -> None:
    """Getting the public key must not block the thread which has to receive it."""
    first, second = 'example-system/enc-chain-one', 'example-system/enc-chain-two'
    with (
        running_service('enc-chain-one'),
        running_service('enc-chain-two'),
        running_client(message(first, encryption_scheme='NONE')) as (_, received),
    ):
        # the client does not know either key at this point
        received.next_messages = [message(second, payload='2'), message(first, payload='3')]
        if received:  # response was faster than us
            pytest.skip('response arrived before the test was set up')
        wait_for(lambda: len(received) == 3)
    assert [r[3] for r in received] == [f'echo {SECRET}', 'echo 2', 'echo 3']


def test_public_key_is_cached() -> None:
    address = 'example-system/enc-cached'
    with (
        sniffer(address) as (_, seen),
        running_service('enc-cached'),
        running_client(message(address)) as (client, received),
    ):
        wait_for(lambda: received)
        client._send_userspace_message(message(address, payload='again'))
        wait_for(lambda: len(received) == 2)
        operations = [h.operation_id for _, h in seen]
        assert operations == ['intersect_sdk.get_public_key', 'Secrets.echo', 'Secrets.echo']


def test_service_restarts_with_a_different_key() -> None:
    address = 'example-system/enc-restart'
    with ExitStack() as stack:
        with running_service('enc-restart'):
            running = running_client(message(address, payload='before'))
            client, received = running.__enter__()
            stack.push(running)
            wait_for(lambda: received)
        received.clear()
        capability = Secrets()
        with running_service('enc-restart', capability=capability):
            # encrypted with a key which no longer exists
            client._send_userspace_message(message(address, payload='after'))
            wait_for(lambda: received)
        assert received == [(address, 'Secrets.echo', False, 'echo after')]
        assert capability.calls == ['after']


def test_key_rotation_without_restart() -> None:
    address = 'example-system/enc-rotate'
    with (
        running_service('enc-rotate') as service,
        running_client(message(address)) as (client, received),
    ):
        wait_for(lambda: received)
        for payload in ('one', 'two', 'three'):
            service.rotate_encryption_key()
            client.rotate_encryption_key()
            received.clear()
            client._send_userspace_message(message(address, payload=payload))
            wait_for(lambda: received)
            assert received[0][2:] == (False, f'echo {payload}')


def test_configured_private_key_is_used() -> None:
    pem = make_pem(b'hunter2')
    expected = IntersectKeyRing.from_pem(pem.encode(), b'hunter2').public_key
    address = 'example-system/enc-own-key'
    get_key = message(address, 'intersect_sdk.get_public_key', None, encryption_scheme='NONE')
    keys = {'private_key': pem, 'private_key_password': 'hunter2'}
    with (
        sniffer(address) as (_, seen),
        running_service('enc-own-key', **keys),
        running_client(get_key, message(address), **keys) as (_, received),
    ):
        wait_for(lambda: len(received) == 2)
        assert received[0] == (
            address,
            'intersect_sdk.get_public_key',
            False,
            {'public_key': expected},
        )
        assert received[1][3] == f'echo {SECRET}'
        assert seen[-1][1].requester_public_key == expected


def test_invalid_private_key(caplog: pytest.LogCaptureFixture) -> None:
    pem = make_pem(b'hunter2')
    for private_key, password in ((pem, 'wrong'), ('garbage', None)):
        with pytest.raises(SystemExit):
            running_service(
                'enc-bad-key', private_key=private_key, private_key_password=password
            ).__enter__()
    assert 'private key' in caplog.text
    assert 'hunter2' not in caplog.text


def test_encryption_needs_to_receive_responses(caplog: pytest.LogCaptureFixture) -> None:
    # without responses, the client can't get the public key
    with pytest.raises(SystemExit):
        running_client(
            message('example-system/anything'), terminate_after_initial_messages=True
        ).__enter__()
    assert 'encryption' in caplog.text


# SERVICE <-> SERVICE ##################


@pytest.mark.parametrize('registry', [AMQP_REGISTRY, MQTT_REGISTRY], ids=['amqp', 'mqtt'])
def test_service_to_service(registry: str) -> None:
    suffix = registry[-1]
    address = f'example-system/enc-callee-{suffix}'
    forwarder = Forwarder()
    with (
        running_service(f'enc-callee-{suffix}', registry),
        running_service(f'enc-caller-{suffix}', registry, forwarder),
    ):
        forwarder.forward(address)
        wait_for(lambda: forwarder.responses)
        forwarder.forward(address, 'Secrets.double', SECRET)
        wait_for(lambda: len(forwarder.responses) == 2)
    assert forwarder.responses[0] == (address, 'Secrets.echo', False, f'echo {SECRET}')
    assert forwarder.responses[1][:3] == (address, 'Secrets.double', True)
    assert SECRET.encode() in forwarder.responses[1][3]


def test_service_to_service_with_restarted_callee() -> None:
    address = 'example-system/enc-callee-restart'
    forwarder = Forwarder()
    with (
        sniffer(address, 'example-system/enc-caller-restart') as (_, seen),
        running_service('enc-caller-restart', capability=forwarder),
    ):
        for payload in ('before', 'after'):
            with running_service('enc-callee-restart'):
                forwarder.forward(address, payload=payload)
                wait_for(lambda p=payload: any(r[3] == f'echo {p}' for r in forwarder.responses))
        assert [r[2] for r in forwarder.responses] == [False, False]
        assert not any(b'before' in p or b'after' in p for p, _ in seen)


def test_encrypted_shutdown_message() -> None:
    """The key of the recipient has to be obtained while shutting down."""
    address = 'example-system/enc-goodbye'
    capability = Secrets()
    with running_service('enc-goodbye', capability=capability):
        with running_service('enc-leaving', capability=Forwarder()) as service:
            service.add_shutdown_messages([(message(address, payload='goodbye'), None)])
        wait_for(lambda: capability.calls)
    assert capability.calls == ['goodbye']
