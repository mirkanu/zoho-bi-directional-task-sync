"""TaskProvider: the structural interface both TodoistClient and NirvanaClient
satisfy (D-01). Selected at startup via TASK_PROVIDER env var -> Settings.task_provider.

typing.Protocol (not abc.ABC) chosen deliberately: this codebase has zero existing
class hierarchies (TodoistClient has no base class, writer.py is standalone
functions) — structural typing lets both concrete clients satisfy this interface
without an inheritance rewrite of working, shipped code.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.core.normalise import NormalisedTask


class ProviderState(str, Enum):
    """The provider-side state of a linked task.

    Nirvana has no separate "completed" bucket: a task the user completes is
    moved into the trash bucket with `done=True` (verified live 2026-12-16 —
    216 active tasks, none completed; 54 trashed tasks, 8 of them completed).
    The four states below are therefore what the provider can actually
    distinguish, and the mirror decision is driven by them.
    """

    ACTIVE = "active"
    COMPLETED = "completed"
    TRASHED = "trashed"
    ABSENT = "absent"


class ProviderStateUnavailable(Exception):
    """The provider's state could not be read at all.

    Distinct from "the task is not there". A caller MUST NOT treat this as
    an absent task: doing so is what turned a completed Nirvana task into a
    deleted Zoho task (2026-12-16). Callers skip the row and retry later.
    """


@dataclass(frozen=True)
class ProviderTask:
    """One provider-side task together with the state it was observed in."""

    state: ProviderState
    normalised: "NormalisedTask | None" = None
    raw: dict | None = None

    @property
    def is_present(self) -> bool:
        return self.state is not ProviderState.ABSENT


class TaskProvider(Protocol):
    async def fetch(self, external_id: str) -> "NormalisedTask":
        """Fetch one task by its external (provider-side) id. Raises a typed
        NotFoundError subclass if the task does not exist — never returns None."""
        ...

    async def fetch_with_state(self, external_id: str) -> ProviderTask:
        """Fetch one task by id, reporting the state it was observed in.

        Returns a ProviderTask whose state is ABSENT only when the provider
        positively reports the task is in no state at all. Raises
        ProviderStateUnavailable when the provider could not be read — never
        reports ABSENT in that case."""
        ...

    async def list_tasks_with_state(self) -> list[ProviderTask]:
        """List the provider's sync-managed tasks, each with its state.

        Providers that cannot enumerate raise ProviderStateUnavailable."""
        ...

    async def create(
        self, normalised: "NormalisedTask", zoho_task_id: str, description: str | None = None
    ) -> str:
        """Create a new task on the provider. Returns the new external id.
        `description` is Todoist-specific (DESC-1..4, existing shipped behavior —
        writes a Zoho-link/deal-context description); Nirvana implementations accept
        and ignore it (Nirvana has no description field, out of scope per CONTEXT.md)."""
        ...

    async def update(self, external_id: str, normalised: "NormalisedTask") -> None:
        """Update title/due_date/priority on an existing task."""
        ...

    async def complete(self, external_id: str) -> None:
        """Mark an existing task complete."""
        ...

    async def delete(self, external_id: str, task_name: str | None = None, notify: bool = True) -> None:
        """Delete (or soft-delete) an existing task.

        Sends a Resend notification unless `notify=False` — batched callers
        (`orphan_sweep`) pass False and emit one cycle summary instead of
        one email per row. The parameter is defaulted so structural typing
        stays satisfied for both implementers and every existing call site
        keeps working.
        """
        ...

    async def close(self) -> None:
        """Release any held HTTP resources (called on shutdown)."""
        ...


def get_provider(settings: "Settings") -> TaskProvider:
    """Factory: instantiate the TaskProvider selected by settings.task_provider.

    Called once at startup (app/main.py lifespan, app/worker/settings.py on_startup).
    """
    if settings.task_provider == "todoist":
        from app.todoist.client import TodoistClient

        return TodoistClient(api_token=settings.todoist_api_token)
    if settings.task_provider == "nirvana":
        from app.nirvana.client import NirvanaClient

        return NirvanaClient(pat=settings.nirvana_pat)
    raise ValueError(
        f"Unknown TASK_PROVIDER: {settings.task_provider!r} — must be 'todoist' or 'nirvana'"
    )
