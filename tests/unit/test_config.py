import pytest
from pydantic import TypeAdapter, ValidationError

from intersect_sdk import (
    ControlPlaneConfig,
    DataStoreConfig,
    IntersectClientCallback,
    IntersectClientConfig,
    IntersectServiceConfig,
)

# TESTS #####################


# NOTE: with dataclasses, need to validate dictionaries instead of the dataclass directly


def test_missing_control_plane_config():
    with pytest.raises(ValidationError) as ex:
        TypeAdapter(ControlPlaneConfig).validate_python({})
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 4
    assert {'type': 'missing', 'loc': ('system_name',)} in errors
    assert {'type': 'missing', 'loc': ('username',)} in errors
    assert {'type': 'missing', 'loc': ('password',)} in errors
    assert {'type': 'missing', 'loc': ('protocol',)} in errors


def test_invalid_control_plane_config():
    with pytest.raises(ValidationError) as ex:
        TypeAdapter(ControlPlaneConfig).validate_python(
            ControlPlaneConfig(
                host='',
                username='',
                password='',
                port=0,
                protocol='mqtt',
                system_name='',
            ).__dict__
        )
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 6
    assert {'type': 'string_pattern_mismatch', 'loc': ('system_name',)} in errors
    assert {'type': 'string_too_short', 'loc': ('username',)} in errors
    assert {'type': 'string_too_short', 'loc': ('password',)} in errors
    assert {'type': 'string_too_short', 'loc': ('host',)} in errors
    assert {'type': 'greater_than', 'loc': ('port',)} in errors
    assert {'type': 'literal_error', 'loc': ('protocol',)} in errors


def test_missing_data_plane_config():
    with pytest.raises(ValidationError) as ex:
        TypeAdapter(DataStoreConfig).validate_python({})
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 2
    assert {'type': 'missing', 'loc': ('username',)} in errors
    assert {'type': 'missing', 'loc': ('password',)} in errors


def test_invalid_data_plane_config():
    with pytest.raises(ValidationError) as ex:
        TypeAdapter(DataStoreConfig).validate_python(
            DataStoreConfig(
                host='',
                username='',
                password='',
                port=0,
            ).__dict__
        )
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 4
    assert {'type': 'string_too_short', 'loc': ('username',)} in errors
    assert {'type': 'string_too_short', 'loc': ('password',)} in errors
    assert {'type': 'string_too_short', 'loc': ('host',)} in errors
    assert {'type': 'greater_than', 'loc': ('port',)} in errors


def test_missing_client_config():
    with pytest.raises(ValidationError) as ex:
        IntersectClientConfig()
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 3
    assert {'type': 'missing', 'loc': ('registry_service_url',)} in errors
    assert {'type': 'missing', 'loc': ('api_key',)} in errors
    assert {'type': 'missing', 'loc': ('initial_message_event_config',)} in errors


def test_missing_service_config():
    with pytest.raises(ValidationError) as ex:
        IntersectServiceConfig()
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 3
    assert {'type': 'missing', 'loc': ('registry_service_url',)} in errors
    assert {'type': 'missing', 'loc': ('api_key',)} in errors
    assert {'type': 'missing', 'loc': ('service_name',)} in errors


def test_invalid_service_config():
    with pytest.raises(ValidationError) as ex:
        IntersectServiceConfig(
            registry_service_url='registry',
            api_key='',
            service_name='not/valid',
            status_interval=1,
        )
    errors = [{'type': e['type'], 'loc': e['loc']} for e in ex.value.errors()]
    assert len(errors) == 4
    assert {'loc': ('registry_service_url',), 'type': 'url_parsing'} in errors
    assert {'loc': ('api_key',), 'type': 'too_short'} in errors
    assert {'loc': ('service_name',), 'type': 'string_pattern_mismatch'} in errors
    assert {'loc': ('status_interval',), 'type': 'greater_than_equal'} in errors


@pytest.mark.parametrize('name', ['', 'ab', '-abc', 'ABC', 'under_score', 'a.b.c', 'a' * 64])
def test_invalid_service_names(name: str):
    with pytest.raises(ValidationError):
        IntersectServiceConfig(
            registry_service_url='http://localhost:8000', api_key='key', service_name=name
        )


def test_configuration_from_before_0_10_is_rejected():
    """Silently ignoring these would lead to confusing errors later on."""
    with pytest.raises(ValidationError) as ex:
        IntersectServiceConfig(
            registry_service_url='http://localhost:8000',
            api_key='key',
            service_name='service',
            brokers=[],
        )
    assert [e['type'] for e in ex.value.errors()] == ['extra_forbidden']


# VALIDS ################


def test_valid_service_config():
    config = IntersectServiceConfig(
        registry_service_url='https://intersect.example.org/registry/',
        api_key='secret',
        service_name='ello-14',
        status_interval=500.5,
    )
    assert config.service_name == 'ello-14'
    # don't leak credentials into logs
    assert 'secret' not in repr(config)


def test_valid_client_config():
    config = IntersectClientConfig(
        registry_service_url='http://localhost:8000',
        api_key='secret',
        initial_message_event_config=IntersectClientCallback(),
    )
    assert 'secret' not in repr(config)
