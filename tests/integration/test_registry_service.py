"""
Tests for how Services and Clients obtain their configuration.

To run these tests, you will need a connection to the registry services and their brokers.
"""

import time

import pytest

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
)

from ..fixtures.registry import AMQP_REGISTRY, CLIENT_API_KEY, MQTT_REGISTRY, SERVICE_API_KEY


class Capability(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = 'Capability'

    @intersect_message
    def double(self, param: int) -> int:
        return param * 2


class CapabilityWithMinio(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = 'TestMinioCapability'

    @intersect_message(response_data_transfer_handler=IntersectDataHandler.MINIO)
    def arbitrary_function(self, param: int) -> int: ...


class CapabilityWithInvalidSchema(IntersectBaseCapabilityImplementation):
    intersect_sdk_capability_name = 'InvalidCapability'

    @intersect_message
    def missing_annotation(self, param): ...


def make_service(
    registry: str,
    name: str,
    *,
    key: str = SERVICE_API_KEY,
    capability: type[IntersectBaseCapabilityImplementation] = Capability,
) -> IntersectService:
    return IntersectService(
        [capability()],
        IntersectServiceConfig(registry_service_url=registry, api_key=key, service_name=name),
    )


def make_client(registry: str, destination: str, received: list, key: str = CLIENT_API_KEY):
    def callback(
        source: str, operation: str, has_error: bool, payload: INTERSECT_JSON_VALUE
    ) -> None:
        received.append((source, operation, has_error, payload))

    return IntersectClient(
        IntersectClientConfig(
            registry_service_url=registry,
            api_key=key,
            initial_message_event_config=IntersectClientCallback(
                messages_to_send=[
                    IntersectDirectMessageParams(
                        destination=destination, operation='Capability.double', payload=21
                    )
                ]
            ),
        ),
        user_callback=callback,
    )


@pytest.mark.parametrize(
    ('registry', 'name'), [(AMQP_REGISTRY, 'registry-amqp'), (MQTT_REGISTRY, 'registry-mqtt')]
)
def test_service_and_client_only_need_the_registry_service(registry: str, name: str) -> None:
    address = f'example-system/{name}'
    service = make_service(registry, name)
    assert service._schema['info']['title'] == address
    received = []
    client = make_client(registry, address, received)
    try:
        service.startup()
        time.sleep(1.0)
        client.startup()
        deadline = time.time() + 15
        while not received and time.time() < deadline:
            time.sleep(0.1)
    finally:
        client.shutdown()
        service.shutdown()
    assert received == [(address, 'Capability.double', False, 42)]


def test_invalid_api_key(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(SystemExit):
        make_service(MQTT_REGISTRY, 'registry-denied', key='wrong')
    with pytest.raises(SystemExit):
        make_client(MQTT_REGISTRY, 'example-system/anything', [], key='wrong')
    messages = [r.message for r in caplog.records if r.levelname == 'CRITICAL']
    assert len(messages) == 2
    for message in messages:
        assert '403' in message
        assert 'wrong' not in message


def test_unreachable_registry_service(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(SystemExit):
        make_service('http://127.0.0.1:1', 'registry-unreachable')
    assert 'http://127.0.0.1:1' in caplog.text


def test_not_a_registry_service(caplog: pytest.LogCaptureFixture) -> None:
    # the root of the MINIO API isn't a registry service
    with pytest.raises(SystemExit):
        make_service('http://127.0.0.1:9000', 'registry-is-something-else')
    assert 'http://127.0.0.1:9000' in caplog.text


def test_schema_is_checked_before_contacting_the_registry_service(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(SystemExit):
        make_service(
            'http://127.0.0.1:1', 'registry-schema', capability=CapabilityWithInvalidSchema
        )
    assert 'missing_annotation' in caplog.text
    assert 'http://127.0.0.1:1' not in caplog.text


def test_minio_not_allowed_without_config(caplog: pytest.LogCaptureFixture) -> None:
    # the AMQP registry service isn't configured with a MINIO instance
    with pytest.raises(SystemExit):
        make_service(AMQP_REGISTRY, 'registry-no-minio', capability=CapabilityWithMinio)
    assert (
        "function 'arbitrary_function' should not set response_data_type as IntersectDataHandler.MINIO"
        in caplog.text
    )
