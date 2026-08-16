"""Checkpoint inspection and rollback.

A checkpoint is taken before every turn's first mutating tool call. Without a command
to restore one, that safety net is decorative -- which is what it was until now. This
is the ripcord.

Restoring is deliberately non-destructive in one direction only: it rewrites files that
differ from the checkpoint, and leaves everything else alone. Files the agent *created*
are reported but not deleted, because deleting a file the user has since edited is a
worse failure than leaving a stray one behind.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ramp.agent.checkpoint import Checkpoint, CheckpointError, GitCheckpointer
from ramp.session.store import CheckpointRecord, SessionStore
from ramp.util.log import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class UndoPreview:
    """What restoring a checkpoint would do."""

    record: CheckpointRecord
    modified: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    diff: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.modified and not self.created


async def preview(
    store: SessionStore, record: CheckpointRecord, workdir: Path
) -> UndoPreview:
    """Work out what has changed since ``record`` was taken."""
    checkpointer = GitCheckpointer(Path(record.workdir) if record.workdir else workdir)
    checkpoint = Checkpoint(tree=record.tree, files_tracked=record.files_tracked)

    diff = await checkpointer.diff_since(checkpoint)
    in_checkpoint = set(await checkpointer.list_tree(checkpoint))

    # Two sources, because neither alone is complete: `git diff <tree>` reports
    # tracked files that changed but cannot see untracked ones, and `ls-files
    # --others` reports untracked files but says nothing about content.
    modified = [name for name in await checkpointer.changed_files(checkpoint)
                if name in in_checkpoint]
    created = sorted(
        name for name in await checkpointer.untracked_files() if name not in in_checkpoint
    )

    return UndoPreview(record=record, modified=modified, created=created, diff=diff)


async def restore(
    store: SessionStore, record: CheckpointRecord, workdir: Path
) -> list[str]:
    """Roll the working tree back to ``record``. Returns the files rewritten."""
    checkpointer = GitCheckpointer(Path(record.workdir) if record.workdir else workdir)
    checkpoint = Checkpoint(tree=record.tree, files_tracked=record.files_tracked)

    if not await checkpointer.available():
        raise CheckpointError(
            f"{checkpointer.root} is not a git work tree, so there is nothing to restore"
        )

    restored = await checkpointer.restore(checkpoint)
    await store.mark_checkpoint_restored(record.id)
    return restored
