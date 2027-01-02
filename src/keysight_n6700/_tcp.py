"""TCP transport that refuses to send a query while an unexpected reply is waiting."""

from __future__ import annotations

from scpi_driver_core.exceptions import TransportError
from scpi_driver_core.transport import tcp
from scpi_driver_core.transport.models import ReadRequest, ReplayPolicy

__all__ = ["TcpTransport"]


class TcpTransport(tcp.TcpTransport):
    """A query may only be sent when everything received so far has been read.

    Bytes that are left over would be read as the answer to the next query, and every later
    reading would be one reply behind. They fault the session, as a timeout does.

    Commands without a reply are not checked, so that an ``OUTP OFF`` still goes out. A surplus
    reply that arrives after the next query was sent cannot be told from its answer.
    """

    def transact(
        self,
        outbound: bytes,
        response: ReadRequest,
        *,
        timeout_s: float | None = None,
        replay_policy: ReplayPolicy = ReplayPolicy.NEVER,
        operation_id: str | None = None,
    ) -> bytes:
        with self._lock, self._faulting_io():
            self._require_open()
            self._receive_available(1)
            if self._buffer:
                raise TransportError(
                    "the instrument sent data that no query asked for; the replies can no longer "
                    "be matched to their queries"
                )
            return super().transact(
                outbound,
                response,
                timeout_s=timeout_s,
                replay_policy=replay_policy,
                operation_id=operation_id,
            )
