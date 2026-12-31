"""Client specific configuration types."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr
from typing_extensions import final

from ..client_callback_definitions import IntersectClientCallback


@final
class IntersectClientConfig(BaseModel):
    """The user-provided configuration needed to integrate with INTERSECT as a client."""

    registry_service_url: HttpUrl
    """
    URL of the INTERSECT Registry Service, which provides us with everything needed to connect to the broker and the data stores.
    """

    api_key: Annotated[SecretStr, Field(min_length=1)]
    """
    API key for Clients, available on the Registry Service. This is not the API key of a Service.
    """

    initial_message_event_config: IntersectClientCallback
    """
    configuration for:
    1) the initial messages you want to send out
    2) the initial events you want to listen to

    Note that at LEAST one of these should be non-empty.
    """

    resend_initial_messages_on_secondary_startup: bool = False
    """
    if set to True, resend the initial messages if the client is restarted

    (default: False)
    """

    terminate_after_initial_messages: bool = False
    """
    if set to True, will never enter the pub/sub loop and will never wait for responses from the services

    (default: False)
    """

    private_key: SecretStr | None = None
    """
    RSA private key (PEM format, at least 2048 bits), used to decrypt messages which were encrypted for this application.

    By default, a new key is generated every time the application starts. You usually don't need to change this.
    """

    private_key_password: SecretStr | None = None
    """
    The password of the private key, if it has one.
    """

    # pydantic config
    model_config = ConfigDict(revalidate_instances='always', extra='forbid')
