"""Provider adapter contract. No credentials, transport or vendor is required by the gateway."""
from dataclasses import dataclass
from typing import Protocol

from . import Observation


@dataclass(frozen=True)
class RemoteStatus:
    remote_id: str
    observation: Observation | None
    retry_after_seconds: float = 0


class AsyncProvider(Protocol):
    def status(self, remote_id: str) -> RemoteStatus: ...


class CloudPoller:
    """One worker-owned poll schedule per remote job. Callbacks can supply the same RemoteStatus."""
    def __init__(self, provider: AsyncProvider, remote_id, interval=5):
        self.provider = provider
        self.remote_id = remote_id
        self.interval = interval
        self.next_poll = 0
        self.latest = None

    def receive(self, report, now):
        if report.remote_id != self.remote_id:
            return self.latest
        if report.observation is not None and (self.latest is None or report.observation.observed >= self.latest.observed):
            self.latest = report.observation
        self.next_poll = max(self.next_poll, now + max(self.interval, report.retry_after_seconds))
        return self.latest

    def tick(self, now):
        if now >= self.next_poll:
            self.next_poll = now + self.interval
            self.receive(self.provider.status(self.remote_id), now)
        return self.latest


def waiting_response(when):
    """A synchronous request has left the worker; provider-side execution is opaque."""
    return Observation('waiting_provider', when)
