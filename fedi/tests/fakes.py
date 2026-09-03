"""Stand-ins for what a peer answers, so no test reaches the network.

`fetch_actor` checks the address it is about to dial and reads the answer as a
bounded stream, so a mock that only knows how to `.json()` is not enough.
"""

import json
import socket
from unittest.mock import Mock, patch

# Any address that is neither private nor loopback will do.
A_PUBLIC_ADDRESS = "93.184.216.34"


def actor_response(document):
    """Return a response shaped the way `fetch_actor` reads one."""
    response = Mock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.raw.read.return_value = json.dumps(document).encode()
    response.json.return_value = document
    return response


def a_redirect_to(location, status=301):
    """Return the answer a server gives when the thing is one door along."""
    response = Mock()
    response.status_code = status
    response.headers = {"Location": location}
    response.raise_for_status.return_value = None
    return response


def resolving_publicly():
    """Make the names a test dials look like hosts on the public internet."""
    return patch(
        "fedi.utils.socket.getaddrinfo",
        return_value=[(socket.AF_INET, None, None, "", (A_PUBLIC_ADDRESS, 443))],
    )
