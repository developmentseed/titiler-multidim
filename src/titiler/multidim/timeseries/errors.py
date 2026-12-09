"""Errors raised by the zonal time series core.

The core raises these and nothing HTTP-specific; each front end maps them
to its own error format (FastAPI ``detail`` for REST, openEO error objects
for ``/openeo``) with the same status codes.
"""

from starlette import status


class TimeseriesError(Exception):
    """Base class; `status_code` is the HTTP status both front ends use."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    openeo_code: str = "ProcessParameterInvalid"


class TimeseriesInputError(TimeseriesError):
    """The request cannot be answered as written (bad time, geometry, variable)."""


class TimeseriesBudgetExceeded(TimeseriesError):
    """The read plan exceeds a configured budget; nothing was read.

    Uses 400, as titiler-cmr's timeseries size check does, since the fix is
    on the client side (smaller area, fewer time steps).
    """

    openeo_code = "PayloadTooLarge"


class TimeseriesDeadlineExceeded(TimeseriesError):
    """The read ran past the configured deadline and was abandoned.

    Raised between blocks, before the platform (Lambda / API Gateway) kills
    the request, so the client gets an actionable message instead of a bare
    gateway timeout.
    """

    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    openeo_code = "Timeout"
