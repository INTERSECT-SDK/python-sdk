from typing import Literal


def get_service_queue_name(
    service_name: str, message_type: Literal['request', 'response', 'events']
) -> str:
    """Get the name of one of the Service's queues.

    The Registry Service creates these queues, so this always has to match how the Registry Service names them.
    """
    return f'SVC_{service_name}-{message_type}'
