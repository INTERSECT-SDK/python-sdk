"""Service specific configuration types."""

from typing import Annotated

from intersect_sdk_common.config import HIERARCHY_REGEX
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, PositiveFloat, SecretStr


class IntersectServiceConfig(BaseModel):
    """The user-provided configuration needed to integrate with INTERSECT."""

    registry_service_url: HttpUrl
    """
    URL of the INTERSECT Registry Service, which provides us with everything needed to connect to the broker and the data stores.
    """

    api_key: Annotated[SecretStr, Field(min_length=1)]
    """
    API key which the Registry Service generated for your Service.
    """

    service_name: Annotated[str, Field(pattern=f'^{HIERARCHY_REGEX}$')]
    """
    The name which you reserved for your Service on the Registry Service.
    """

    status_interval: PositiveFloat = Field(default=300.0, ge=30.0, lt=1500.0)
    """
    How often to send status messages through the broker (seconds) (default: 300)

    This value must be greater than 30 seconds but less than 25 minutes, as every 30 minutes the resource service will check to
    get the last reply time of the adapter, and will automatically mark the adapter as having an
    unknown lifecycle status if the adapter has not made some kind of response. (We give 5 minutes
    as a potential time buffer.)
    """

    private_key: SecretStr | None = None
    """
    RSA private key (PEM format, at least 2048 bits), used to decrypt messages which were encrypted for this application.

    By default, a new key is generated every time the application starts. You usually don't need to change this, unless requests which were sent before
    a restart need to remain readable after it.
    """

    private_key_password: SecretStr | None = None
    """
    The password of the private key, if it has one.
    """

    # pydantic config
    model_config = ConfigDict(revalidate_instances='always', extra='forbid')
