"""File operations: paginated reads, fuzzy patch, ripgrep search (ARCH.md §6)."""

from ramp.file.concurrency import FileSnapshot, FileStateCache
from ramp.file.patch import PatchError, PatchResult, Strategy, apply_patch, unified_diff
from ramp.file.search import OutputMode, SearchOutcome, render, search_content, search_files
from ramp.file.write import SyntaxIssue, validate_syntax, write_text

__all__ = [
    "FileSnapshot",
    "FileStateCache",
    "OutputMode",
    "PatchError",
    "PatchResult",
    "SearchOutcome",
    "Strategy",
    "SyntaxIssue",
    "apply_patch",
    "render",
    "search_content",
    "search_files",
    "unified_diff",
    "validate_syntax",
    "write_text",
]
