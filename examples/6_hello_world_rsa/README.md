# Hello World with encryption

This is the "Hello World" example, except that the request and the response are encrypted. Nobody who can read messages on the broker (or objects in a data store) can read the payloads.

There are only two differences to [the original example](../1_hello_world):

- The client sets `encryption_scheme='RSA_AES_2048'` on the message it sends.
- The service sets `encryption_schemes={'RSA_AES_2048'}` on its operation, so it rejects requests which are not encrypted. This is optional; by default, clients can choose if they want to use encryption.

## Running the example

Start the service, and then run the client in a different terminal:

```bash
python -m examples.6_hello_world_rsa.hello_service
python -m examples.6_hello_world_rsa.hello_client
```

The client prints `Hello, hello_client!`.

## How it works

1. The service and the client both generate an RSA key when they start. To use your own key, set `private_key` (and `private_key_password`) in their configuration.
2. Before the client sends its first encrypted message to the service, it calls the `intersect_sdk.get_public_key` operation, which is available on every service. The SDK does this in the background.
3. The client encrypts the payload with a new AES-256-GCM key, and encrypts that key with the public key of the service. It also sends its own public key along.
4. The service decrypts the request, and encrypts the response in the same way, using the public key of the client. This includes error messages which could reveal parts of the request.

Only payloads are encrypted. Anybody with access to the broker can still see who sends messages to whom, and which operations are called. Events and status messages are never encrypted.
