"""Run the Best Practice Analyzer on a repo's semantic models.

Steps:

1. Find Tabular Editor 2. In CI it is downloaded (portable build) when
   missing; locally it must be installed by hand, so the script stops
   with an error instead of installing anything.
2. Check that the BPA ruleset file exists. By default this is the
   general ruleset shipped next to this script; ``--ruleset`` points
   to another file.
3. Run the ruleset with Tabular Editor against every semantic model
   (``*.SemanticModel`` folder) found under ``--path``, which
   defaults to the current working directory (the calling repo).

Relative ``--path`` and ``--ruleset`` values are taken from the current
working directory, so the script works from a shared location.

Output:

* A collapsed "Setup" group, then one group per model whose title
  shows the result, e.g. ``Sales: 0 errors, 2 warnings, 1 info``.
* In GitHub Actions, warnings and errors become annotations and a
  Markdown report is written to the job summary.
* The exit code is non-zero if any model has an error-level
  violation, can't be loaded, or Tabular Editor fails.

Environment variables (all optional):
    BPA_PATH / BPA_RULESET: Defaults for ``--path`` / ``--ruleset``.
    TABULAR_EDITOR_PATH: ``TabularEditor.exe`` or its folder.
    TABULAR_EDITOR_DOWNLOAD_URL: Portable zip to install in CI.
    CI / GITHUB_ACTIONS / TF_BUILD: Set by CI systems; used to decide
        whether installing is allowed and how to format output.

Example:
    python path/to/run_bpa.py
    python path/to/run_bpa.py --path "src/Managed models"
    python path/to/run_bpa.py --ruleset bpa/my_rules.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_RULESET = (
    Path(__file__).resolve().parent
    / "rulesets"
    / "semantic-model"
    / "general_ruleset.json"
)
# Folders never searched for models: hidden ones (.git, .venv, ...)
# are skipped too.
SKIP_DIRS = {"node_modules", "__pycache__"}

TE_EXE_NAME = "TabularEditor.exe"
TE_PATH_VAR = "TABULAR_EDITOR_PATH"
TE_URL_VAR = "TABULAR_EDITOR_DOWNLOAD_URL"
TE_DEFAULT_URL = (
    "https://github.com/TabularEditor/TabularEditor/releases/latest/"
    "download/TabularEditor.Portable.zip"
)
TE_TIMEOUT_SECONDS = 600

SEVERITIES = ("error", "warning", "info")
# Tabular Editor's banner and progress lines, dropped from the output.
TE_NOISE = re.compile(
    r"^(Tabular Editor \d.*|-+|=+|Loading model\.\.\."
    r"|Running Best Practice Analyzer\.\.\.)?$"
)
TE_VERSION = re.compile(r"^Tabular Editor (\d+(?:\.\d+)+)")
VIOLATION = re.compile(r'^(?P<object>.*?) violates rule "(?P<rule>.*)"$')


@dataclass
class Violation:
    """One BPA rule violation reported by Tabular Editor."""

    severity: str
    text: str
    object: str = ""
    rule: str = ""


@dataclass
class ModelResult:
    """The outcome of analyzing one semantic model."""

    name: str
    violations: list[Violation] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    exit_code: int = 0

    def count(self, severity: str) -> int:
        """Count the violations of one severity.

        Args:
            severity: ``error``, ``warning`` or ``info``.

        Returns:
            The number of violations with that severity.
        """
        return sum(v.severity == severity for v in self.violations)

    @property
    def passed(self) -> bool:
        """Whether the model has no errors and Tabular Editor succeeded.

        Returns:
            ``True`` if the model passed.
        """
        return self.exit_code == 0 and self.count("error") == 0

    def counts_text(self) -> str:
        """Describe the violation counts, e.g. ``0 errors, 1 warning``.

        Returns:
            The counts for every severity, comma separated.
        """
        parts = []
        for severity in SEVERITIES:
            n = self.count(severity)
            plural = severity != "info" and n != 1
            parts.append(f"{n} {severity}{'s' if plural else ''}")
        return ", ".join(parts)


def is_ci() -> bool:
    """Tell whether the script runs on a CI/CD agent.

    Returns:
        ``True`` when a common CI environment variable is set.
    """
    flags = ("CI", "GITHUB_ACTIONS", "TF_BUILD")
    values = (os.environ.get(flag, "").lower() for flag in flags)
    return any(value in ("true", "1") for value in values)


def is_github_actions() -> bool:
    """Tell whether the script runs in GitHub Actions.

    Returns:
        ``True`` when ``GITHUB_ACTIONS`` is ``true``.
    """
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def is_azure_devops() -> bool:
    """Tell whether the script runs in Azure DevOps Pipelines.

    Returns:
        ``True`` when ``TF_BUILD`` is ``true``.
    """
    return os.environ.get("TF_BUILD", "").lower() == "true"


def emit(line: str) -> None:
    """Write a raw line to stdout, unprefixed.

    Workflow commands such as ``::group::`` only work at the start of
    a line, so they bypass ``logging``.

    Args:
        line: The text to write.
    """
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def emit_issue(severity: str, text: str) -> None:
    """Report a warning or error in the format of the current CI.

    Args:
        severity: ``error``, ``warning`` or ``info``.
        text: The message.
    """
    if severity == "info":
        emit(text)
    elif is_github_actions():
        emit(f"::{severity}::{text}")
    elif is_azure_devops():
        emit(f"##vso[task.logissue type={severity}]{text}")
    else:
        emit(f"{severity.upper()}: {text}")


@contextmanager
def log_group(title: str) -> Iterator[None]:
    """Wrap output in a collapsible CI group, or a header locally.

    Args:
        title: The group title.

    Yields:
        Nothing; output written inside the block joins the group.
    """
    if is_github_actions():
        emit(f"::group::{title}")
    elif is_azure_devops():
        emit(f"##[group]{title}")
    else:
        emit(f"\n=== {title} ===")
    try:
        yield
    finally:
        if is_github_actions():
            emit("::endgroup::")
        elif is_azure_devops():
            emit("##[endgroup]")


class _ListHandler(logging.Handler):
    """Logging handler that keeps records in memory."""

    def __init__(self) -> None:
        """Create an empty handler."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Store a record.

        Args:
            record: The record to keep.
        """
        self.records.append(record)


@contextmanager
def held_logs() -> Iterator[list[logging.LogRecord]]:
    """Hold back log records so they can be printed later.

    Used to print setup messages inside a group whose title is only
    known once setup has finished.

    Yields:
        The list the held records are collected in.
    """
    root = logging.getLogger()
    saved = root.handlers[:]
    holder = _ListHandler()
    root.handlers = [holder]
    try:
        yield holder.records
    finally:
        root.handlers = saved


def replay(records: list[logging.LogRecord]) -> None:
    """Print held log records through the normal handlers.

    Args:
        records: Records collected by :func:`held_logs`.
    """
    for record in records:
        logging.getLogger().handle(record)


def _resolve_exe(candidate: Path) -> Path | None:
    """Return the exe path if the candidate is the exe or its folder.

    Args:
        candidate: Path to ``TabularEditor.exe`` or its folder.

    Returns:
        The path to an existing ``TabularEditor.exe``, or ``None``.
    """
    if candidate.is_dir():
        candidate = candidate / TE_EXE_NAME
    return candidate if candidate.is_file() else None


def _ci_install_dir() -> Path:
    """Return the folder Tabular Editor is installed into in CI.

    Returns:
        A ``TabularEditor`` folder in the runner's temp directory.
    """
    base = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    return Path(base) / "TabularEditor"


def find_tabular_editor() -> Path | None:
    """Locate an existing Tabular Editor 2 executable.

    Looks at ``TABULAR_EDITOR_PATH``, then ``PATH``, then the CI
    install folder, then the default Program Files folders.

    Returns:
        The path to ``TabularEditor.exe``, or ``None`` if not found.
    """
    explicit = os.environ.get(TE_PATH_VAR)
    if explicit:
        found = _resolve_exe(Path(explicit).expanduser())
        if found is None:
            logger.warning(
                "%s is set to '%s' but %s is not there.",
                TE_PATH_VAR,
                explicit,
                TE_EXE_NAME,
            )
        return found

    on_path = shutil.which(TE_EXE_NAME)
    if on_path:
        return Path(on_path)

    candidates = [_ci_install_dir()]
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(var)
        if base:
            candidates.append(Path(base) / "Tabular Editor")
    for folder in candidates:
        found = _resolve_exe(folder)
        if found:
            return found
    return None


def install_tabular_editor() -> Path:
    """Download and unzip the portable Tabular Editor 2 build.

    Only called in CI. The download URL can be pinned to a specific
    release with ``TABULAR_EDITOR_DOWNLOAD_URL``.

    Returns:
        The path to the installed ``TabularEditor.exe``.

    Raises:
        RuntimeError: If the archive does not contain the exe.
    """
    url = os.environ.get(TE_URL_VAR) or TE_DEFAULT_URL
    target = _ci_install_dir()
    target.mkdir(parents=True, exist_ok=True)
    archive = target / "TabularEditor.Portable.zip"

    logger.info("Downloading Tabular Editor from %s", url)
    with urllib.request.urlopen(url, timeout=120) as response:
        archive.write_bytes(response.read())
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(target)
    archive.unlink()

    exe = _resolve_exe(target)
    if exe is None:
        raise RuntimeError(f"{TE_EXE_NAME} not found in {url}")
    logger.info("Installed Tabular Editor to %s", exe)
    return exe


def ensure_tabular_editor() -> Path:
    """Find Tabular Editor, installing it only when running in CI.

    Returns:
        The path to ``TabularEditor.exe``.

    Raises:
        RuntimeError: If it is missing locally, or the OS is not
            Windows.
    """
    if os.name != "nt":
        raise RuntimeError(
            "Tabular Editor 2 needs a Windows machine. "
            "Use runs-on: windows-latest."
        )
    exe = find_tabular_editor()
    if exe:
        logger.info("Tabular Editor found: %s", exe)
        return exe
    if is_ci():
        return install_tabular_editor()
    raise RuntimeError(
        f"{TE_EXE_NAME} not found. Install Tabular Editor 2 manually, "
        f"or set {TE_PATH_VAR} to its location."
    )


def count_rules(ruleset: Path) -> int | None:
    """Count the rules in a ruleset file, for display only.

    Args:
        ruleset: Path to the ruleset JSON.

    Returns:
        The number of rules, or ``None`` if the file can't be read as
        a JSON array.
    """
    try:
        rules = json.loads(ruleset.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return len(rules) if isinstance(rules, list) else None


def find_models(path: Path) -> list[Path]:
    """Find semantic model folders at or below a path.

    Args:
        path: A ``*.SemanticModel`` folder, or a folder to search.

    Returns:
        Sorted ``*.SemanticModel`` folders.

    Raises:
        FileNotFoundError: If the path does not exist.
    """
    if not path.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if path.name.endswith(".SemanticModel"):
        return [path]

    models: list[Path] = []
    for root, dirs, _files in os.walk(path):
        keep: list[str] = []
        for name in dirs:
            if name.endswith(".SemanticModel"):
                models.append(Path(root) / name)
            elif not name.startswith(".") and name not in SKIP_DIRS:
                keep.append(name)
        # Prune in place so os.walk skips these folders.
        dirs[:] = keep
    return sorted(models)


def model_source(model_dir: Path) -> Path | None:
    """Return what Tabular Editor should load for a model folder.

    Args:
        model_dir: A ``*.SemanticModel`` folder.

    Returns:
        The TMDL ``definition`` folder or ``model.bim``; ``None`` if
        the folder has neither.
    """
    for name in ("definition", "model.bim"):
        candidate = model_dir / name
        if candidate.exists():
            return candidate
    return None


def parse_line(line: str) -> Violation | None:
    """Turn one line of Tabular Editor output into a violation.

    Tabular Editor runs with ``-G``, which prefixes warnings and
    errors with ``::warning::``/``::error::``; plain violation lines
    are informational.

    Args:
        line: A line of output.

    Returns:
        The violation, or ``None`` if the line isn't one.
    """
    severity = "info"
    for level in ("error", "warning"):
        prefix = f"::{level}::"
        if line.startswith(prefix):
            severity = level
            line = line[len(prefix) :].strip()
            break
    match = VIOLATION.match(line)
    if match:
        return Violation(
            severity, line, match["object"].strip(), match["rule"]
        )
    if severity != "info":
        # A warning or error that isn't a rule violation, such as a
        # model that fails to load.
        return Violation(severity, line)
    return None


def run_bpa(
    exe: Path, name: str, source: Path, ruleset: Path
) -> tuple[ModelResult, str | None]:
    """Run the Best Practice Analyzer on one model.

    Args:
        exe: Path to ``TabularEditor.exe``.
        name: The model's display name.
        source: The model's ``definition`` folder or ``model.bim``.
        ruleset: Path to the BPA ruleset JSON.

    Returns:
        The model's result and the Tabular Editor version, if it was
        printed.
    """
    result = ModelResult(name)
    version = None
    command = [str(exe), str(source), "-A", str(ruleset), "-G"]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result.exit_code = -1
        result.violations.append(
            Violation("error", f"Tabular Editor timed out on {name}.")
        )
        return result, None

    result.exit_code = completed.returncode
    output = (completed.stdout or "") + (completed.stderr or "")
    for raw in output.splitlines():
        line = raw.strip()
        found = TE_VERSION.match(line)
        if found:
            version = found[1]
        if TE_NOISE.match(line):
            continue
        violation = parse_line(line)
        if violation:
            result.violations.append(violation)
        else:
            result.messages.append(line)
    if result.exit_code != 0 and not result.count("error"):
        result.violations.append(
            Violation(
                "error",
                f"Tabular Editor exited with code {result.exit_code}.",
            )
        )
    return result, version


def print_result(result: ModelResult) -> None:
    """Print one model's result as a group titled with its outcome.

    Args:
        result: The model's result.
    """
    if is_github_actions():
        icon = "✅" if result.passed else "❌"
    else:
        icon = "PASS" if result.passed else "FAIL"
    with log_group(f"{icon} {result.name}: {result.counts_text()}"):
        for message in result.messages:
            emit(message)
        for severity in SEVERITIES:
            for violation in result.violations:
                if violation.severity == severity:
                    emit_issue(severity, violation.text)
        if not result.violations and not result.messages:
            emit("No rule violations.")


def _md(text: str) -> str:
    """Escape text for a Markdown table cell.

    Args:
        text: The raw text.

    Returns:
        The text with pipes and angle brackets escaped.
    """
    return text.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


def build_summary(
    results: list[ModelResult], ruleset: Path, version: str | None
) -> str:
    """Build the Markdown report for the GitHub job summary.

    Args:
        results: One result per model.
        ruleset: The ruleset that was used.
        version: The Tabular Editor version, if known.

    Returns:
        The Markdown text.
    """
    icons = {"error": "🔴", "warning": "🟡", "info": "🔵"}
    failed = sum(not r.passed for r in results)
    te = f"Tabular Editor {version}" if version else "Tabular Editor"
    lines = [
        "## Best Practice Analyzer",
        "",
        f"{te} · ruleset `{ruleset.name}` · {len(results)} models: "
        f"**{len(results) - failed} passed, {failed} failed**",
        "",
        "| | Semantic model | 🔴 Errors | 🟡 Warnings | 🔵 Info |",
        "|---|---|--:|--:|--:|",
    ]
    for r in results:
        icon = "✅" if r.passed else "❌"
        lines.append(
            f"| {icon} | {_md(r.name)} | {r.count('error')} "
            f"| {r.count('warning')} | {r.count('info')} |"
        )
    for r in results:
        if not r.violations:
            continue
        lines += [
            "",
            f"<details><summary><b>{_md(r.name)}</b>: "
            f"{r.counts_text()}</summary>",
            "",
            "| Severity | Object | Rule |",
            "|---|---|---|",
        ]
        for severity in SEVERITIES:
            for v in r.violations:
                if v.severity != severity:
                    continue
                rule = v.rule or v.text
                lines.append(
                    f"| {icons[severity]} {severity} "
                    f"| {_md(v.object)} | {_md(rule)} |"
                )
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def write_summary(markdown: str) -> None:
    """Append Markdown to the GitHub job summary, if there is one.

    Args:
        markdown: The text to append.
    """
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_file:
        return
    with open(summary_file, "a", encoding="utf-8") as handle:
        handle.write(markdown)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv: Arguments to parse; defaults to ``sys.argv[1:]``.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description="Run Best Practice Analyzer on semantic models.",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=Path(os.environ.get("BPA_PATH") or "."),
        help=(
            "A *.SemanticModel folder or a folder to search for them. "
            "Default: BPA_PATH, else the current working directory."
        ),
    )
    parser.add_argument(
        "--ruleset",
        type=Path,
        default=Path(os.environ.get("BPA_RULESET") or DEFAULT_RULESET),
        help=(
            "BPA ruleset JSON. Default: BPA_RULESET, else the bundled "
            "general ruleset."
        ),
    )
    return parser.parse_args(argv)


def setup(args: argparse.Namespace) -> tuple[Path, Path, list[Path]]:
    """Find Tabular Editor, the ruleset and the models.

    Args:
        args: The parsed command-line arguments.

    Returns:
        The Tabular Editor exe, the ruleset and the model folders.

    Raises:
        FileNotFoundError: If the ruleset or models are missing.
    """
    path = args.path.resolve()
    ruleset = args.ruleset.resolve()
    exe = ensure_tabular_editor()
    if not ruleset.is_file():
        raise FileNotFoundError(f"BPA ruleset not found: {ruleset}")
    logger.info("BPA ruleset found: %s", ruleset)
    models = find_models(path)
    if not models:
        raise FileNotFoundError(f"No *.SemanticModel folders in {path}")
    for model in models:
        logger.info("Model found: %s", model)
    return exe, ruleset, models


def main(argv: list[str] | None = None) -> int:
    """Install/find Tabular Editor and analyze the models.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        ``0`` if every model passed, otherwise ``1``.
    """
    # Group titles and the summary use emoji; don't let a Windows
    # code page crash the run.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    log_format = "%(levelname)s: %(message)s"
    out = sys.stdout
    logging.basicConfig(level=logging.INFO, format=log_format, stream=out)
    args = parse_args(argv)

    error: Exception | None = None
    with held_logs() as setup_logs:
        try:
            exe, ruleset, models = setup(args)
        except (RuntimeError, OSError) as exc:
            error = exc
    if error is not None:
        replay(setup_logs)
        emit_issue("error", str(error))
        return 1

    rules = count_rules(ruleset)
    rules_text = f" ({rules} rules)" if rules is not None else ""
    noun = "model" if len(models) == 1 else "models"
    title = f"Setup: ruleset {ruleset.name}{rules_text}, {len(models)} {noun}"
    with log_group(title):
        replay(setup_logs)

    results: list[ModelResult] = []
    version = None
    for model_dir in models:
        name = model_dir.name.removesuffix(".SemanticModel")
        source = model_source(model_dir)
        if source is None:
            result = ModelResult(name, exit_code=1)
            message = f"No definition/ or model.bim in {name}"
            result.violations.append(Violation("error", message))
        else:
            result, found_version = run_bpa(exe, name, source, ruleset)
            version = version or found_version
        print_result(result)
        results.append(result)

    failed = [r.name for r in results if not r.passed]
    te = f"Tabular Editor {version}" if version else "Tabular Editor"
    logger.info(
        "BPA summary (%s): %d passed, %d failed.",
        te,
        len(results) - len(failed),
        len(failed),
    )
    for name in failed:
        emit_issue("error", f"BPA failed for semantic model: {name}")
    write_summary(build_summary(results, ruleset, version))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
