"""Delete what is no longer needed (spec section 5, "Retention").

    python -m freelancer_agent.store.retention             says what would be deleted
    python -m freelancer_agent.store.retention --delete    deletes it

``FA_DATABASE_URL`` holds the address of a login of ``fa_maintenance``; any other login is
refused. What is deleted cannot be brought back, except from a backup.

A project loses its text, its client, its analyses and its drafts 90 days after it was
first seen and after the last of its drafts was finished. The rest of the row stays, so
that the project is not taken for a new one. The audit log is not touched.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Final

from freelancer_agent.config import ConfigError, require_secret
from freelancer_agent.domain.transitions import TERMINAL
from freelancer_agent.store.connection import connect
from freelancer_agent.store.groups import IS_ONLY_IN
from freelancer_agent.store.repository import Repository, StoreError

KEEP_DAYS: Final = 90
KEEP_UPDATES_DAYS: Final = 30
# A run that has more to do leaves the rest to the next one.
MAX_PER_RUN: Final = 500
GROUP: Final = "fa_maintenance"
_FINISHED: Final = [status.value for status in TERMINAL]
# All projects that are due, or the one with ``id``. ``updated_at`` is never earlier than
# the moment a draft was finished. The laptop can still add a row to a purged project, so
# such a project is due again.
_DUE: Final = """
SELECT p.id FROM projects p
WHERE p.first_seen_at < now() - make_interval(days => %(days)s)
  AND (p.purged_at IS NULL
    OR EXISTS (SELECT 1 FROM project_analyses a WHERE a.project_id = p.id)
    OR EXISTS (SELECT 1 FROM drafts d WHERE d.project_id = p.id))
  AND (%(id)s::bigint IS NULL OR p.id = %(id)s)
  AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.project_id = p.id
    AND (d.status <> ALL(%(finished)s)
      OR d.updated_at >= now() - make_interval(days => %(days)s)))
ORDER BY p.first_seen_at, p.id LIMIT %(limit)s
"""
_DUE_REPLIES: Final = """
SELECT id::text FROM drafts
WHERE project_id IS NULL AND status = ANY(%(finished)s)
  AND updated_at < now() - make_interval(days => %(days)s)
ORDER BY id LIMIT %(limit)s
"""
_LIMITS: Final[dict[str, object]] = {
    "days": KEEP_DAYS,
    "finished": _FINISHED,
    "limit": MAX_PER_RUN,
}


@dataclass(frozen=True, slots=True)
class Purged:
    projects: int
    replies: int
    clients: int
    updates: int
    # Steps that did not work, such as a project whose rows were locked for too long.
    failed: int = 0


class RetentionRepository(Repository):
    def check_login(self) -> None:
        rows = self._run(
            "check the login",
            lambda: self._db.execute(IS_ONLY_IN, {"group": GROUP}).fetchall(),
        )
        if rows != [(True,)]:
            raise ConfigError(f"the database login must belong to {GROUP} and to nothing else")

    def due_projects(self) -> list[int]:
        rows = self._run(
            "find projects to purge",
            lambda: self._db.execute(_DUE, _LIMITS | {"id": None}).fetchall(),
        )
        return [row[0] for row in rows]

    def due_replies(self) -> list[str]:
        """Finished drafts of replies that belong to no stored project."""
        rows = self._run(
            "find replies to purge", lambda: self._db.execute(_DUE_REPLIES, _LIMITS).fetchall()
        )
        return [row[0] for row in rows]

    def unused_clients(self) -> int:
        return self._count(
            "count clients",
            "SELECT count(*) FROM clients c WHERE NOT EXISTS"
            " (SELECT 1 FROM projects p WHERE p.client_id = c.id)",
            (),
        )

    def old_updates(self) -> int:
        return self._count(
            "count updates",
            "SELECT count(*) FROM telegram_updates WHERE created_at < now()"
            " - make_interval(days => %s)",
            (KEEP_UPDATES_DAYS,),
        )

    def purge_project(self, project_id: int) -> bool:
        """Everything of one project or nothing; False if it is not due or is in use."""

        def work() -> bool:
            # The lock first: a draft written before it is seen by the check after it, and
            # none can be written while it is held.
            locked = self._db.execute(
                "SELECT 1 FROM projects WHERE id = %s FOR UPDATE SKIP LOCKED", (project_id,)
            ).fetchone()
            due = self._db.execute(_DUE, _LIMITS | {"id": project_id}).fetchone()
            if locked is None or due is None:
                return False
            rows = self._db.execute(
                "SELECT id::text FROM drafts WHERE project_id = %s", (project_id,)
            ).fetchall()
            drafts = [row[0] for row in rows]
            self._delete_drafts(drafts)
            self._db.execute("DELETE FROM project_analyses WHERE project_id = %s", (project_id,))
            self._db.execute(
                "UPDATE projects SET title = NULL, description = NULL, client_id = NULL,"
                " purged_at = coalesce(purged_at, now()) WHERE id = %s",
                (project_id,),
            )
            self._insert_audit("project_purged", None, project_id, None, {"drafts": drafts})
            return True

        return self._run("purge project", work)

    def purge_replies(self, draft_ids: Sequence[str]) -> int:
        def work() -> int:
            self._delete_drafts(draft_ids)
            if draft_ids:
                self._insert_audit("replies_purged", None, None, None, {"drafts": list(draft_ids)})
            return len(draft_ids)

        return self._run("purge replies", work)

    def purge_clients(self) -> int:
        def work() -> int:
            deleted = self._db.execute(
                "DELETE FROM clients c WHERE NOT EXISTS"
                " (SELECT 1 FROM projects p WHERE p.client_id = c.id)"
            ).rowcount
            return self._noted("clients_purged", deleted)

        return self._run("purge clients", work)

    def purge_updates(self) -> int:
        def work() -> int:
            deleted = self._db.execute(
                "DELETE FROM telegram_updates WHERE created_at < now() - make_interval(days => %s)",
                (KEEP_UPDATES_DAYS,),
            ).rowcount
            return self._noted("updates_purged", deleted)

        return self._run("purge updates", work)

    def _noted(self, event: str, deleted: int) -> int:
        """Only how many: an id of a client would be personal data that never goes away."""
        if deleted:
            self._insert_audit(event, None, None, None, {"count": deleted})
        return deleted

    def _delete_drafts(self, draft_ids: Sequence[str]) -> None:
        """With all that belongs to them. The guard of the revisions refuses a draft that is not
        finished."""
        given = (list(draft_ids),)
        self._db.execute("DELETE FROM pending_prompts WHERE draft_id = ANY(%s::uuid[])", given)
        self._db.execute("DELETE FROM approval_tokens WHERE draft_id = ANY(%s::uuid[])", given)
        self._db.execute("DELETE FROM approvals WHERE draft_id = ANY(%s::uuid[])", given)
        self._db.execute("DELETE FROM draft_revisions WHERE draft_id = ANY(%s::uuid[])", given)
        self._db.execute("DELETE FROM drafts WHERE id = ANY(%s::uuid[])", given)


def preview(repo: RetentionRepository) -> Purged:
    """``clients`` are only those without a project now: the purge can free more."""
    return Purged(
        projects=len(repo.due_projects()),
        replies=len(repo.due_replies()),
        clients=repo.unused_clients(),
        updates=repo.old_updates(),
    )


def purge(repo: RetentionRepository) -> Purged:
    """One step that does not work must not keep the others from being done."""
    failed = 0

    def attempt(work: Callable[[], int]) -> int:
        nonlocal failed
        try:
            return work()
        except StoreError as error:
            failed += 1
            sys.stderr.write(f"error: {error}\n")
            return 0

    projects = attempt(
        lambda: sum(attempt(partial(repo.purge_project, one)) for one in repo.due_projects())
    )
    replies = attempt(lambda: repo.purge_replies(repo.due_replies()))
    clients = attempt(repo.purge_clients)
    updates = attempt(repo.purge_updates)
    return Purged(projects, replies, clients, updates, failed)


def main(argv: Sequence[str]) -> int:
    if list(argv) not in ([], ["--delete"]):
        sys.stderr.write(f"{__doc__}")
        return 2
    try:
        with connect(require_secret("database_url")) as connection:
            repo = RetentionRepository(connection)
            repo.check_login()
            found = purge(repo) if argv else preview(repo)
    except (ConfigError, StoreError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 1
    print(
        f"{'deleted' if argv else 'would delete'}: projects {found.projects},"
        f" replies {found.replies}, clients {found.clients}, telegram updates {found.updates}"
    )
    if found.failed:
        sys.stderr.write(f"error: {found.failed} steps did not work, run it again\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
