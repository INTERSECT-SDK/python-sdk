Core Concepts
=============

The INTERSECT-SDK is meant to be a library, not a framework. Its goal is to minimize the amount of code you have to write to integrate with
the INTERSECT ecosystem, but otherwise has no opinions as to how you construct your application. INTERSECT-SDK can be integrated directly into a
scientific application, can be run as a standalone application, and can be integrated into other types of applications (such as REST APIs).

Service
-------

The INTERSECT Service is the main gateway between a user's scientific application and the wider INTERSECT ecosystem. It will handle all interaction
with backing services (such as message brokers and the data plane) and will manage all incoming/outgoing traffic with your application. There are only
a few things you need to provide to the service: your own CapabilityImplementation class, and the service configuration.

The IntersectServiceConfig class requires the URL of the INTERSECT Registry Service, the name which you reserved for your Service on it, and the API key it generated for you.
The Registry Service provides the SDK with everything needed to connect to the message broker and the data stores, so you never have to configure these yourself.
You can also configure the status interval (how often you update your status and send it out to INTERSECT Core).

Other applications send messages to your Service through its address, which always has the format ``<SYSTEM NAME>/<SERVICE NAME>``. The system name is determined by the Registry Service.

Your CapabilityImplementation will also need to be able to generate a schema.

CapabilityImplementation
------------------------

If you've written REST APIs, writing a CapabilityImplementation will look very similar. You need to provide a single CapabilityImplementation class; you have complete control over your constructor, your class state variables, and your class methods.
The only restriction is that your class will have to extend ``IntersectBaseCapabilityImplementation``. If you override the ``__init__()`` function, be sure to call ``super().__init__()``

A CapabilityImplementation class contains several ``@intersect_message()`` annotated functions, and one ``@intersect_status()`` annotated function.
These functions are INTERSECT's entrypoints into your application.

Message functions should take in up to one argument, and should produce a return value. Status functions should take in no parameters,
should produce a return value, and should be something which is cheap to call.

When writing a message function or a status function, all parameters and return values must contain a valid type annotation.
Please see the :doc:`pydantic` page for more information about valid types.

Arguments to the ``@intersect_message()`` decorator can be used to specify specific details about your function; for example, the Content-Types of both the request and response parameter, the data provider for the response data, and whether you want to allow type coercion in the request.

Exception Handling
^^^^^^^^^^^^^^^^^^

By default, if a Capability raises an Exception, unhandled or otherwise, it will be logged server-side but the information will NOT be sent to the Client. To send a more detailed message to the Client, catch error messages yourself and raise ``IntersectCapabilityError`` with your error string as the argument:

Note that you should be very careful about what Exception information you include when you raise ``IntersectCapabilityError``.

Here is an example

.. code-block:: python

    from pydantic import BaseModel
    from intersect_sdk import IntersectBaseCapabilityImplementation, IntersectCapabilityError

    class InputType(BaseModel):
        # ...
        pass

    class OutputType(BaseModel):
        # ...
        pass

    class YourCapability(IntersectBaseCapabilityImplementation):

        # assume that the "debug" parameter is a configuration value
        def __init__(self, debug: bool):
            super().__init__()
            self.debug = debug

        def _internal_function(self, request: InputType) -> OutputType:
            # this function may raise an exception
            pass

        @intersect_message()
        def my_message(self, request: InputType) -> OutputType:
            # if "request" is not an integer,
            try:
                self._internal_function(request)
            except (FileNotFoundError, ValueError) as e:  # only raising specific kinds of exceptions, let other exceptions propagate (they will be caught by the INTERSECT-SDK)
                if self.debug:
                    # propagate the exception message to the client
                    raise IntersectCapabilityError(f'An error occurred in my_message: {str(e)}')
                # do NOT propagate the exception message to the client
                raise

CapabilityImplementation - Events
---------------------------------

You can emit events globally, with or without input from other INTERSECT messages.

To do this, you must create a mapping of keys to ``IntersectEventDefinition`` as your BaseCapability's ``intersect_sdk_events`` class variable.
An IntersectEventDefinition consists of an ``event_type``, which is the typing of the event you'll emit.

You can emit an event by calling ``self.intersect_sdk_emit_event(event_name, event)`` . The typing of ``event`` must match the typing of ``IntersectEventDefinition(event_type)``.

A simple example of how to configure this:

.. code-block:: python

    class YourCapability(IntersectBaseCapabilityImplementation):
        # You should configure it on the class itself. Do NOT configure it on the instance.
        intersect_sdk_events: ClassVar[dict[str, IntersectEventDefinition]] = {
            'my_integer_event': IntersectEventDefinition(event_type=int),
            'my_str_event': IntersectEventDefinition(event_type=str),
            'my_float_event': IntersectEventDefinition(event_type=float),
        }


Now this capability can call ``self.intersect_sdk_emit_event('my_integer_event', value)`` as long as "value" is actually an integer.

Client
------

Clients can be used to script interaction with INTERSECT. The only configuration needed by clients can be addressed in the IntersectClientConfig;
you need to provide the URL of the INTERSECT Registry Service, and the API key for Clients which is shown on it. Clients don't have to reserve a name.

Users need to provide clients with initial messages to send and a callback function which handles interaction with messages from other services.

Encryption
----------

By default, anything which can read messages on the message broker or objects in the data stores can also read your data. To prevent this, set the ``encryption_scheme`` of your IntersectDirectMessageParams to ``'RSA_AES_2048'``. The payload of the request, the payload of the response, and error messages which depend on the payload can then only be read by the Client and the Service. This works for both Clients and service-to-service requests, and with every content type and data handler.

The SDK exchanges public keys automatically. If it doesn't know the public key of a Service yet, it obtains it in the background, and sends your message afterwards. If it can't get a valid key, your callback function is called with an error.

As a Service author, you don't have to do anything to support encryption. If an operation should only be callable with encryption, use ``@intersect_message(encryption_schemes={'RSA_AES_2048'})``. The supported schemes of each operation are part of the schema.

Services and Clients generate a new RSA key when they start. You can provide your own key with the ``private_key`` and ``private_key_password`` options of IntersectServiceConfig and IntersectClientConfig. To change the key without a restart, call ``rotate_encryption_key()``; messages which were encrypted with the previous key can still be read.

Keep in mind that:

- Only payloads are encrypted. The addresses, the name of the operation, and all other headers are always readable.
- Events and status messages are never encrypted.
- Encryption does not prove who sent a message, and public keys are exchanged through the message broker. You still need to trust it to only allow a Service to send messages on behalf of itself.
