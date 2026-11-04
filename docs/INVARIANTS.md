# Invariants

Twenty-one rules that carry scar tissue. Each one was a real, shipped bug — in the prior
attempt at this spec or in this one. Code comments cite them by number ("invariant 13");
the numbers are stable.

A change that undoes one of these needs a better reason than the one that put it here.

1. **Malformed tool-call arguments never become `{}`.** They become a `ToolCall` carrying an error, surfaced to the model so it can reissue.
2. **`patch` strategies return character spans**, and one shared function does the splice. A strategy cannot report a position it did not find.
3. **Ambiguous edits raise**, never silently take the first match. Every failure path leaves the file byte-identical.
4. **`TextForm` captures BOM and line endings** before an edit and restores them after.
5. **Subprocesses spawn with `start_new_session=True`.** Without it, killing a timed-out command kills ramp.
6. **The permission handler is wired at the composition root.** An unwired "ask" denies, which makes `bash` unreachable in the default `dev` preset.
7. **The cancel token comes from the actor.** Never construct an `asyncio.Event()` at a call site.
8. **The AST discovery cache is checked *before* parsing.**
9. **Textual APIs are verified against the installed version**, never against ARCH.md's snippets.
10. **A subprocess transport is closed, not just reaped** — `ramp.util.proc.release`, in
    a `finally`, at every spawn site. Reaping tells you the child exited; the pipes stay
    registered with the loop, so a transport still open at shutdown is finalised
    afterwards and prints `RuntimeError: Event loop is closed` with a traceback. This is
    **version-dependent**: 3.12's `communicate()` closes it, 3.11's does not for
    `stdout=PIPE` alone — and `uv` installs 3.11, so a green suite on 3.12 proves
    nothing. It first shipped as a private `_release` copied into four modules while six
    other spawn sites had nothing; `tests/test_shutdown.py` fails on both the absence and
    a re-grown copy.
11. **ctrl-c cancels; it does not raise.** `cli/main._graceful` installs a SIGINT
    handler that cancels the task, so `finally` blocks — including `Runtime.aclose` —
    run on a live loop with time to stop MCP servers and close pipes. Left as a
    KeyboardInterrupt, cleanup runs inside an already-cancelled coroutine where the next
    `await` can be cancelled again, and whatever is skipped becomes the traceback above.
    A second ctrl-c stops asking nicely.
12. **`ramp/util/git.py` is the only place a git subprocess is spawned**, aside from
    `checkpoint.py` and `workspace.py`, which return `None` on failure on purpose. It
    had drifted to four copies before; `worktree.py` now wraps it.
13. **A cancellation must reach the work, not just the waiter.** Three sites treated
    "the turn was cancelled" and "I was cancelled" as one event, so the actor swallowed
    its own cancellation and sat in state `cancelling` forever; `suppress(CancelledError)`
    in the archive loop turned a ctrl-c into a fifteen-minute sleep that `aclose()` waited
    out; and `asyncio.wait` in delegation left a subagent running with a git worktree
    nobody would remove. `await task` *does* cancel the awaited task -- that part is
    automatic -- but `asyncio.wait` does not, and neither does a suppressed error. Tell
    the two apart by the cancel token, never by `task.done()`.
14. **The tail is what survives truncation.** `get_messages` returns the newest rows,
    oldest-first. It returned the *oldest* thousand, so past ~500 iterations a session
    was fed the same ancient prefix forever and never saw the question it was answering.
    One live session reached 5,323 messages with 4,323 of them invisible.
15. **Per-iteration work is measured before it is added.** Summarisation fired every
    iteration on a guard that could never be true; schemas were rebuilt from Pydantic
    2-4 times an iteration; `/tokenize` was re-asked forever on servers that do not have
    it. All three were invisible because none of them was wrong, only wasteful.
16. **Loop hygiene advises; it never vetoes.** A repeated call earns an escalating
    reminder injected as a stored message, and the model decides. Stopping the turn to
    ask blocks an autonomous run on a human answer, and fires on the commonest correct
    workflow — edit, re-check, edit, re-check — where the command repeats by necessity.
    Bookkeeping tools are *transparent* to the chain rather than resetting it, so `todo`
    between two identical searches cannot launder a loop.
17. **Permission asks are serialised** by a lock in `PermissionManager`. Four subagents
    racing on one modal means the user sees the last dialog and answers it for all of
    them, and "allow for this session" never takes effect for the losers.
18. **Shell-risk findings are harness-owned static labels.** `shell_risk.classify`
    returns kinds from a closed enum, never command text: the ask dialog and the audit
    render them, so a finding that carried attacker text would be a channel from the
    model's tool call into the user's approval prompt. A test proves it.
19. **Child processes get the allowlist, never `os.environ`.** `ramp.util.env.child_env`
    at every model-facing spawn; harness-owned spawns (git, ripgrep) keep the full
    environment on purpose because their argv is ramp's.
20. **Secrets files are never read or written by a tool, in any mode**, and the shell
    classifier honours the same registry (`ramp/permission/protected.py`), so
    `read_file .env` and `cat .env` give one answer. Rules cannot lift it; only
    `permission.unprotect` can.
21. **A project `.ramp.yaml` may only lower the permission mode**, may never set a
    `WEAKENING_KEYS` entry (unprotect, accept_findings, env_passthrough, redaction off,
    web.consent: allow)
    even when trusted, and its executable keys -- hooks, skill paths, providers,
    archive, web URL, OTLP endpoint, plan notes, profile -- load only once the
    directory is trusted (`ramp/config/trust.py`, `waive trust`). Cloning a hostile repo
    must not be code execution before the model runs. The weakening keys were once
    neither gated nor clamped, and an untrusted clone could make `.env` readable.
