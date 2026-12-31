"""One-off scripting arrangements and user-created orchestrators are Clients. If you're looking to register your application into INTERSECT, please see the intersect_sdk.service module.

The Client is meant to be a way to interact with specific INTERSECT Services through custom scripts. You'll need to have knowledge
of the schemas of these services when constructing your client, as this class does not make any assumptions about the services
beyond how they would be managed in the SDK's own IntersectService class.

Users do not need to interact with the client other than through its constructor and the lifecycle
"start" and "stop" methods.

Most useful definitions and typings will be found in the client_callback_definitions module.
"""

import time
from threading import Lock
from uuid import UUID, uuid4

from intersect_sdk_common import (
    ControlPlaneManager,
    DataPlaneManager,
    IntersectDataHandler,
    IntersectError,
    resolve_user_version,
)
from intersect_sdk_common.control_plane.messages.event import (
    validate_event_message_headers,
)
from intersect_sdk_common.control_plane.messages.userspace import (
    UserspaceMessageHeaders,
    create_userspace_message_headers,
    encryption_context,
    validate_userspace_message_headers,
)
from intersect_sdk_common.encryption import decrypt_payload, encrypt_payload
from pydantic import ValidationError
from typing_extensions import Self, final

from intersect_sdk._internal.generic_serializer import (
    GENERIC_MESSAGE_SERIALIZER,
)

from ._internal.encryption import (
    PUBLIC_KEY_OPERATION,
    EncryptedRequest,
    PeerKeys,
    make_keyring,
)
from ._internal.logger import logger
from ._internal.registry_service import RegistryServiceError, get_client_config
from ._internal.utils import die, send_os_signal
from .client_callback_definitions import (
    INTERSECT_CLIENT_EVENT_CALLBACK_TYPE,
    INTERSECT_CLIENT_RESPONSE_CALLBACK_TYPE,
    IntersectClientCallback,
)
from .config.client import IntersectClientConfig
from .shared_callback_definitions import (
    INTERSECT_RESPONSE_VALUE,
    IntersectDirectMessageParams,
)


@final
class IntersectClient:
    """If you're just wanting to connect into INTERSECT temporarily to send messages between services, use the IntersectClient class.

    Note that the ONLY current stable API is:
    - the constructor
    - startup()
    - shutdown()
    - is_connected()
    - rotate_encryption_key()

    No other functions or parameters are guaranteed to remain stable.

    NOTE: the current implementation requires you have knowledge about the schema of the service(s) you're wanting to communicate with.
    """

    def __init__(
        self,
        config: IntersectClientConfig,
        user_callback: INTERSECT_CLIENT_RESPONSE_CALLBACK_TYPE | None = None,
        event_callback: INTERSECT_CLIENT_EVENT_CALLBACK_TYPE | None = None,
    ) -> None:
        """The constructor performs almost all validation checks necessary to function in the INTERSECT ecosystem, with the exception of checking connections/credentials to any backing services.

        Parameters:
          config: The IntersectClientConfig class
          user_callback: The callback function you can use to handle response messages from Services.
            If this is left empty, you can only send a single message
          event_callback: The callback function you can use to handle events from any Service.
        """
        # this is called here in case a user created the object using "IntersectClientConfig.model_construct()" to skip validation
        config = IntersectClientConfig.model_validate(config)

        if user_callback is not None and not callable(user_callback):
            die('user_callback function should be a callable function if defined')
        if event_callback is not None and not callable(event_callback):
            die('event_callback function should be a callable function if defined')
        if not user_callback and not event_callback:
            die('must define at least one of user_callback or event_callback')
        if not user_callback:
            logger.warning(
                'IntersectClient does not have user_callback defined, so cannot react to responses from other services.'
            )
        if not event_callback:
            logger.warning(
                'IntersectClient does not have event_callback defined, so cannot react to events from other services.'
            )
        # special validation block regarding config
        if (
            not config.terminate_after_initial_messages
            and not config.initial_message_event_config.messages_to_send
            and not config.initial_message_event_config.services_to_start_listening_for_events
        ):
            die(
                'IntersectClientConfig.initial_message_event_config: if "IntersectClientConfig.terminate_after_initial_messages" is not True, must define at least one of: initial messages to send, or initial services to listen for events'
            )

        if config.terminate_after_initial_messages and any(
            message.encryption_scheme != 'NONE'
            for message in config.initial_message_event_config.messages_to_send
        ):
            die(
                'IntersectClientConfig.terminate_after_initial_messages: can not be used with messages which use encryption, because we need to receive the public key of the Service first'
            )

        self._keyring = make_keyring(config.private_key, config.private_key_password)
        self._peer_keys = PeerKeys()
        self._encrypted_requests_lock = Lock()
        self._encrypted_requests: dict[UUID, EncryptedRequest] = {}
        """Encrypted requests which we did not get a response for."""

        self._initial_messages = config.initial_message_event_config.messages_to_send
        self._resend_initial_messages = config.resend_initial_messages_on_secondary_startup
        self._sent_initial_messages = False
        self._terminate_after_initial_messages = config.terminate_after_initial_messages

        try:
            intersect_config = get_client_config(config.registry_service_url, config.api_key)
        except RegistryServiceError as e:
            die(str(e))
        system_name = intersect_config.broker.system_name
        self._system_name = system_name
        # this is a temporary name which the registry service generated for us
        self._client_name = intersect_config.service_name
        self._address = f'{system_name}/{self._client_name}'

        self._data_plane_manager = DataPlaneManager(
            system_name, self._client_name, intersect_config.data_stores
        )
        self._control_plane_manager = ControlPlaneManager(
            control_configs=[intersect_config.broker],
            # if the credentials get rotated, keep our name, since Services may be about to respond to it
            get_refreshed_config=lambda _system_name: (
                get_client_config(config.registry_service_url, config.api_key).broker
            ),
        )
        if not config.terminate_after_initial_messages:
            # We only SUBSCRIBE to this channel. Without a user callback, we still need it to receive public keys.
            # Do not persist, as we use the temporary client information to build this.
            self._control_plane_manager.add_subscription_channel(
                f'{self._address}/response',
                {self._handle_userspace_message},
                persist=False,
                queue_name=self._client_name,
            )
            if event_callback:
                # Do not persist, as event messages are meant to be short-lived.
                # Creating a dedicated queue for a Client is not feasible here.
                for (
                    service
                ) in config.initial_message_event_config.services_to_start_listening_for_events:
                    self._control_plane_manager.add_subscription_channel(
                        f'{service.hierarchy}/events/{service.capability_name}/{service.event_name}',
                        {self._handle_event_message},
                        persist=False,
                        queue_name=self._client_name,
                    )
        self._user_callback = user_callback
        self._event_callback = event_callback

        self._campaign_id = uuid4()

    @final
    def startup(self) -> Self:
        """This function connects the client to all INTERSECT systems.

        You will need to call this function at least once in your application's lifecycle.
        You will also need to call it again if you call shutdown() on the service, and want to
        restart the INTERSECT connection without killing your application's process.

        This function should only be called in your own lifecycle functions. The default INTERSECT
        lifecycle loop will call it prior to starting the main lifecycle loop.
        """
        logger.info('Client is starting up')

        self._control_plane_manager.connect()

        if self.considered_unrecoverable():
            logger.error('Cannot start service due to unrecoverable error')
            return self

        # TODO this is necessary to avoid certain data races
        # specifically, trying to publish messages before AMQP channels are open
        # this problem is quite noticeable with the AMQP hello-world example,
        # and has nothing to do with the Service at all.
        time.sleep(1.0)

        if self._resend_initial_messages or not self._sent_initial_messages:
            for message in self._initial_messages:
                self._send_userspace_message(message)

        self._sent_initial_messages = True

        logger.info('Client startup complete')

        if self._terminate_after_initial_messages:
            logger.info('Client terminating')
            send_os_signal()

        return self

    @final
    def shutdown(self, reason: str | None = None) -> Self:
        """This function disconnects the client from INTERSECT configurations. It does NOT otherwise drop anything else from memory.

        This function should generally be called immediately after the broker connection loop.

        The function should only be called in your own lifecycle functions. The default INTERSECT
        lifecycle loop will call it once it breaks out of the main lifecycle loop.

        Params:
          - reason: an optional description you may provide as to why the adapter is shutting down (currently unused for client).
        """
        logger.info(f'Client is shutting down (reason: {reason})')

        self._control_plane_manager.disconnect()

        logger.info('Client shutdown complete')
        return self

    @final
    def is_connected(self) -> bool:
        """Check if we're currently connected to the INTERSECT brokers.

        Returns:
          True if we are currently connected to INTERSECT, False if not
        """
        return self._control_plane_manager.is_connected()

    @final
    def considered_unrecoverable(self) -> bool:
        """Check if any broker is considered to be in an unrecoverable state.

        Returns:
          - True if we can't recover, false otherwise
        """
        return self._control_plane_manager.considered_unrecoverable()

    @final
    def rotate_encryption_key(
        self, private_key: str | None = None, password: str | None = None
    ) -> Self:
        """Replace the key which Services use to encrypt their responses to us.

        Responses to requests which were sent before this can still be read, unless you call this function again before they arrive.

        Params:
          - private_key: RSA private key in PEM format. If not specified, a new key is generated.
          - password: password of the private key, if it has one

        Raises:
          - intersect_sdk_common.encryption.IntersectInvalidKeyError - if the private key can't be used. The current key remains in use.
        """
        self._keyring.rotate(
            private_key.encode() if private_key is not None else None,
            password.encode() if password is not None else None,
        )
        return self

    def _handle_userspace_message(
        self, payload: bytes, content_type: str, raw_headers: dict[str, str]
    ) -> None:
        """Broker callback, deserialize and validate a userspace message from a broker."""
        # safety check in case we get messages back faster than we can send them
        if self._terminate_after_initial_messages:
            return

        try:
            headers = validate_userspace_message_headers(raw_headers)
            logger.debug(f'Received userspace message:\n{headers}')
        except ValidationError as e:
            logger.warning(
                f'Invalid message received on userspace message channel, ignoring. Full message:\n{e}'
            )
            # NOTE
            # This may seem fairly drastic for an error which would be routinely dropped in the service,
            # but I would argue that it's fine here. If a service isn't sending valid messages,
            # the client has bigger problems.
            send_os_signal()
            return

        # ONE: HANDLE CORE COMPAT ISSUES
        # is this first branch necessary? May not be in the future
        if self._address != headers.destination or not resolve_user_version(
            headers.sdk_version, headers.source, headers.data_handler
        ):
            # NOTE
            # Again, I would argue that while this may seem drastic, it's fine here.
            # A client should NEVER be getting messages not addressed to it in a normal workflow.
            # A client should also know enough about service SDK versions to know if
            # it's even possible to try to send messages between them.
            send_os_signal()
            return

        if headers.message_state not in ('COMPLETE', 'ERROR'):
            logger.debug('Request %s is still in progress', headers.request_id)
            return

        if self._peer_keys.is_key_request(headers.source, headers.request_id):
            self._handle_public_key(headers, payload)
            return

        if not self._user_callback:
            # we're not interested in responses
            with self._encrypted_requests_lock:
                self._encrypted_requests.pop(headers.request_id, None)
            return

        if headers.encryption_scheme == 'NONE' and not self._accept_unencrypted_response(
            headers, payload
        ):
            return

        # TWO: GET DATA FROM APPROPRIATE DATA STORE AND DESERIALIZE IT
        try:
            request_params = self._data_plane_manager.incoming_message_data_handler(
                payload, headers.data_handler
            )
            if headers.encryption_scheme != 'NONE':
                request_params = decrypt_payload(
                    request_params, self._keyring, encryption_context(headers)
                )
            if content_type == 'application/json':
                request_params = GENERIC_MESSAGE_SERIALIZER.validate_json(request_params)
        except ValidationError as e:
            logger.warning(f'Service sent back invalid response:\n{e}')
            # NOTE
            # If the service sent something back which caused ValidationError
            # to fail on an Any-typed TypeAdapter, the problem is with the service.
            # I'd kill the client just to be safe.
            send_os_signal()
            return
        except IntersectError:
            # NOTE
            # This is less controversial here. This indicates that the client
            # couldn't talk to the data plane instance, or that the response was not encrypted for us.
            send_os_signal()
            return

        with self._encrypted_requests_lock:
            self._encrypted_requests.pop(headers.request_id, None)

        self._call_user_callback(
            headers.source,
            headers.operation_id,
            headers.message_state == 'ERROR',
            request_params,
        )

    def _accept_unencrypted_response(
        self, headers: UserspaceMessageHeaders, payload: bytes
    ) -> bool:
        """Check if we should give an unencrypted response to the user.

        This is always the case if the request was not encrypted. Otherwise, the Service may only do this if it rejected our request.
        """
        with self._encrypted_requests_lock:
            request = self._encrypted_requests.get(headers.request_id)
        if request is None:
            return True
        if (
            headers.message_state != 'ERROR'
            or headers.source != request.params.destination
            or headers.operation_id != request.params.operation
        ):
            logger.warning('Ignoring unencrypted response to encrypted request:\n%s', headers)
            return False
        if request.rejection is not None:
            # we already tried again
            return True
        request.rejection = payload
        self._peer_keys.forget(request.params.destination, request.public_key)
        request.waiting_for_key = True
        self._send_encrypted_requests(request.params.destination)
        return False

    def _call_user_callback(
        self, source: str, operation: str, has_error: bool, payload: INTERSECT_RESPONSE_VALUE
    ) -> None:
        # THREE: CALL USER FUNCTION AND GET RETURN
        try:
            # NOTE: the way the service sends a message, errors and non-errors can be handled identically.
            # Leave it to the user to determine how they want to handle an error.
            user_function_return = self._user_callback(
                source,
                operation,
                has_error,
                payload,
            )  # type: ignore[misc]
            # mypy note: when we are in this function, we know that the callback has been defined
        except Exception as e:  # noqa: BLE001 (need to catch all possible exceptions to gracefully handle the thread)
            logger.warning(f"Exception from user's callback function:\n{e}")
            # NOTE
            # This is a DELIBERATE design decision. ALL uncaught Exceptions should terminate the pub/sub loop!
            # Users are even encouraged to deliberately raise Exceptions!
            # Almost every application will want to loop forever until a certain condition.
            # You could argue that OS signals can interfere with other parts of the application.
            # In the future, we may want to allow users to specify an alternate callback.
            send_os_signal()
            return

        self._handle_client_callback(user_function_return)

    def _handle_event_message(
        self, payload: bytes, content_type: str, raw_headers: dict[str, str]
    ) -> None:
        """Broker callback, deserialize and validate an event message from a broker."""
        # safety check in case we get messages back faster than we can send them
        if self._terminate_after_initial_messages:
            # safety check in case we get messages back faster than we can send them
            return

        try:
            headers = validate_event_message_headers(raw_headers)
            logger.debug(f'Received userspace message:\n{headers}')
        except ValidationError as e:
            logger.warning(
                f'Invalid message received on event message channel, ignoring. Full message:\n{e}'
            )
            # NOTE
            # Unlike Userspace messages, we can safely discard bad event messages without dropping the pubsub loop.
            return

        # ONE: HANDLE CORE COMPAT ISSUES
        if not resolve_user_version(headers.sdk_version, headers.source, headers.data_handler):
            # we can't handle this event message, so ignore it
            return

        # TWO: GET DATA FROM APPROPRIATE DATA STORE AND DESERIALIZE IT
        try:
            request_params = self._data_plane_manager.incoming_message_data_handler(
                payload, headers.data_handler
            )
            if content_type == 'application/json':
                request_params = GENERIC_MESSAGE_SERIALIZER.validate_json(request_params)
        except ValidationError as e:
            logger.warning(f'Service sent back invalid response:\n{e}')
            # NOTE
            # If the service sent something back which caused ValidationError
            # to fail on an Any-typed TypeAdapter, the problem is with the service.
            # I'd kill the client just to be safe.
            send_os_signal()
            return
        except IntersectError:
            # NOTE
            # This is less controversial here. This indicates that the client
            # couldn't talk to the data plane instance.
            send_os_signal()
            return

        # THREE: CALL USER FUNCTION AND GET RETURN
        try:
            # NOTE: the way the service sends a message, errors and non-errors can be handled identically.
            # Leave it to the user to determine how they want to handle an error.
            event_function_return = self._event_callback(
                headers.source,
                headers.capability_name,
                headers.event_name,
                request_params,
            )  # type: ignore[misc]
            # mypy note: when we are in this function, we know that the callback has been defined
        except Exception as e:  # noqa: BLE001 (need to catch all possible exceptions to gracefully handle the thread)
            logger.warning(f"Exception from user's callback function:\n{e}")
            # NOTE
            # This is a DELIBERATE design decision. ALL uncaught Exceptions should terminate the pub/sub loop!
            # Users are even encouraged to deliberately raise Exceptions!
            # Almost every application will want to loop forever until a certain condition.
            # You could argue that OS signals can interfere with other parts of the application.
            # In the future, we may want to allow users to specify an alternate callback.
            send_os_signal()
            return
        self._handle_client_callback(event_function_return)

    def _handle_client_callback(self, user_value: IntersectClientCallback | None) -> None:
        """Validate the user's return value from a callback, and send messages + change events listened to as dictated."""
        if not user_value:
            # continue listening for additional messages, but no need to send one out
            return
        try:
            validated_result = IntersectClientCallback.model_validate(user_value)
        except ValidationError as e:
            logger.error(f'Return value does not match IntersectClientCallback specification\n{e}')
            # NOTE - this is deliberate because a user should be returning correct values
            send_os_signal()
            return

        if self._event_callback:
            for add_event in validated_result.services_to_start_listening_for_events:
                self._control_plane_manager.add_subscription_channel(
                    f'{add_event.hierarchy}/events/{add_event.capability_name}/{add_event.event_name}',
                    {self._handle_event_message},
                    queue_name=self._client_name,
                    persist=False,
                )
            for remove_event in validated_result.services_to_stop_listening_for_events:
                self._control_plane_manager.remove_subscription_channel(
                    f'{remove_event.hierarchy}/events/{remove_event.capability_name}/{remove_event.event_name}'
                )

        # sending userspace messages without the callback is okay, we just won't get the response
        for message in validated_result.messages_to_send:
            self._send_userspace_message(message)

    def _send_userspace_message(self, params: IntersectDirectMessageParams) -> None:
        """Send a userspace message, be it an initial message from the user or from the user's callback function.

        If the message needs to be encrypted and we don't know the public key of the Service, this requests the key and returns immediately. The message is sent once we have the key.
        """
        request_id = uuid4()
        if params.encryption_scheme == 'NONE':
            self._publish_userspace_message(params, request_id)
            return
        with self._encrypted_requests_lock:
            self._encrypted_requests[request_id] = EncryptedRequest(request_id, params)
        self._send_encrypted_requests(params.destination)

    def _send_encrypted_requests(self, destination: str) -> None:
        """Send all requests which are waiting for the public key of a Service, or ask for the key."""
        public_key, key_request_id = self._peer_keys.get(destination)
        if public_key is None:
            if key_request_id is not None:
                self._publish_userspace_message(
                    IntersectDirectMessageParams(
                        destination=destination, operation=PUBLIC_KEY_OPERATION, payload=None
                    ),
                    key_request_id,
                )
            return
        for request in self._take_waiting_requests(destination):
            if request.rejection is not None and request.public_key == public_key:
                # the key was not the problem
                self._fail_encrypted_request(request, request.rejection)
            else:
                request.public_key = public_key
                self._publish_userspace_message(request.params, request.request_id, public_key)

    def _take_waiting_requests(self, destination: str) -> list[EncryptedRequest]:
        with self._encrypted_requests_lock:
            requests = [
                request
                for request in self._encrypted_requests.values()
                if request.waiting_for_key and request.params.destination == destination
            ]
            for request in requests:
                request.waiting_for_key = False
        return requests

    def _handle_public_key(self, headers: UserspaceMessageHeaders, payload: bytes) -> None:
        """Handle the response to our request for a public key."""
        if self._peer_keys.handle_response(
            headers.source,
            has_error=headers.message_state == 'ERROR'
            or headers.data_handler != IntersectDataHandler.MESSAGE,
            payload=payload,
        ):
            self._send_encrypted_requests(headers.source)
            return
        for request in self._take_waiting_requests(headers.source):
            self._fail_encrypted_request(
                request,
                request.rejection or b'Could not get the public key of the Service',
            )

    def _fail_encrypted_request(self, request: EncryptedRequest, error: bytes) -> None:
        with self._encrypted_requests_lock:
            self._encrypted_requests.pop(request.request_id, None)
        if self._user_callback:
            self._call_user_callback(
                request.params.destination, request.params.operation, True, error
            )

    def _publish_userspace_message(
        self,
        params: IntersectDirectMessageParams,
        request_id: UUID,
        public_key: str | None = None,
    ) -> None:
        """Send a message which is ready to be sent.

        Params:
          - params: the message
          - request_id: ID of the request
          - public_key: key of the destination. Required if the message needs to be encrypted.
        """
        # ONE: SERIALIZE FUNCTION RESULTS
        # (function input should already be validated at this point)
        if params.content_type == 'application/json':
            serialized_msg = GENERIC_MESSAGE_SERIALIZER.dump_json(params.payload, warnings=False)
        else:
            if not isinstance(params.payload, bytes):
                logger.error('Content must be bytes if content-type is not application/json')
                send_os_signal()
                return
            serialized_msg = params.payload

        headers = create_userspace_message_headers(
            source=self._address,
            destination=params.destination,
            data_handler=params.data_handler,
            operation_id=params.operation,
            campaign_id=self._campaign_id,
            request_id=request_id,
            encryption_scheme=params.encryption_scheme,
            requester_public_key=self._keyring.public_key if public_key else None,
        )

        # TWO: SEND DATA TO APPROPRIATE DATA STORE
        try:
            if public_key:
                serialized_msg = encrypt_payload(
                    serialized_msg, public_key, encryption_context(headers)
                )
            payload = self._data_plane_manager.outgoing_message_data_handler(
                serialized_msg,
                'application/octet-stream' if public_key else params.content_type,
                params.data_handler,
            )
        except IntersectError:
            # NOTE
            # This is less controversial here. This indicates that the client
            # couldn't talk to the data plane instance.
            send_os_signal()
            return

        # THREE: SEND MESSAGE
        logger.debug(f'Send userspace message:\n{headers}')
        channel = f'{params.destination}/request'
        # WARNING: If both the Service and the Client drop, the Service will execute the command
        # but cannot communicate the response to the Client.
        # in experiment controllers or production, you'll want to set persist to True
        self._control_plane_manager.publish_message_single(
            channel,
            payload,
            params.content_type,
            headers,
            persist=False,
            system_name=self._system_name,
        )
