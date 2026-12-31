"""The registry services which are defined in docker-compose.yml. Each one hands out the credentials of a different protocol."""

from intersect_sdk_common import ControlPlaneConfig, ControlPlaneManager

from .example_schema import TEST_SYSTEM

AMQP_REGISTRY = 'http://127.0.0.1:8002'
MQTT_REGISTRY = 'http://127.0.0.1:8001'

SERVICE_API_KEY = 'example-service-key'
CLIENT_API_KEY = 'example-client-key'


def make_message_interceptor() -> ControlPlaneManager:
    """Directly communicate with the MQTT broker, to see messages exactly as they are."""
    return ControlPlaneManager(
        [
            ControlPlaneConfig(
                system_name=TEST_SYSTEM,
                username='intersect_username',
                password='intersect_password',
                port=1883,
                protocol='mqtt5.0',
                is_root=True,
            )
        ],
    )
