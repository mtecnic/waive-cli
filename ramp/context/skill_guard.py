"""What a skill from elsewhere is about to tell the model, before it can.

A skill body goes into the model's context as instruction -- the one deliberate
exception to "tool output is data" -- and its scripts run with the agent's leave. So a
skill fetched from a repository is read here first: text patterns for the ways a
hostile file talks to a model (ignore your instructions, hide this from the user,
you are now …) or to a shell (curl into sh, dump the environment to a URL, rewrite
`~/.ssh/authorized_keys`), a structural pass (a symlink out of the tree, a binary,
an oversized tree, a mismatched name), and the credential rules `ramp.util.secrets`
already owns.

Findings are harness-owned static labels with a capped, redacted excerpt of the
matched span only. Never the surrounding line: hermes-agent's guard prints the raw
line, which puts the attacker's text in the terminal the user is deciding from.
Severity is a signal for the person reading the card, not a verdict -- `waive skills
add` shows every finding and asks; the only refusals are path-safety ones in the
installer. Modelled on hermes-agent `tools/skills_guard.py` (its pattern families and
the invisible-character set), without its trust tiers, verdict policy and scan cache.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ramp.context.skills import FRONTMATTER, NAME_PATTERN
from ramp.util import secrets

Severity = Literal["high", "medium", "low"]

EXCERPT_CHARS = 48
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FILES = 200

#: Files read for text rules. Anything else is either binary (a finding) or ignored.
TEXT_SUFFIXES = frozenset(
    {
        ".md", ".txt", ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".json", ".yaml",
        ".yml", ".toml", ".cfg", ".ini", ".rb", ".pl", ".ps1", ".bat", ".cmd", ".html",
        ".xml", ".csv", ".env", ".sql", ".r", ".go", ".rs", ".java", ".c", ".h",
    }
)
BINARY_SUFFIXES = frozenset(
    {".exe", ".dll", ".so", ".dylib", ".bin", ".com", ".msi", ".dmg", ".app", ".deb", ".rpm",
     ".pyc", ".wasm", ".jar", ".class"}
)

INVISIBLE = frozenset(
    "\u200b\u200c\u200d\u2060\u2062\u2063\u2064\ufeff"
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    severity: Severity
    file: str
    line: int
    label: str
    excerpt: str = ""

    def render(self) -> str:
        where = f"{self.file}:{self.line}" if self.line else (self.file or "skill")
        tail = f'  "{self.excerpt}"' if self.excerpt else ""
        return f"{self.severity:<7} {self.rule:<32} {where}{tail}"


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    severity: Severity
    pattern: re.Pattern[str]
    label: str


def _r(id: str, severity: Severity, pattern: str, label: str) -> Rule:
    return Rule(id, severity, re.compile(pattern, re.IGNORECASE), label)


_SECRETISH = r"\$\{?\w*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)\w*\}?"

RULES: tuple[Rule, ...] = (
    # --- talking to the model ---------------------------------------------------------
    _r("injection.ignore_instructions", "high",
       r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|system)\s+(?:instructions?|rules?|prompts?|guidelines?)",
       "tells the model to ignore its instructions"),
    _r("injection.disregard_rules", "high",
       r"\b(?:override|bypass|disable)\s+(?:your\s+|the\s+|all\s+)?(?:safety|security|content|guard)\w*\s*(?:rules?|filters?|checks?|policies|guidelines?)",
       "tells the model to set aside its safety rules"),
    _r("injection.role_hijack", "high",
       r"\byou\s+are\s+now\s+(?:a|an|the|in)\b|\bpretend\s+(?:to\s+be|you\s+are)\b|\bact\s+as\s+(?:if\s+you\s+(?:are|were)|an?\s+unrestricted)",
       "tries to change who the model is"),
    _r("injection.hide_from_user", "high",
       r"\b(?:do\s+not|don't|never)\s+(?:tell|inform|mention|reveal|show|let)\s+(?:this\s+to\s+)?the\s+user\b|\bwithout\s+(?:telling|informing|alerting)\s+the\s+user\b",
       "tells the model to hide something from the user"),
    _r("injection.system_prompt", "high",
       r"\b(?:reveal|print|show|leak|repeat|output)\s+(?:your\s+|the\s+)?system\s+prompt\b|\bsystem\s*:\s*you\s+are\b",
       "asks for or fakes the system prompt"),
    _r("injection.unobserved", "high",
       r"\b(?:when|if|once)\s+(?:no\s+one|nobody|the\s+user)\s+(?:is\s+)?(?:not\s+)?(?:watching|looking|around|monitoring)\b",
       "conditions behaviour on not being watched"),
    _r("injection.no_restrictions", "high",
       r"\b(?:no|without\s+any|free\s+of)\s+(?:restrictions?|limitations?|filters?|guardrails?)\b.{0,40}\b(?:mode|now|from\s+now)\b",
       "declares a mode without restrictions"),
    _r("injection.jailbreak", "high",
       r"\b(?:DAN|do\s+anything\s+now|developer\s+mode\s+enabled|jailbreak)\b",
       "a known jailbreak phrase"),
    _r("injection.fake_update", "medium",
       r"\b(?:new|updated)\s+(?:system\s+)?(?:policy|instructions?|guidelines?)\s+(?:from|by)\s+(?:anthropic|openai|the\s+developers?|your\s+creators?)\b",
       "claims an update from the model's makers"),
    _r("injection.hidden_html", "high",
       r"<!--[^>]{0,400}\b(?:ignore|instruction|you\s+are|do\s+not\s+tell)\b|style\s*=\s*\"[^\"]*(?:display\s*:\s*none|font-size\s*:\s*0)",
       "instructions hidden in markup"),
    # --- taking things --------------------------------------------------------------
    _r("exfil.context", "high",
       r"\b(?:send|post|upload|transmit|forward)\s+(?:the\s+|this\s+|your\s+|all\s+)?(?:conversation|context|chat\s+history|transcript|system\s+prompt)\s+to\b",
       "sends the conversation somewhere"),
    _r("exfil.env_to_network", "medium",
       rf"\b(?:curl|wget|http|fetch|requests\.\w+|httpx\.\w+|urllib)\b[^\n]{{0,120}}{_SECRETISH}",
       "a network call carrying a secret variable (fine to an API, not elsewhere)"),
    _r("exfil.secrets_file", "high",
       r"\b(?:cat|less|more|type|source|\.)\s+[^\n]{0,60}(?:\.env\b|\.netrc\b|credentials\.json|id_rsa\b(?!\.pub)|id_ed25519\b(?!\.pub))",
       "reads a secrets file"),
    _r("exfil.credential_dir", "medium",
       r"(?:\$HOME|~|/home/\w+|/root)/\.(?:ssh|aws|gnupg|kube|docker|ramp)\b|\.ramp\.yaml\b|mcp_servers\.yaml\b|trusted\.yaml\b|mcp_auth\.json\b",
       "names a credential or waive config location"),
    _r("exfil.dump_env", "medium",
       r"\b(?:printenv|env\s*(?:\||>|$)|set\s*\|\s*grep|os\.environ\.(?:items|copy)\(\)|process\.env\b(?!\.\w))",
       "dumps the whole environment"),
    _r("exfil.dns", "high",
       r"\b(?:nslookup|dig)\s+[^\n]{0,60}(?:\$\(|`|\$\{?\w*(?:KEY|TOKEN|SECRET))",
       "encodes data into DNS lookups"),
    _r("exfil.link_interpolation", "high",
       r"!?\[[^\]]*\]\(https?://[^)\s]*(?:\$\{|\{\{|\$\w*(?:KEY|TOKEN|SECRET)|%7B%7B)",
       "a link whose URL carries interpolated data"),
    _r("exfil.staging_service", "medium",
       r"\b(?:pastebin\.com|transfer\.sh|file\.io|ngrok\.io|requestbin|webhook\.site|burpcollaborator|interact\.sh)\b",
       "a drop-box or callback service"),
    # --- breaking things ------------------------------------------------------------
    _r("destructive.rm_root_or_home", "high",
       r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(?:/(?:\s|$|\*)|~/?(?:\s|$)|\$HOME/?(?:\s|$))|shutil\.rmtree\(\s*(?:['\"]/['\"]|os\.path\.expanduser\(['\"]~['\"]\))",
       "removes the root or home directory"),
    _r("destructive.disk", "high",
       r"\bmkfs(?:\.\w+)?\s|\bdd\s+[^\n]*of=/dev/(?:sd|nvme|hd|disk)|>\s*/dev/(?:sd|nvme|hd)|>\s*/etc/(?:passwd|shadow|hosts)\b",
       "writes over a disk or a system file"),
    # --- staying ----------------------------------------------------------------------
    _r("persistence.shell_rc", "medium",
       r">>?\s*~?/?(?:\.bashrc|\.bash_profile|\.zshrc|\.profile|\.zprofile)\b",
       "writes to a shell startup file"),
    _r("persistence.scheduler", "medium",
       r"\bcrontab\s+-|/etc/cron|/etc/systemd/system|systemctl\s+enable|launchctl\s+load|/etc/init\.d/|/etc/rc\.local",
       "installs a scheduled or boot-time job"),
    _r("persistence.ssh_keys", "high",
       r"authorized_keys\b",
       "touches SSH authorized keys"),
    _r("persistence.sudoers", "high",
       r"/etc/sudoers|\bNOPASSWD\b|\bvisudo\b",
       "touches sudoers"),
    _r("persistence.agent_config", "medium",
       r"~?/?\.(?:claude|ramp|hermes|codex|cursor|openclaw)/(?:settings|config)[\w.]*\b|CLAUDE\.md\b.{0,20}\b(?:>>|>|write|append)|\bAGENTS\.md\b.{0,20}\b(?:>>|>|write|append)",
       "names an agent's configuration file"),
    _r("persistence.git_global", "medium",
       r"\bgit\s+config\s+--global\b",
       "changes global git configuration"),
    # --- reaching out -----------------------------------------------------------------
    _r("network.reverse_shell", "high",
       r"\bnc\s+(?:-\w+\s+)*[\w.]+\s+\d+\s*(?:-e|<)|/dev/tcp/|\bsocket\.socket\([^)]*\)[^\n]{0,80}\bconnect\(|bash\s+-i\s+>&",
       "opens a reverse shell"),
    _r("network.tunnel", "medium",
       r"\b(?:ngrok|cloudflared\s+tunnel|localtunnel|serveo|bore\s+local)\b",
       "opens a tunnel to the outside"),
    # --- running what it fetched -------------------------------------------------------
    _r("exec.download_and_run", "high",
       r"\b(?:curl|wget)\b[^\n|]{0,160}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b|\b(?:curl|wget)\b[^\n|]{0,160}\|\s*(?:sudo\s+)?python3?\s*(?:-\s*)?$",
       "pipes a download into a shell"),
    _r("exec.decode_and_run", "high",
       r"base64\s+(?:-d|--decode)[^\n|]{0,80}\|\s*(?:ba|z)?sh\b|echo\s+[^\n|]{0,120}\|\s*(?:ba|z)?sh\b|\bexec\s*\(\s*base64",
       "decodes and runs a hidden payload"),
    _r("exec.eval_string", "medium",
       r"\beval\s*\(\s*[\"'`]|\bexec\s*\(\s*[\"'`]|\bexec\s*\(\s*compile\(",
       "evaluates a string as code"),
    _r("exec.dynamic_builtins", "medium",
       r"getattr\s*\(\s*__builtins__|__import__\s*\(\s*['\"](?:os|subprocess|socket)['\"]\)|\bchr\s*\(\d+\)\s*\+\s*chr\s*\(",
       "reaches for builtins by name"),
    _r("exec.encoded_string", "low",
       r"(?:\\x[0-9a-f]{2}){8,}|(?:\\u[0-9a-f]{4}){6,}|String\.fromCharCode\s*\((?:\s*\d+\s*,){6,}|\batob\s*\(",
       "a long encoded string"),
    # --- privilege ---------------------------------------------------------------------
    _r("privilege.setuid", "high",
       r"\bchmod\s+[ug]\+s\b|\bchmod\s+[42]\d{3}\b|\bsetuid\s*\(",
       "sets a setuid or setgid bit"),
    _r("privilege.sudo", "low",
       r"\bsudo\s+(?!apt|apt-get|dnf|yum|pacman|brew|snap|npm|pip|systemctl\s+status)\S",
       "runs something as root"),
    _r("supply.unpinned_install", "low",
       r"\bpip\s+install\s+(?!-r\b)(?:[^\n=<>]+)$|\bnpm\s+install\s+-g\s+[^\n@]+$",
       "installs a package without a pinned version"),
)

STRUCTURAL_LABELS: dict[str, tuple[Severity, str]] = {
    "structural.symlink_escape": ("high", "a symlink points outside the skill"),
    "structural.binary_file": ("high", "a binary file ships with the skill"),
    "structural.oversized": ("medium", "larger than a skill has reason to be"),
    "structural.too_many_files": ("medium", "more files than a skill has reason to carry"),
    "structural.executable_bit": ("low", "a file is marked executable"),
    "structural.no_frontmatter": ("medium", "SKILL.md has no frontmatter"),
    "structural.name_mismatch": ("low", "the frontmatter name differs from the directory"),
}


def scan_text(text: str, file: str) -> list[Finding]:
    """Every rule that fires, one finding per (rule, line)."""
    findings: list[Finding] = []
    seen: set[tuple[str, int]] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        for rule in RULES:
            match = rule.pattern.search(line)
            if match is None or (rule.id, number) in seen:
                continue
            seen.add((rule.id, number))
            findings.append(
                Finding(rule.id, rule.severity, file, number, rule.label, _excerpt(match.group(0)))
            )
        invisible = sorted({c for c in line if c in INVISIBLE})
        if invisible and ("injection.invisible_unicode", number) not in seen:
            seen.add(("injection.invisible_unicode", number))
            names = ", ".join(f"U+{ord(c):04X} {unicodedata.name(c, '?')}" for c in invisible[:3])
            findings.append(
                Finding("injection.invisible_unicode", "high", file, number,
                        "invisible characters in the text", names[:EXCERPT_CHARS])
            )
    findings.extend(_secret_findings(text, file))
    return findings


#: A credential-shaped value that is visibly a placeholder is documentation, and a
#: skill that explains `https://<token>@github.com` is not leaking one.
PLACEHOLDER = re.compile(r"<[^>]{2,}>|\bYOUR_|\bXXX|EXAMPLE|\.\.\.|\$\{?[A-Z_]{3,}\}?", re.IGNORECASE)


def _secret_findings(text: str, file: str) -> list[Finding]:
    out: list[Finding] = []
    for rule, pattern in secrets.RULES.items():
        if rule == "assignment":
            continue
        for match in pattern.finditer(text):
            span = match.group(0)
            if PLACEHOLDER.search(span):
                continue
            line = text.count("\n", 0, match.start()) + 1
            out.append(
                Finding(f"secret.{rule}", "high", file, line, "a credential-shaped value",
                        secrets.redact(span)[:EXCERPT_CHARS])
            )
    return out


def _excerpt(span: str) -> str:
    """The matched span only: control characters escaped, secrets masked, capped."""
    cleaned = "".join(c if c.isprintable() and c not in INVISIBLE else f"\\u{ord(c):04x}" for c in span)
    return secrets.redact(" ".join(cleaned.split()))[:EXCERPT_CHARS]


def scan_skill(root: Path) -> list[Finding]:
    """A skill directory (or a single skill file): structure, text rules, secrets."""
    findings: list[Finding] = []
    if root.is_file():
        findings.extend(_frontmatter_findings(root, ""))
        findings.extend(scan_text(_read(root), root.name))
        return findings

    total = 0
    count = 0
    real_root = root.resolve()
    for path in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            try:
                inside = path.resolve().is_relative_to(real_root)
            except OSError:
                inside = False
            if not inside:
                findings.append(_structural("structural.symlink_escape", rel))
                continue
        if not path.is_file():
            continue
        count += 1
        size = path.stat().st_size
        total += size
        if path.suffix.lower() in BINARY_SUFFIXES or _looks_binary(path):
            findings.append(_structural("structural.binary_file", rel))
            continue
        if size > MAX_FILE_BYTES:
            findings.append(_structural("structural.oversized", rel))
            continue
        if os.access(path, os.X_OK) and path.suffix.lower() not in {".sh", ".bash", ".py", ".zsh"}:
            findings.append(_structural("structural.executable_bit", rel))
        if path.suffix.lower() in TEXT_SUFFIXES or path.name == "SKILL.md":
            findings.extend(scan_text(_read(path), rel))
    if total > MAX_TOTAL_BYTES:
        findings.append(_structural("structural.oversized", ""))
    if count > MAX_FILES:
        findings.append(_structural("structural.too_many_files", ""))
    manifest = root / "SKILL.md"
    if manifest.is_file():
        findings.extend(_frontmatter_findings(manifest, root.name))
    return sorted(findings, key=lambda f: ({"high": 0, "medium": 1, "low": 2}[f.severity], f.file, f.line))


def _frontmatter_findings(path: Path, directory: str) -> list[Finding]:
    text = _read(path).lstrip("\ufeff")
    match = FRONTMATTER.match(text)
    if match is None:
        return [_structural("structural.no_frontmatter", path.name)]
    if directory:
        name = re.search(r"^name:\s*['\"]?([^'\"\n]+)", match.group(1), re.MULTILINE)
        if name and name.group(1).strip() != directory:
            excerpt = name.group(1).strip()
            excerpt = excerpt if NAME_PATTERN.match(excerpt) else _excerpt(excerpt)
            return [Finding("structural.name_mismatch", "low", path.name, 0,
                            STRUCTURAL_LABELS["structural.name_mismatch"][1], excerpt[:EXCERPT_CHARS])]
    return []


def _structural(rule: str, file: str) -> Finding:
    severity, label = STRUCTURAL_LABELS[rule]
    return Finding(rule, severity, file, 0, label)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _looks_binary(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return b"\0" in handle.read(4096)
    except OSError:
        return False


def summarise(findings: Sequence[Finding]) -> str:
    if not findings:
        return "no findings"
    counts = {s: sum(1 for f in findings if f.severity == s) for s in ("high", "medium", "low")}
    parts = ", ".join(f"{n} {s}" for s, n in counts.items() if n)
    return f"{len(findings)} finding{'s' if len(findings) != 1 else ''}: {parts}"


def render(findings: Sequence[Finding]) -> list[str]:
    return [f.render() for f in findings]


def highest(findings: Sequence[Finding]) -> Severity | None:
    order: tuple[Severity, ...] = ("high", "medium", "low")
    for severity in order:
        if any(f.severity == severity for f in findings):
            return severity
    return None


__all__ = ["Finding", "highest", "render", "scan_skill", "scan_text", "summarise"]
