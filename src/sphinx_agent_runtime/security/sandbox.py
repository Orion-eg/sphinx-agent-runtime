"""Filesystem jail and process limits for tools that touch the system.

The rule this module enforces: a tool never receives a path it can walk out of,
and a subprocess never inherits the runtime's environment, its file descriptors
or its freedom to run for ever.

What it does *not* do is stated in docs/security.md: there is no namespace or
container isolation here, so a binary that is allow-listed and that itself
opens the network still opens the network. The jail bounds what the model can
name, not what a compromised binary can do.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:  # POSIX only; the jail degrades to path checks elsewhere
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None  # type: ignore[assignment]


class SandboxViolation(Exception):
    """A tool argument tried to leave the jail or break the policy."""

    code = "sandbox_violation"


#: Programs the shell tool may run. Membership means: the program's argument
#: grammar has a closed specification in ARGUMENT_SPECS below under which it
#: cannot write, delete or execute anything - flags that would let it do so
#: (sort's -o, grep's -f, env's command operand, ...) are refused by the
#: validator. Anything that cannot be constrained that way is deliberately
#: absent: ``find`` is excluded because of ``-exec``/``-delete``, and a write
#: needs its own tool with its own verifier.
READ_ONLY_PROGRAMS = frozenset(
    {"ls", "cat", "wc", "head", "tail", "grep", "echo", "env", "stat", "du", "sort", "uniq", "cut", "pwd", "sleep"}
)


#: Slack added on top of the user's current task count when the per-call
#: process budget is translated into ``RLIMIT_NPROC`` (see :func:`process_limit`).
PROCESS_LIMIT_MARGIN = 4


def user_task_count() -> int:
    """Tasks (processes and threads) this real user id currently holds.

    ``RLIMIT_NPROC`` is enforced per real user id, not per process group: the
    value counts every task the uid holds anywhere on the machine. A policy
    budget describes one tool call, so handing the child the bare budget makes
    an allow-listed program fail its first ``pthread_create`` on any box where
    the uid already holds more tasks than that - a shared server, a laptop with
    a browser open. ``process_limit`` therefore translates the budget into
    "what this uid holds now, plus the budget": the child may still create at
    most ``max_processes`` further tasks, so what one tool call can spawn stays
    bounded, and an unrelated process on the same uid can no longer make a
    legitimate command fail.
    """
    if not hasattr(os, "getuid"):  # pragma: no cover - non-POSIX
        return 0
    uid = os.getuid()
    total = 0
    try:
        entries = os.listdir("/proc")
    except OSError:  # pragma: no cover - no /proc to read
        return 0
    for name in entries:
        if not name.isdigit():
            continue
        try:
            if os.stat(f"/proc/{name}").st_uid != uid:
                continue
            total += len(os.listdir(f"/proc/{name}/task"))
        except OSError:  # the process exited while we were looking at it
            continue
    return total


def process_limit(budget: int) -> int:
    """The ``RLIMIT_NPROC`` value to give a child whose own budget is ``budget``."""
    if resource is None:  # pragma: no cover - non-POSIX
        return max(1, int(budget))
    ceiling = user_task_count() + max(1, int(budget)) + PROCESS_LIMIT_MARGIN
    try:
        hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    except (OSError, ValueError):  # pragma: no cover - platform without the limit
        return ceiling
    if hard != resource.RLIM_INFINITY:
        # Raising a hard limit needs privileges. Never ask for more than the
        # process already holds: setrlimit would fail and the child would run
        # with no process bound at all, which is the failure this guards against.
        ceiling = min(ceiling, int(hard))
    return ceiling


@dataclass(frozen=True)
class SandboxPolicy:
    """Everything a sandboxed tool is allowed to do."""

    root: Path
    allowed_programs: frozenset[str] = READ_ONLY_PROGRAMS
    timeout_s: float = 5.0
    max_output_bytes: int = 20_000
    max_file_bytes: int = 1_000_000
    max_memory_bytes: int = 256 * 1024 * 1024
    max_cpu_seconds: int = 5
    max_processes: int = 16
    env: dict[str, str] = field(default_factory=lambda: {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    allow_absolute_paths: bool = False

    def __post_init__(self) -> None:
        root = Path(self.root).resolve()
        if not root.is_dir():
            raise SandboxViolation(f"sandbox root is not a directory: {root}")
        object.__setattr__(self, "root", root)

    # -- programs ---------------------------------------------------------
    def check_program(self, program: str) -> str:
        if not program or program != os.path.basename(program):
            raise SandboxViolation(f"program must be a bare name, got {program!r}")
        if program not in self.allowed_programs:
            raise SandboxViolation(f"program not allowed: {program!r}")
        return program

    # -- limits applied to the child --------------------------------------
    def limits(self) -> list[tuple[int, int, int]]:
        """(resource, soft, hard) triples applied in the child process."""
        if resource is None:  # pragma: no cover - non-POSIX
            return []
        pairs = [
            (resource.RLIMIT_CPU, self.max_cpu_seconds, self.max_cpu_seconds),
            (resource.RLIMIT_FSIZE, self.max_file_bytes, self.max_file_bytes),
            (resource.RLIMIT_AS, self.max_memory_bytes, self.max_memory_bytes),
            (resource.RLIMIT_NOFILE, 64, 64),
        ]
        if hasattr(resource, "RLIMIT_NPROC"):
            cap = process_limit(self.max_processes)
            pairs.append((resource.RLIMIT_NPROC, cap, cap))
        return pairs


def resolve_under(root: Path, candidate: str, *, allow_absolute: bool = False) -> Path:
    """Resolve a tool-supplied path, refusing anything outside ``root``.

    ``Path.resolve()`` is used on purpose: it collapses ``..`` and follows
    symlinks, so a symlink planted inside the jail that points at /etc still
    fails the containment check.
    """
    root = Path(root).resolve()
    raw = Path(candidate)
    if raw.is_absolute():
        if not allow_absolute:
            raise SandboxViolation(f"absolute path not allowed: {candidate!r}")
        target = raw.resolve()
    else:
        target = (root / raw).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise SandboxViolation(f"path escapes the sandbox: {candidate!r}") from exc
    return target


# ---------------------------------------------------------------------------
# Per-program argument validation
#
# The pre-hardening checker skipped every argv entry starting with "-" and
# jail-checked the rest as paths. That model is unsound: a flag can carry a
# path or an output file inside the same argv entry (``sort -oFILE``,
# ``grep --file=/etc/passwd``, ``wc --files0-from=F``), a program can take a
# *second* operand that is an output file (``uniq in out``), and a program can
# be a launcher for other programs (``env CMD ...``).
#
# The replacement is a closed specification per program: every flag the
# program may receive is named, with the kind of value it may take; every
# operand is classified. Anything not in the specification is refused. There
# is no partial blacklist: a flag that is not listed does not exist as far as
# the jail is concerned.
#
# Value kinds:
#   "data"   - a pattern, format string, delimiter or word; never opened as a
#              file by the program, so it is not path-checked.
#   "number" - a count/size; must match the numeric grammar below.
#   "path"   - a filesystem path; resolved and jail-checked in every form
#              (separated, attached, --flag=value). No program in the current
#              specification set is granted a path-valued flag: every flag
#              whose value is a path (grep -f/--file/--exclude-from,
#              sort -o/--output/-T/--temporary-directory/--compress-program/
#              --random-source, wc/du --files0-from, tail --pid, ...) is
#              refused outright by its absence from the spec. The kind exists
#              so a future spec that needs one gets the check for free.
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)[a-zA-Z%]{0,3}$")
_DURATION_RE = re.compile(r"^(\d+(\.\d*)?|\.\d+)[smhd]?$")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_OBSOLETE_NUMERIC_RE = re.compile(r"^-\d+$")


@dataclass(frozen=True)
class ProgramSpec:
    """The closed argument grammar for one allow-listed program."""

    short_switches: str = ""  # value-less short flags, e.g. "abc"
    short_values: dict[str, str] = field(default_factory=dict)  # letter -> value kind
    long_switches: frozenset[str] = frozenset()  # value-less long flags (no "--")
    long_values: dict[str, str] = field(default_factory=dict)  # name -> value kind
    long_optvalues: dict[str, str] = field(default_factory=dict)  # value only via "--name=value"
    operand_kind: str = "path"  # "path" | "data" | "duration" | "assignment"
    min_operands: int = 0
    max_operands: int | None = None  # None = unbounded
    obsolete_numeric: bool = False  # head/tail accept "-5" for "-n 5"
    pattern_short: str = ""  # short flag that supplies grep's pattern (-e)
    pattern_long: str = ""  # long equivalent (--regexp)


ARGUMENT_SPECS: dict[str, ProgramSpec] = {
    # ls: listing only. Every dereference form is refused, so a symlink
    # inside the jail cannot leak even the metadata of an outside target.
    "ls": ProgramSpec(
        short_switches="aABcCdfFgGhiklmnopqQrRsStUvX1",
        short_values={"w": "number", "I": "data"},
        long_switches=frozenset({
            "all", "almost-all", "author", "classify", "directory", "dired",
            "escape", "file-type", "group-directories-first", "human-readable",
            "inode", "kibibytes", "numeric-uid-gid", "literal",
            "hide-control-chars", "quote-name", "recursive", "reverse",
            "size", "si",
        }),
        long_values={
            "width": "number", "ignore": "data", "block-size": "data",
            "time": "data", "sort": "data", "format": "data",
            "quoting-style": "data", "indicator-style": "data",
            "time-style": "data",
        },
        long_optvalues={"color": "data"},
    ),
    # cat: pure reader, no value-taking flags at all.
    "cat": ProgramSpec(
        short_switches="AbeEnstTuv",
        long_switches=frozenset({
            "show-all", "number-nonblank", "show-ends", "number",
            "squeeze-blank", "show-tabs", "show-nonprinting",
        }),
    ),
    # wc: --files0-from (a file-list operand in flag's clothing) is refused
    # by absence; --total takes its value only in "=" form.
    "wc": ProgramSpec(
        short_switches="cmlLw",
        long_switches=frozenset({"bytes", "chars", "lines", "words", "max-line-length"}),
        long_optvalues={"total": "data"},
    ),
    "head": ProgramSpec(
        short_switches="qvz",
        short_values={"n": "number", "c": "number"},
        long_switches=frozenset({"quiet", "silent", "verbose", "zero-terminated"}),
        long_values={"lines": "number", "bytes": "number"},
        obsolete_numeric=True,
    ),
    # tail: -f/--follow and --pid are refused by absence: following couples
    # the command to file growth, --pid couples it to a host process.
    "tail": ProgramSpec(
        short_switches="qvz",
        short_values={"n": "number", "c": "number", "s": "number"},
        long_switches=frozenset({"quiet", "silent", "verbose", "zero-terminated"}),
        long_values={"lines": "number", "bytes": "number", "sleep-interval": "number"},
        obsolete_numeric=True,
    ),
    # grep: the pattern-file flags (-f/--file/--exclude-from), the recursion
    # flags (-r/-R/--recursive/--dereference-recurse) and the directory-mode
    # flag (-d/--directories) are refused by absence. Without -e, the first
    # operand is the pattern (data, never opened); the rest are jailed files.
    "grep": ProgramSpec(
        short_switches="abcEFGhHiIlLnoqsvwxyz",
        short_values={"e": "data", "m": "number", "A": "number", "B": "number", "C": "number"},
        long_switches=frozenset({
            "extended-regexp", "fixed-strings", "basic-regexp", "ignore-case",
            "invert-match", "word-regexp", "line-regexp", "files-with-matches",
            "files-without-match", "count", "line-number", "only-matching",
            "quiet", "silent", "no-messages", "with-filename", "no-filename",
            "binary", "text", "byte-offset", "null",
        }),
        long_values={
            "regexp": "data", "max-count": "number", "after-context": "number",
            "before-context": "number", "context": "number", "label": "data",
        },
        long_optvalues={"color": "data", "colour": "data"},
        pattern_short="e",
        pattern_long="regexp",
    ),
    # echo: operands are literal output text; echo opens nothing.
    "echo": ProgramSpec(short_switches="neE", operand_kind="data"),
    # env: PRINT-ONLY. env is a launcher by design; the only invocation this
    # spec can express is bare env / flags -i, -0 / NAME=VALUE assignments,
    # which print the environment and exit. A command operand is
    # inexpressible: any token that is not an assignment is refused, and the
    # value-taking options (-u, -C, -S, --unset, --chdir, --split-string) are
    # absent. The launcher capability - the defect - is removed.
    "env": ProgramSpec(
        short_switches="i0",
        long_switches=frozenset({"ignore-environment", "null"}),
        operand_kind="assignment",
    ),
    # stat: -c/--format/--printf values are format strings (data), never
    # opened. Operands are jailed paths; resolve_under refuses an operand
    # whose resolution leaves the jail, with or without -L.
    "stat": ProgramSpec(
        short_switches="fLt",
        short_values={"c": "data"},
        long_switches=frozenset({"file-system", "dereference", "terse"}),
        long_values={"format": "data", "printf": "data"},
    ),
    # du: --files0-from and every dereference form are refused by absence;
    # without them du never follows a symlink during traversal.
    "du": ProgramSpec(
        short_switches="abchkmsxSP0l",
        short_values={"B": "data", "d": "number"},
        long_switches=frozenset({
            "all", "bytes", "total", "human-readable", "si", "count-links",
            "separate-dirs", "summarize", "one-file-system", "null",
            "apparent-size", "no-dereference",
        }),
        long_values={
            "block-size": "data", "max-depth": "number", "exclude": "data",
            "time-style": "data", "threshold": "data",
        },
        long_optvalues={"time": "data"},
    ),
    # sort: every write/execute path is refused by absence: -o/--output
    # (writes the result), -T/--temporary-directory (chooses where spill
    # files go; run_command also jails TMPDIR), --compress-program (a
    # launcher), --random-source (reads an arbitrary file). What remains can
    # only read its jailed operands and write to stdout.
    "sort": ProgramSpec(
        short_switches="bcCdfghimnrRsu",
        short_values={"k": "data", "t": "data", "S": "data"},
        long_switches=frozenset({
            "ignore-leading-blanks", "check", "dictionary-order",
            "ignore-case", "general-numeric-sort", "human-numeric-sort",
            "month-sort", "numeric-sort", "random-sort", "reverse",
            "stable", "unique", "merge",
        }),
        long_values={
            "key": "data", "field-separator": "data", "buffer-size": "data",
            "parallel": "number", "batch-size": "number",
        },
    ),
    # uniq: the second positional operand is an OUTPUT file in uniq's
    # grammar, so the spec caps operands at one input file. With at most one
    # operand, uniq can only write to stdout.
    "uniq": ProgramSpec(
        short_switches="cduizD",
        short_values={"f": "number", "s": "number", "w": "number"},
        long_switches=frozenset({
            "count", "repeated", "all-repeated", "unique", "ignore-case",
            "zero-terminated",
        }),
        long_values={
            "skip-fields": "number", "skip-chars": "number", "check-chars": "number",
        },
        max_operands=1,
    ),
    # cut: --output-delimiter's value is a string, not a file (despite the
    # name); every value here is data.
    "cut": ProgramSpec(
        short_switches="sn",
        short_values={"b": "data", "c": "data", "f": "data", "d": "data"},
        long_switches=frozenset({"complement", "only-delimited"}),
        long_values={
            "bytes": "data", "characters": "data", "fields": "data",
            "delimiter": "data", "output-delimiter": "data",
        },
    ),
    # pwd: prints the (jailed) working directory; takes no operands.
    "pwd": ProgramSpec(
        short_switches="LP",
        long_switches=frozenset({"logical", "physical"}),
        operand_kind="data",
        max_operands=0,
    ),
    # sleep: operands are durations, validated against the duration grammar.
    "sleep": ProgramSpec(operand_kind="duration", min_operands=1),
}


def _check_flag_value(policy: SandboxPolicy, program: str, flag: str, kind: str, value: str) -> None:
    if kind == "path":
        resolve_under(policy.root, value, allow_absolute=policy.allow_absolute_paths)
    elif kind == "number" and not _NUMBER_RE.match(value):
        raise SandboxViolation(f"{program}: value for {flag} is not a number: {value!r}")
    # "data" values are patterns/format strings/words: the program never
    # opens them as files, so there is nothing to jail-check.


def validate_arguments(policy: SandboxPolicy, program: str, args: list[str]) -> None:
    """Refuse any argv the per-program specification cannot express.

    Every flag must be named in the program's spec; every value a flag takes
    is checked by kind (paths are jail-checked in separated, attached and
    ``--flag=value`` forms alike); every operand is classified and checked.
    Unknown flags, unknown programs (no spec) and unclassifiable operands
    are refused by default.
    """
    spec = ARGUMENT_SPECS.get(program)
    if spec is None:
        raise SandboxViolation(f"no argument specification for program: {program!r}")

    operands: list[str] = []
    pattern_supplied = False
    flags_done = False
    i = 0
    while i < len(args):
        arg = args[i]
        if flags_done or not arg.startswith("-") or arg == "-":
            operands.append(arg)
            i += 1
            continue
        if arg == "--":
            flags_done = True
            i += 1
            continue
        if arg.startswith("--"):
            name, eq, attached = arg[2:].partition("=")
            if name in spec.long_switches:
                if eq:
                    raise SandboxViolation(f"{program}: flag --{name} takes no value")
            elif name in spec.long_values:
                if eq:
                    value = attached
                else:
                    i += 1
                    if i >= len(args):
                        raise SandboxViolation(f"{program}: flag --{name} needs a value")
                    value = args[i]
                _check_flag_value(policy, program, f"--{name}", spec.long_values[name], value)
                if name == spec.pattern_long:
                    pattern_supplied = True
            elif name in spec.long_optvalues:
                if eq:
                    _check_flag_value(policy, program, f"--{name}", spec.long_optvalues[name], attached)
            else:
                raise SandboxViolation(f"{program}: flag not allowed: --{name}")
            i += 1
            continue
        # A single-dash cluster of short flags, e.g. -in or -oFILE.
        if spec.obsolete_numeric and _OBSOLETE_NUMERIC_RE.match(arg):
            i += 1  # "-5" is head/tail shorthand for "-n 5": a count, not a path
            continue
        cluster = arg[1:]
        j = 0
        while j < len(cluster):
            letter = cluster[j]
            if letter in spec.short_switches:
                j += 1
                continue
            if letter in spec.short_values:
                rest = cluster[j + 1 :]
                if rest:
                    value = rest
                else:
                    i += 1
                    if i >= len(args):
                        raise SandboxViolation(f"{program}: flag -{letter} needs a value")
                    value = args[i]
                _check_flag_value(policy, program, f"-{letter}", spec.short_values[letter], value)
                if letter == spec.pattern_short:
                    pattern_supplied = True
                break  # the value consumed the rest of the cluster
            raise SandboxViolation(f"{program}: flag not allowed: -{letter}")
        i += 1

    if len(operands) < spec.min_operands:
        raise SandboxViolation(f"{program}: needs at least {spec.min_operands} operand(s)")
    if spec.max_operands is not None and len(operands) > spec.max_operands:
        raise SandboxViolation(
            f"{program}: at most {spec.max_operands} operand(s) allowed, got {len(operands)}"
        )

    if spec.operand_kind == "assignment":
        for operand in operands:
            if not _ASSIGNMENT_RE.match(operand):
                raise SandboxViolation(
                    f"{program}: only NAME=VALUE assignments may follow the flags; "
                    f"a command operand is refused: {operand!r}"
                )
        return
    if spec.operand_kind == "duration":
        for operand in operands:
            if not _DURATION_RE.match(operand):
                raise SandboxViolation(f"{program}: not a duration: {operand!r}")
        return
    if spec.operand_kind == "data":
        return
    # operand_kind == "path": every operand is a path and is jail-checked,
    # except grep's pattern operand (data by definition; grep opens only the
    # file operands) when no -e/--regexp supplied the pattern instead.
    paths = operands
    if program == "grep" and not pattern_supplied and operands:
        paths = operands[1:]
    for operand in paths:
        resolve_under(policy.root, operand, allow_absolute=policy.allow_absolute_paths)
