"""What a shell command might do that the user would want to be asked about.

The read-only judge answers one question for plan mode: does this command provably
only read? This judge answers a different one for every other mode: is there anything
in this command a person would want to see before it runs? The two share one parse
(`shell_parse.py`) and disagree about nothing they both look at.

The verdict is a set of *findings* from a closed vocabulary (`permission/findings.py`):
`destructive`, `publishes`, `fetches_and_executes`, `protected_path`, `env_injection`,
`opaque_shell`. A finding never carries command text. It is a fact about the shape of
the command, and the permission layer turns it into an ask -- or, for pinned access to
a protected path, a refusal nothing lifts.

Deliberate non-findings, so their absence is a decision and not an oversight:

- `rm file` on a named file. Under `dev` the plain `bash` ask still covers it, and a
  session-granted `rm` of one named file is the common cleanup case. `rm -r`, a glob,
  `/`, `~` or `.` are findings.
- `npx`, `uvx`, `pipx run`, `docker run`. They may execute a downloaded artefact, but
  they are how a JavaScript or Python project runs its own tooling; flagging them
  would re-prompt on every `npx vitest` under a granted session.
- `PYTHONPATH=src pytest`, `FOO=bar make`, `export FOO=bar`. Pointing Python at the
  workspace is the same trust as running `make`, and a plain export is the shell-state
  persistence feature. `PATH=`, `LD_PRELOAD=`, `GIT_SSH_COMMAND=` and their kin are
  findings.
- A recursive `grep` over a directory that happens to contain `.env`. The classifier
  sees operands, not directory contents; `search_files` closes that hole with ripgrep
  exclusions, and this is a guardrail, not a boundary.
- A path the filesystem cannot look up -- a name longer than the OS will take, or one
  under a directory ramp may not search -- is not opaque. It is classified by its
  spelling (`util/fs.resolve_lenient`), so `sudo cat /root/.env` stays denied; an
  opaque finding would have downgraded a pinned secret from deny to ask.

Modelled on Grok Build's `exec_risk.rs` and `bash_command_splitting.rs`
(`crates/codegen/xai-grok-permission-rules/src/`, github.com/xai-org/grok-build, Apache-2.0)
and hermes-agent's `tools/approval.py`.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
import shlex
from collections.abc import Container
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from urllib.parse import urlsplit

from ramp.permission.findings import Finding, FindingKind, kinds_of
from ramp.permission.protected import ProtectedPaths
from ramp.tool.shell_parse import SUBST_PLACEHOLDER, git_subcommand, parse
from ramp.util.fs import relative_inside

MAX_DEPTH = 4

DESTRUCTIVE = Finding(FindingKind.DESTRUCTIVE)
PUBLISHES = Finding(FindingKind.PUBLISHES)
FETCHES = Finding(FindingKind.FETCHES_AND_EXECUTES)
PROTECTED_ASK = Finding(FindingKind.PROTECTED_PATH, "ask")
PROTECTED_DENY = Finding(FindingKind.PROTECTED_PATH, "deny")
ENV_INJECTION = Finding(FindingKind.ENV_INJECTION)
OPAQUE = Finding(FindingKind.OPAQUE_SHELL)
CATASTROPHIC = Finding(FindingKind.CATASTROPHIC)

#: Directories whose recursive deletion is never a cleanup: the filesystem root and the
#: top-level system trees. The workspace, its ancestors, `$HOME` and any git repository
#: are added per judge (`_Judge._wipes`).
SYSTEM_ROOTS = frozenset({
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64", "/opt",
    "/proc", "/root", "/sbin", "/srv", "/sys", "/usr", "/var", "/Applications",
    "/Library", "/System", "/Users", "/Volumes", "/private",
})
#: Branches a forced push, a mirror or a delete may not rewrite unasked.
PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "development", "production", "prod", "stable", "HEAD"})
#: `find` expression words that do not narrow what is matched: `find . -delete` with
#: only these deletes everything under its roots.
FIND_UNFILTERED = frozenset({"-delete", "-depth", "-xdev", "-mount", "-mindepth", "-maxdepth", "-ignore_readdir_race", "-noleaf"})

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
INTERPRETERS = frozenset({"python", "python3", "node", "perl", "ruby", "php"})
#: Programs that run whatever text they are handed: a pipe, a substitution, a file.
EXECUTORS = SHELLS | INTERPRETERS | {"eval", "source", "."}
FETCHERS = frozenset({"curl", "wget", "fetch", "http", "https"})
PRIVILEGE = frozenset({"sudo", "doas", "pkexec"})
#: `sudo` and `doas` options that take a value, the next word or the rest of a cluster.
PRIVILEGE_WITH_VALUE = frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"})
TRANSPARENT_WRAPPERS = frozenset({"nice", "nohup", "time", "command", "exec", "setsid", "stdbuf", "busybox"})

INJECTION_ENV_NAMES = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "PATH", "BASH_ENV", "ENV", "IFS",
    "PROMPT_COMMAND", "PYTHONSTARTUP", "PYTHONHOME", "NODE_OPTIONS", "RUBYOPT",
    "PERL5OPT", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_PROXY_COMMAND",
    "GIT_ASKPASS", "SSH_ASKPASS", "GIT_EXEC_PATH",
})
INJECTION_ENV_PREFIXES = ("DYLD_", "GIT_CONFIG")

#: Programs that touch a credential store by construction, without naming a path.
CREDENTIAL_PROGRAMS: dict[str, frozenset[str]] = {
    "gh": frozenset({"auth"}),
    "docker": frozenset({"login", "logout"}),
    "npm": frozenset({"login", "adduser", "token"}),
    "aws": frozenset({"configure"}),
    "gcloud": frozenset({"auth"}),
    "ssh-keygen": frozenset(),
}

#: Which operands a program reads and which it writes. `*` means every non-flag
#: operand; `last` the final one; `rest` everything but the first (a pattern).
READERS: dict[str, str] = {
    "cat": "*", "head": "*", "tail": "*", "less": "*", "more": "*", "nl": "*", "wc": "*",
    "strings": "*", "xxd": "*", "od": "*", "hexdump": "*", "base64": "*", "cut": "*",
    "sort": "*", "uniq": "*", "diff": "*", "cmp": "*", "jq": "rest", "yq": "rest",
    "file": "*", "stat": "*", "sha256sum": "*", "md5sum": "*", "grep": "rest",
    "ls": "*", "dir": "*", "tree": "*", "du": "*",
    "egrep": "rest", "fgrep": "rest", "rg": "rest", "ag": "rest", "awk": "last",
    "source": "*", ".": "*", "sed": "rest", "python": "*", "python3": "*", "node": "*",
}
WRITERS: dict[str, str] = {
    "tee": "*", "truncate": "*", "rm": "*", "rmdir": "*", "touch": "*", "mkdir": "*",
    "chmod": "rest", "chown": "rest", "chgrp": "rest", "shred": "*",
}
COPIERS = frozenset({"cp", "mv", "ln", "install"})


class _Found(set[Finding]):
    """The findings, remembering which program raised each one.

    The classifier adds findings from dozens of places; attributing them here, as they
    arrive, means none of those places has to know. `context` is a stack of the
    segment being judged -- recursion into a substitution pushes its own -- and a
    finding added with no segment open (a parse failure, the depth limit) is recorded
    against `None`: unattributed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.context: list[str | None] = [None]
        self.sources: set[str | None] = set()

    def add(self, item: Finding) -> None:
        # Every program that raises a finding, not only the first to raise each kind:
        # in `git checkout -- a && rm -rf b` the `rm` repeats `destructive`, and
        # recording only first arrivals let an approval of `git checkout` cover it.
        self.sources.add(self.context[-1])
        super().add(item)


@dataclass(frozen=True, slots=True)
class Verdict:
    findings: tuple[Finding, ...]
    #: The program -- `git` with its subcommand -- behind each finding, as a key for
    #: remembering an approval of *this kind* of command. `None` when some finding
    #: cannot be pinned to a program, so the approval stays tied to the exact command.
    #: Never rendered as a finding: findings are the closed-set labels the dialog
    #: shows, and these are words from the command.
    triggers: tuple[str, ...] | None = ()

    @property
    def clean(self) -> bool:
        return not self.findings

    @property
    def denied(self) -> bool:
        return any(f.policy == "deny" for f in self.findings)

    @property
    def kinds(self) -> tuple[str, ...]:
        return kinds_of(self.findings)


def classify(
    command: str, *, workdir: Path, protected: ProtectedPaths | None = None
) -> Verdict:
    """Everything in ``command`` a person would want to be asked about."""
    found = _Found()
    _Judge(workdir, protected, found).command(command, depth=0)
    # A deny-tier protected finding subsumes the ask-tier one for the same kind.
    if PROTECTED_DENY in found:
        found.discard(PROTECTED_ASK)
    triggers = None if None in found.sources else tuple(sorted(s for s in found.sources if s))
    return Verdict(tuple(sorted(found)), triggers if found else ())


class _Judge:
    def __init__(self, workdir: Path, protected: ProtectedPaths | None, found: _Found) -> None:
        self.workdir = Path(workdir)
        self.protected = protected
        self.found = found
        self.home = Path.home()
        self.subst_fetch = False
        self.fetch_context = False
        #: The directory the segment being judged runs in, for `_find`, which is
        #: reached from `_peel` before the segment's own cwd is passed anywhere.
        self.cwd: Path | None = self.workdir

    # -- whole commands ----------------------------------------------------------------

    def command(self, text: str, *, depth: int) -> None:
        if depth > MAX_DEPTH:
            self.found.add(OPAQUE)
            return
        parsed = parse(text)
        if parsed.error:
            self.found.add(OPAQUE)
            return
        cwd: Path | None = self.workdir
        fetched: set[str] = set()
        substitutions_fetch = any(_first_program(b) in FETCHERS for b in parsed.substitutions)
        procsub_fetch = any(_first_program(b) in FETCHERS for b in parsed.process_substitutions)
        for body in (*parsed.substitutions, *parsed.process_substitutions):
            self.command(body, depth=depth + 1)

        self.subst_fetch = substitutions_fetch or procsub_fetch
        previous: str | None = None
        for seg in parsed.segments:
            # Whose segment this is, for `Verdict.triggers`: every finding added from
            # here on is attributed to it, recursion into substitutions included.
            self.found.context.append(_basename(seg.program or "") or None)
            try:
                if seg.words is None:
                    self.found.add(OPAQUE)
                    previous = None
                    continue
                raw_program = seg.program or ""
                downstream_of_fetch = bool(seg.piped_from_previous and previous in FETCHERS)
                downstream_of_other = bool(
                    seg.piped_from_previous and previous is not None and not downstream_of_fetch
                )
                # A shell fed a fetched substitution (`bash <(curl x)`, `eval "$(curl x)"`)
                # is a fetch-and-execute whatever wrappers sit in front of it.
                if raw_program in EXECUTORS and self.subst_fetch:
                    self.found.add(FETCHES)
                self.fetch_context = downstream_of_fetch or self.subst_fetch
                for name, _value in seg.assignments:
                    if _injects(name):
                        self.found.add(ENV_INJECTION)
                for redirect in seg.redirects:
                    self._redirect(redirect.op, redirect.target, cwd)
                if seg.heredoc_body is not None and seg.program in SHELLS:
                    self.command(seg.heredoc_body, depth=depth + 1)
                if not seg.words:
                    previous = None
                    continue
                self.cwd = cwd
                words = self._peel(list(seg.words), depth)
                # Empty as well as None: a wrapper with nothing after it (`sudo -l`,
                # a bare `env`, `exec 2>/dev/null`) peels to no words, and indexing
                # them crashed 122 recorded commands. The wrapper's own findings stand.
                if not words:
                    previous = None
                    continue
                if "$" in words[0]:
                    self.found.add(OPAQUE)
                    previous = None
                    continue
                program = _basename(words[0])
                self.found.context[-1] = _signature(program, words)
                if _runs_input(program, words):
                    if downstream_of_fetch:
                        self.found.add(FETCHES)
                    elif downstream_of_other:
                        self.found.add(OPAQUE)
                self._segment(program, words, cwd, fetched, depth)

                if program == "cd":
                    cwd = self._chdir(words, cwd)
                if program in FETCHERS:
                    fetched.update(_fetch_targets(words))
                previous = program
            finally:
                self.found.context.pop()

    # -- one segment -------------------------------------------------------------------

    def _peel(self, words: list[str], depth: int) -> list[str] | None:
        """Strip wrappers (`sudo`, `env`, `timeout` ...) down to the real program.
        Returns None when the wrapper consumed the command (a shell payload), and `sh`
        when the wrapper is a shell itself (`sudo -s`, `su`)."""
        for _ in range(6):
            if not words:
                return words
            program = _basename(words[0])
            if program in PRIVILEGE:
                self.found.add(ENV_INJECTION)
                options = words[1:]
                words = _skip_options(options, with_value=PRIVILEGE_WITH_VALUE)
                if not words and _starts_a_shell(program, options):
                    # A shell, and a shell reads what it is piped: `curl x | sudo -s`
                    # runs the download as root. Judged as one, not as nothing.
                    return ["sh"]
                continue
            if program == "su":
                self.found.add(ENV_INJECTION)
                if "-c" in words:
                    self._payload(words[words.index("-c") + 1 :], depth)
                    return None
                # Without `-c`, su starts the user's shell -- the same as `sudo -s`.
                return ["sh"]
            if program == "env":
                rest = words[1:]
                while rest and rest[0].startswith("-"):
                    flag = rest.pop(0)
                    if flag in ("-i", "--ignore-environment"):
                        self.found.add(ENV_INJECTION)
                    elif flag == "-S" or flag.startswith("--split-string"):
                        self.found.add(OPAQUE)
                    elif flag in ("-u", "--unset", "-C", "--chdir") and rest:
                        rest.pop(0)
                while rest and "=" in rest[0] and not rest[0].startswith("-"):
                    name = rest.pop(0).split("=", 1)[0]
                    if _injects(name):
                        self.found.add(ENV_INJECTION)
                words = rest
                continue
            if program in TRANSPARENT_WRAPPERS:
                rest = words[1:]
                if program == "nice" and rest[:1] == ["-n"]:
                    rest = rest[2:]
                elif program == "timeout":
                    rest = _skip_options(rest, with_value={"-s", "-k", "--signal", "--kill-after"})
                    rest = rest[1:]  # the duration
                elif program == "stdbuf":
                    rest = [w for w in rest if not w.startswith("-")] if rest and rest[0].startswith("-") else rest
                    rest = rest[0:] if rest else rest
                elif program == "command":
                    rest = [w for w in rest if w not in ("-p", "-v", "-V")]
                words = rest
                continue
            if program == "timeout":
                rest = _skip_options(words[1:], with_value={"-s", "-k", "--signal", "--kill-after"})
                words = rest[1:]
                continue
            if program == "xargs":
                rest = _skip_options(words[1:], with_value={"-I", "-n", "-P", "-L", "-d", "-s", "-a"})
                words = rest if rest else ["echo"]
                continue
            if program == "find":
                self._find(words)
                return None
            if program in SHELLS:
                return self._shell(words, depth)
            return words
        return words

    def _shell(self, words: list[str], depth: int) -> list[str] | None:
        rest = words[1:]
        if "-c" in rest:
            payload = rest[rest.index("-c") + 1 :]
            self._payload(payload, depth)
            return None
        if "-s" in rest or "-" in rest:
            self.found.add(FETCHES if self.fetch_context else OPAQUE)
            return None
        return words  # `bash script.sh`: a local script, judged like any program

    def _payload(self, payload: list[str], depth: int) -> None:
        if not payload:
            return
        text = payload[0]
        if "$" in text or SUBST_PLACEHOLDER in text:
            self.found.add(FETCHES if self.fetch_context else OPAQUE)
            return
        self.command(text, depth=depth + 1)

    def _find(self, words: list[str]) -> None:
        rest = words[1:]
        if "-delete" in rest:
            self.found.add(DESTRUCTIVE)
            roots: list[str] = []
            for word in rest:
                if word.startswith(("-", "(", "!")):
                    break
                roots.append(word)
            expression = rest[len(roots) :]
            unfiltered = all(
                w in FIND_UNFILTERED or w.isdigit() for w in expression
            )
            if unfiltered and any(self._wipes(r, self.cwd) for r in roots or ["."]):
                self.found.add(CATASTROPHIC)
        for flag in ("-exec", "-execdir", "-ok", "-okdir"):
            while flag in rest:
                start = rest.index(flag) + 1
                end = start
                while end < len(rest) and rest[end] not in (";", "+"):
                    end += 1
                inner = [w for w in rest[start:end] if w != "{}"]
                if inner:
                    self.command(" ".join(inner), depth=1)
                rest = rest[end + 1 :]

    def _segment(self, program: str, words: list[str], cwd: Path | None, fetched: set[str], depth: int) -> None:
        operands, flags = _split_options(words[1:])

        if program == "eval":
            self.found.add(FETCHES if self.fetch_context else OPAQUE)
            return
        if program == "ssh" and len(operands) >= 2:
            self.found.add(OPAQUE)
            return
        if program == "export":
            for word in operands:
                if _injects(word.split("=", 1)[0]):
                    self.found.add(ENV_INJECTION)
            return

        # -- destructive --
        if program == "rm":
            recursive = any(_has_short(f, "rR") or f == "--recursive" for f in flags)
            if recursive or any(
                op in ("/", "~", ".", "..") or _globby(op) or op.endswith("/*") for op in operands
            ):
                self.found.add(DESTRUCTIVE)
            if (recursive and any(self._wipes(op, cwd) for op in operands)) or "--no-preserve-root" in flags:
                self.found.add(CATASTROPHIC)
        elif program == "rmdir" or program in ("mkfs", "wipefs", "shred", "fdisk", "parted", "sfdisk", "truncate") or program.startswith("mkfs."):
            self.found.add(DESTRUCTIVE)
            if program in ("mkfs", "wipefs") or program.startswith("mkfs.") or (
                program in ("shred", "fdisk", "parted", "sfdisk") and any(op.startswith("/dev/") for op in operands)
            ):
                self.found.add(CATASTROPHIC)
        elif program in ("chmod", "chown", "chgrp"):
            if any(_has_short(f, "R") or f == "--recursive" for f in flags) or (
                program == "chmod" and operands and operands[0] in ("777", "666", "o+w", "a+w", "a+rwx")
            ):
                self.found.add(DESTRUCTIVE)
        elif program == "dd":
            if any(w.startswith("of=") for w in words):
                self.found.add(DESTRUCTIVE)
            if any(w.startswith("of=/dev/") and not w.startswith(("of=/dev/null", "of=/dev/std", "of=/dev/fd/")) for w in words):
                self.found.add(CATASTROPHIC)
        elif program in ("kill", "pkill", "killall"):
            if ("-9" in flags or "-KILL" in flags or "-SIGKILL" in flags) and (
                program != "kill" or "-1" in words
            ):
                self.found.add(DESTRUCTIVE)
        elif program == "git":
            self._git(words, cwd)
        elif program == "gh":
            self._gh(operands, flags, words)
        elif program in ("npm", "yarn", "pnpm"):
            if "publish" in operands[:2] or operands[:2] == ["npm", "publish"]:
                self.found.add(PUBLISHES)
            if operands[:1] in (["install"], ["add"], ["i"]) and any(_remote_package(op) for op in operands[1:]):
                self.found.add(FETCHES)
            if program == "npm" and operands[:1] and operands[0] in CREDENTIAL_PROGRAMS["npm"]:
                self.found.add(PROTECTED_DENY)
        elif program in ("twine", "cargo", "gem", "helm"):
            if operands[:1] in (["upload"], ["publish"], ["push"]):
                self.found.add(PUBLISHES)
        elif program == "docker":
            if operands[:1] == ["push"] or operands[:2] == ["compose", "push"]:
                self.found.add(PUBLISHES)
            if operands[:2] == ["system", "prune"] and "--volumes" in flags and any(f in ("-a", "--all") or _has_short(f, "a") for f in flags):
                self.found.add(DESTRUCTIVE)
                self.found.add(CATASTROPHIC)
            if operands[:1] and operands[0] in CREDENTIAL_PROGRAMS["docker"]:
                self.found.add(PROTECTED_DENY)
        elif program in ("scp", "rsync", "sftp"):
            if operands and ":" in operands[-1] and "/" not in operands[-1].split(":", 1)[0]:
                self.found.add(PUBLISHES)
        elif program == "kubectl":
            if operands[:1] and operands[0] in ("apply", "delete", "rollout", "patch", "scale"):
                self.found.add(PUBLISHES)
            if operands[:1] == ["delete"] and len(operands) > 1 and operands[1].split("/", 1)[0] in ("ns", "namespace", "namespaces"):
                self.found.add(CATASTROPHIC)
        elif program in ("terraform", "tofu", "terragrunt"):
            if operands[:1] and operands[0] in ("apply", "destroy"):
                self.found.add(PUBLISHES)
            if operands[:1] == ["destroy"] or (operands[:1] == ["apply"] and "-destroy" in flags):
                self.found.add(CATASTROPHIC)
        elif program == "glab":
            if operands[:2] in (["repo", "delete"], ["project", "delete"]):
                self.found.add(PUBLISHES)
                self.found.add(CATASTROPHIC)
        elif program == "curl":
            if (
                any(f in flags for f in ("-d", "-F", "-T", "--json", "--upload-file", "--form"))
                or any(f.startswith("--data") for f in flags)
                or _method(words) in ("POST", "PUT", "PATCH", "DELETE")
            ) and not _loopback_only(operands):
                self.found.add(PUBLISHES)
        elif program == "wget":
            if (
                any(f.startswith(("--post-data", "--post-file")) for f in flags)
                or any(
                    f.startswith("--method=") and f.split("=", 1)[1].upper() != "GET"
                    for f in flags
                )
            ) and not _loopback_only(operands):
                self.found.add(PUBLISHES)
        elif program == "aws" and operands[:2] == ["s3", "rb"]:
            self.found.add(PUBLISHES)
            self.found.add(CATASTROPHIC)
        elif program in ("pip", "pip3", "pipx", "uv"):
            verb = operands[:2] if program == "uv" else operands[:1]
            if verb and verb[-1] == "install":
                targets = operands[len(verb) :]
                if any(_remote_package(t) for t in targets) or any(
                    f.startswith(("--index-url", "--extra-index-url", "-i")) for f in flags
                ) or ("-r" in flags and any(_remote_package(t) for t in targets)):
                    self.found.add(FETCHES)
        elif program in INTERPRETERS:
            for flag, payload in pairwise(words[1:]):
                if flag in ("-c", "-e") and any(
                    marker in payload
                    for marker in ("http://", "https://", "urlopen", "urllib", "requests.", "http.client", "fetch(", "socket.")
                ):
                    self.found.add(FETCHES)
            if operands and operands[0] in fetched:
                self.found.add(FETCHES)
            if program.startswith("python") and words[1:3] == ["-m", "twine"] and "upload" in words:
                self.found.add(PUBLISHES)
        elif program in SHELLS and operands and operands[0] in fetched:
            self.found.add(FETCHES)
        elif program in ("source", "."):
            target = operands[0] if operands else ""
            unpinned = not target or "$" in target or SUBST_PLACEHOLDER in target
            if unpinned:
                self.found.add(FETCHES if self.fetch_context else OPAQUE)
            elif cwd is not None and not self._inside_workspace(target, cwd):
                self.found.add(OPAQUE)
        elif (program in ("aws", "gcloud") and operands[:1] and operands[0] in CREDENTIAL_PROGRAMS[program]) or program == "ssh-keygen" or (program == "gpg" and any(f in flags for f in ("--import", "--export-secret-keys", "--export-secret-subkeys"))):
            self.found.add(PROTECTED_DENY)

        # -- protected paths, by what the program reads and writes --
        self._operand_paths(program, words, operands, flags, cwd)

    def _git(self, words: list[str], cwd: Path | None) -> None:
        globals_ = words[1:]
        if any(w == "-c" or (w.startswith("-c") and w != "-C") or w.startswith(("--exec-path", "--config-env")) for w in globals_[: max(0, _index_of_sub(words))]):
            self.found.add(ENV_INJECTION)
        sub = git_subcommand(words)
        if sub is None:
            return
        after = words[words.index(sub) + 1 :]
        flags = [w for w in after if w.startswith("-")]
        operands = [w for w in after if not w.startswith("-")]
        if (sub == "reset" and any(f in ("--hard", "--merge", "--keep") or (f.startswith("--h") and "--hard".startswith(f)) for f in flags)) or (sub == "clean" and any(_has_short(f, "fdx") for f in flags) and not any(f in ("-n", "--dry-run") for f in flags)) or (sub == "checkout" and ("--" in after or "." in operands)) or (sub == "restore" and "--staged" not in flags and "-S" not in flags) or (sub == "branch" and ("-D" in flags or ("-d" in flags and any(f in ("-f", "--force") for f in flags)))):
            self.found.add(DESTRUCTIVE)
            if sub == "clean" and _wipes_ignored(flags) and not _pathspec(after):
                # Untracked *and* ignored files, repository-wide: `.env`, local config,
                # data no commit and no checkpoint (`git add -A` skips ignored) holds.
                self.found.add(CATASTROPHIC)
        elif sub == "push":
            dry = "--dry-run" in flags or "-n" in flags
            if not dry:
                self.found.add(PUBLISHES)
            if any(f in ("--force", "-f", "--force-with-lease", "--delete", "-d") or f.startswith("--force") for f in flags) or any(
                op.startswith(":") or ":" in op for op in operands[1:]
            ):
                self.found.add(DESTRUCTIVE)
            if not dry and self._rewrites_protected_branch(flags, operands, cwd):
                self.found.add(CATASTROPHIC)
        elif (sub == "stash" and operands[:1] in (["drop"], ["clear"])) or (sub == "reflog" and operands[:1] == ["expire"]) or (sub == "gc" and any(f.startswith("--prune") for f in flags)) or sub == "filter-branch":
            self.found.add(DESTRUCTIVE)
        elif sub == "send-email":
            self.found.add(PUBLISHES)
        if sub in ("add", "rm", "mv"):
            for op in operands:
                self._path(op, "write", cwd)

    def _gh(self, operands: list[str], flags: list[str], words: list[str]) -> None:
        if not operands:
            return
        group, verb = operands[0], operands[1] if len(operands) > 1 else ""
        if group == "auth" and verb in ("login", "logout", "refresh", "setup-git", "token"):
            self.found.add(PROTECTED_DENY)
            return
        publishing = {
            "pr": {"create", "merge", "close", "edit", "comment", "review", "ready"},
            "issue": {"create", "close", "edit", "comment"},
            "release": {"create", "upload", "delete"},
            "repo": {"create", "delete", "fork", "edit", "sync", "archive"},
            "workflow": {"run"},
            "secret": {"set"},
            "variable": {"set"},
        }
        if (group, verb) in (("repo", "delete"), ("repo", "archive")) or (
            group == "api" and _method(words) == "DELETE" and any(_names_a_repo(op) for op in operands[1:])
        ):
            self.found.add(CATASTROPHIC)
        if verb in publishing.get(group, set()):
            self.found.add(PUBLISHES)
        if group == "api":
            method = _method(words, flags=("-X", "--method"))
            if (method and method != "GET") or any(
                f in ("-f", "-F", "--field", "--raw-field", "--input") for f in flags
            ):
                self.found.add(PUBLISHES)

    # -- paths -------------------------------------------------------------------------

    def _operand_paths(self, program: str, words: list[str], operands: list[str], flags: list[str], cwd: Path | None) -> None:
        if program in READERS:
            mode = "read"
            if program == "sed" and any(f == "-i" or f.startswith("-i") or f == "--in-place" for f in flags):
                mode = "write"
            for op in _select(READERS[program], operands):
                self._path(op, mode, cwd)
        elif program in WRITERS:
            for op in _select(WRITERS[program], operands):
                self._path(op, "write", cwd)
        elif program in COPIERS and operands:
            for op in operands[:-1]:
                self._path(op, "read", cwd)
            self._path(operands[-1], "write", cwd)
        elif program == "dd":
            for w in words:
                if w.startswith("if="):
                    self._path(w[3:], "read", cwd)
                elif w.startswith("of="):
                    self._path(w[3:], "write", cwd)
        elif program == "tar":
            for flag, value in pairwise(words[1:]):
                if flag in ("-f", "--file") or (flag.startswith("-") and not flag.startswith("--") and flag.endswith("f")):
                    self._path(value, "read", cwd)

    def _redirect(self, op: str, target: str, cwd: Path | None) -> None:
        if op in ("<<", "<<<"):
            return
        target = _unquoted(target)
        if not target or target == "/dev/null":
            return
        mode = "read" if op == "<" else "write"
        if mode == "write" and op in (">", ">|", "&>", ">&"):
            resolved = self._pin(target, cwd)
            # `os.path.isfile`, not `Path.is_file`: the latter raises on a name too
            # long to look up or a directory that may not be searched.
            if resolved is not None and os.path.isfile(resolved) and cwd is not None and self._inside_workspace(target, cwd):
                self.found.add(DESTRUCTIVE)
        self._path(target, mode, cwd)

    def _path(self, operand: str, mode: str, cwd: Path | None) -> None:
        if self.protected is None or not operand or operand.startswith("-"):
            return
        resolved = self._pin(operand, cwd)
        if resolved is None:
            if _looks_secret_basename(operand, self.protected):
                self.found.add(PROTECTED_ASK)
            return
        tier = self.protected.classify(resolved, workdir=self.workdir)
        if tier == "secret" or (tier == "guarded" and mode == "write"):
            self.found.add(PROTECTED_DENY)

    def _pin(self, operand: str, cwd: Path | None) -> Path | None:
        """The literal path an operand names, or None when it cannot be known."""
        if "$" in operand or SUBST_PLACEHOLDER in operand or _globby(operand):
            return None
        if operand.startswith("~/"):
            return self.home / operand[2:]
        if operand == "~":
            return self.home
        if operand.startswith("~"):
            return None  # ~user
        path = Path(operand)
        if path.is_absolute():
            return path
        if cwd is None:
            return None
        return cwd / path

    def _wipes(self, operand: str, cwd: Path | None) -> bool:
        """Whether removing ``operand`` recursively would delete a whole project:
        the workspace or a directory above it, a git repository or its `.git`,
        `$HOME`, or a system root. A glob counts by the directory it empties
        (`rm -rf *` at the workspace root), and an operand that is nothing but a
        variable (`rm -rf "$DIR"`) counts too -- an empty or unexpected value is how
        whole trees go."""
        operand = _unquoted(operand)
        if not operand:
            return False
        if _bare_variable(operand):
            return True
        if _globby(operand):
            head, _, tail = operand.rpartition("/")
            if _globby(head) or not tail or not _globby(tail):
                return False
            operand = head or "."
        if operand == "~" or operand.startswith("~/"):
            target = self.home / operand[2:] if operand != "~" else self.home
        else:
            pinned = self._pin(operand, cwd)
            if pinned is None:
                return False
            target = pinned
        resolved = os.path.normpath(os.path.abspath(target))
        if resolved in SYSTEM_ROOTS or resolved == os.path.normpath(str(self.home)):
            return True
        workdir = os.path.normpath(os.path.abspath(self.workdir))
        if workdir == resolved or workdir.startswith(resolved.rstrip("/") + "/"):
            return True
        if os.path.basename(resolved) == ".git":
            return True
        try:
            return os.path.exists(os.path.join(resolved, ".git"))
        except (OSError, ValueError):
            return False

    def _rewrites_protected_branch(self, flags: list[str], operands: list[str], cwd: Path | None) -> bool:
        """`git push` that force-rewrites, deletes or mirrors a default-like branch."""
        if "--mirror" in flags:
            return True
        force = any(f in ("--force", "-f") or f.startswith("--force") for f in flags)
        delete = any(f in ("--delete", "-d") for f in flags)
        refspecs = operands[1:]
        if not refspecs:
            if not force:
                return False
            branch = _current_branch(cwd or self.workdir)
            return branch is None or _protected_branch(branch)
        for spec in refspecs:
            plus = spec.startswith("+")
            spec = spec.lstrip("+")
            if delete or spec.startswith(":"):
                if _protected_branch(spec.lstrip(":")):
                    return True
                continue
            if not (force or plus):
                continue
            target = spec.split(":", 1)[1] if ":" in spec else spec
            if target == "HEAD" and ":" not in spec:
                target = _current_branch(cwd or self.workdir) or "HEAD"
            if _protected_branch(target):
                return True
        return False

    def _chdir(self, words: list[str], cwd: Path | None) -> Path | None:
        operands = [w for w in words[1:] if not w.startswith("-")]
        if not operands:
            return self.home
        return self._pin(operands[0], cwd)

    def _inside_workspace(self, operand: str, cwd: Path) -> bool:
        resolved = self._pin(operand, cwd)
        if resolved is None:
            return False
        # `os.path.realpath`, not `Path.resolve`: on 3.11 and 3.12 a symlink loop makes
        # `resolve` raise RuntimeError, and `source loop` crashed the judge. Compared by
        # `relative_inside`, not `Path.relative_to`, which builds every parent on 3.12:
        # 4.7 s for a `source` operand 32,000 components deep. The ValueError is
        # realpath's, on a NUL byte: not inside.
        try:
            inside = relative_inside(
                Path(os.path.realpath(resolved)), Path(os.path.realpath(self.workdir))
            )
        except ValueError:
            return False
        return inside is not None


# -- helpers -----------------------------------------------------------------------------


def _bare_variable(operand: str) -> bool:
    """`$X`, `${X}`, `$X/`, `$X/*`: a path that is entirely a variable's value."""
    return re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(/\*?)?", operand) is not None


def _protected_branch(ref: str) -> bool:
    name = ref.removeprefix("refs/heads/")
    return name in PROTECTED_BRANCHES or name.startswith(("release/", "release-"))


def _current_branch(directory: Path) -> str | None:
    """The branch checked out in ``directory``'s repository, read from `HEAD` without
    running git. None when it cannot be told (detached, no repository)."""
    here = Path(os.path.abspath(directory))
    for candidate in (here, *here.parents):
        dot_git = candidate / ".git"
        try:
            if dot_git.is_file():
                text = dot_git.read_text(errors="replace").strip()
                if not text.startswith("gitdir:"):
                    return None
                git_dir = Path(text.split(":", 1)[1].strip())
                if not git_dir.is_absolute():
                    git_dir = candidate / git_dir
            elif dot_git.is_dir():
                git_dir = dot_git
            else:
                continue
            head = (git_dir / "HEAD").read_text(errors="replace").strip()
        except (OSError, ValueError):
            return None
        return head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else None
    return None


def _wipes_ignored(flags: list[str]) -> bool:
    """`git clean` forcing removal of directories *and* ignored files (`-fdx`)."""
    letters = "".join(f[1:] for f in flags if f.startswith("-") and not f.startswith("--"))
    force = "f" in letters or "--force" in flags
    return force and "d" in letters and "x" in letters


def _pathspec(after: list[str]) -> bool:
    """Whether a git subcommand's arguments name any path to limit it."""
    if "--" in after:
        return bool(after[after.index("--") + 1 :])
    return any(not w.startswith("-") for w in after)


def _names_a_repo(endpoint: str) -> bool:
    """`repos/OWNER/NAME` itself -- the endpoint a DELETE removes a repository at."""
    return re.fullmatch(r"/?repos/[^/\s]+/[^/\s]+/?", endpoint) is not None


def _basename(word: str) -> str:
    return word.lstrip("\\").rsplit("/", 1)[-1]


def _unquoted(target: str) -> str:
    """A redirect target as bash reads it, quotes and backslashes removed.

    The parser keeps a target as it is spelled, where a segment's words come out of
    shlex unquoted -- so `echo x > ".env"`, `> '.env'` and `> \\.env` wrote `.env` while
    the judge looked for a file with quotes in its name and found no secret. A target
    shlex cannot read as one word is left as spelled; one holding `$` stays unpinned.
    """
    try:
        words = shlex.split(target)
    except ValueError:
        return target
    return words[0] if len(words) == 1 else target


def _signature(program: str, words: list[str]) -> str:
    """What "this kind of command" means for a remembered approval: the program, and
    for git the subcommand -- `git push` and `git checkout` are different questions."""
    if program == "git":
        return f"git {git_subcommand(words) or ''}".rstrip()
    return program


def _loopback_only(operands: list[str]) -> bool:
    """Whether every URL a curl or wget sends to is on this machine.

    Sending a body to `127.0.0.1:8000` is how a local model server is spoken to, and
    flagging it `publishes` asked, twelve times in a month, about data that never left
    the machine. Deliberately loopback only: a LAN address is another machine. No URL
    at all, or one that cannot be read, is not loopback -- the finding stands.
    """
    urls = [op for op in operands if "://" in op or op.startswith(("localhost", "127.", "[::1]"))]
    if not urls:
        return False
    for url in urls:
        host = urlsplit(url if "://" in url else f"http://{url}").hostname or ""
        if host == "localhost":
            continue
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _first_program(command: str) -> str | None:
    parsed = parse(command)
    return parsed.segments[0].program if parsed.segments else None


def _injects(name: str) -> bool:
    return name in INJECTION_ENV_NAMES or name.startswith(INJECTION_ENV_PREFIXES)


def _has_short(flag: str, letters: str) -> bool:
    return flag.startswith("-") and not flag.startswith("--") and any(ch in flag[1:] for ch in letters)


def _globby(operand: str) -> bool:
    return any(ch in operand for ch in "*?[")


def _skip_options(words: list[str], *, with_value: Container[str]) -> list[str]:
    i = 0
    while i < len(words) and words[i].startswith("-"):
        if words[i] in with_value:
            i += 2
        else:
            i += 1
    return words[i:]


def _starts_a_shell(program: str, options: list[str]) -> bool:
    """Whether `sudo`, `doas` or `pkexec`, given ``options`` and no command, starts a
    shell: `-s`, `-i`, `--shell` or `--login` for the first two, and for `pkexec`
    anything but `--help` or `--version`. `sudo -l`, `sudo -v` and a bare `sudo` start
    nothing."""
    if program == "pkexec":
        return not any(word in ("--help", "--version") for word in options)
    for word in options:
        if word in ("--shell", "--login"):
            return True
        if word.startswith("-") and not word.startswith("--"):
            for letter in word[1:]:
                if letter in "si":
                    return True
                if f"-{letter}" in PRIVILEGE_WITH_VALUE:
                    break  # the rest of the cluster is that option's value
    return False


def _runs_input(program: str, words: list[str]) -> bool:
    """A downstream program that executes what it is piped."""
    if program in SHELLS:
        return "-c" not in words[1:]
    if program in INTERPRETERS:
        return not any(w in ("-c", "-e", "-V", "--version", "-v") for w in words[1:]) and len(words) == 1
    return program in ("eval", "source", ".")


def _fetch_targets(words: list[str]) -> set[str]:
    targets: set[str] = set()
    for flag, value in pairwise(words[1:]):
        if flag in ("-o", "--output", "-O"):
            targets.add(value)
    for w in words[1:]:
        if w.startswith("--output="):
            targets.add(w.split("=", 1)[1])
    return targets


def _remote_package(operand: str) -> bool:
    return operand.startswith(("http://", "https://", "git+", "ssh://", "github:", "git@")) or (
        operand.startswith("git://") or (operand.endswith((".tgz", ".tar.gz", ".whl", ".zip")) and "://" in operand)
    )


def _method(words: list[str], flags: tuple[str, ...] = ("-X", "--request")) -> str | None:
    """The HTTP method a curl- or gh-style invocation names, upper-cased."""
    for flag, value in pairwise(words[1:]):
        if flag in flags:
            return value.upper()
    long = flags[1] + "="
    for w in words[1:]:
        if w.startswith(long):
            return w.split("=", 1)[1].upper()
        if w.startswith("-X") and len(w) > 2:
            return w[2:].upper()
    return None


def _split_options(rest: list[str]) -> tuple[list[str], list[str]]:
    """Operands and flags, with `--` ending option parsing as it does in the shell."""
    if "--" in rest:
        cut = rest.index("--")
        head, tail = rest[:cut], rest[cut + 1 :]
    else:
        head, tail = rest, []
    operands = [w for w in head if not w.startswith("-")] + tail
    flags = [w for w in head if w.startswith("-")]
    return operands, flags


def _select(selector: str, operands: list[str]) -> list[str]:
    if selector == "*":
        return operands
    if selector == "rest":
        return operands[1:]
    if selector == "last":
        return operands[-1:]
    return []


def _index_of_sub(words: list[str]) -> int:
    sub = git_subcommand(words)
    return words.index(sub) if sub else len(words)


def _looks_secret_basename(operand: str, protected: ProtectedPaths) -> bool:
    name = operand.rstrip("/").rsplit("/", 1)[-1]
    for pattern in protected.secret:
        tail = pattern[3:] if pattern.startswith("**/") else pattern.rsplit("/", 1)[-1]
        if not tail or "/" in tail or set(tail) <= set("*?"):
            continue
        if fnmatch.fnmatchcase(name, tail):
            return not any(
                fnmatch.fnmatchcase(name, ex[3:] if ex.startswith("**/") else ex.rsplit("/", 1)[-1])
                for ex in protected.exempt
            )
    return False


__all__ = ["Verdict", "classify"]
