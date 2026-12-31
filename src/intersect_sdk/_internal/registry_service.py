"""Obtains configuration from the INTERSECT Registry Service.

The Registry Service knows how to connect to the broker and the data stores, and manages the credentials for them.
"""

import urllib3
from intersect_sdk_common import IntersectConfig, IntersectError
from pydantic import HttpUrl, SecretStr, ValidationError

from .logger import logger

_TIMEOUT = urllib3.Timeout(connect=5.0, read=15.0)
_RETRIES = urllib3.Retry(total=3, backoff_factor=0.5, status_forcelist=(502, 503, 504))


class RegistryServiceError(IntersectError):
    """We were not able to get a configuration from the registry service."""


def _get_config(
    registry_service_url: HttpUrl, api_key: SecretStr, endpoint: str, params: dict[str, str]
) -> IntersectConfig:
    url = f'{str(registry_service_url).rstrip("/")}/api/v1/sdk/{endpoint}'
    logger.info('Getting configuration from %s', url)
    try:
        with urllib3.PoolManager(retries=_RETRIES, timeout=_TIMEOUT) as http:
            response = http.request(
                'GET', url, fields=params, headers={'Authorization': api_key.get_secret_value()}
            )
    except urllib3.exceptions.HTTPError as e:
        msg = f'Could not connect to the registry service at {url} : {e}'
        raise RegistryServiceError(msg) from e
    if response.status != 200:
        # limit the length, as we can't be sure that this is really a registry service
        details = response.data[:500].decode(errors='replace')
        msg = f'Registry service at {url} responded with status {response.status}: {details}'
        raise RegistryServiceError(msg)
    try:
        return IntersectConfig.model_validate_json(response.data)
    except ValidationError as e:
        # do not log the values, they may include credentials
        problems = e.errors(include_input=False, include_url=False, include_context=False)
        msg = f'Response from {url} is not a valid configuration, make sure that this is a registry service which is compatible with this version of the SDK: {problems}'
        # do not chain the exception, it includes the values
        raise RegistryServiceError(msg) from None


def get_service_config(
    registry_service_url: HttpUrl, api_key: SecretStr, service_name: str
) -> IntersectConfig:
    """Get the configuration for a Service.

    Raises:
      RegistryServiceError - if there was any issue in getting the configuration
    """
    return _get_config(
        registry_service_url, api_key, 'service_config', {'service_name': service_name}
    )


def get_client_config(registry_service_url: HttpUrl, api_key: SecretStr) -> IntersectConfig:
    """Get the configuration for a Client. The registry service also generates a name for the Client.

    Raises:
      RegistryServiceError - if there was any issue in getting the configuration
    """
    return _get_config(registry_service_url, api_key, 'client_config', {})
