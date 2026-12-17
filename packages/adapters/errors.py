"""Expected transport and response errors that can be recorded per test case."""

import httpx

ADAPTER_REQUEST_ERRORS = (
    httpx.HTTPError,
    httpx.InvalidURL,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
)
