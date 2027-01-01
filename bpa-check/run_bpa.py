#!/usr/bin/env python3
"""Run the Best Practice Analyzer (BPA) on a repo's semantic models.

BPA runs through the Tabular Editor 2 command line. Rules per model:

1. <model folder>/best_practices_semantic_model.json, if present.
2. Otherwise .github/config/best_practices_semantic_model.json.

On GitHub Actions, the findings per model are also written to the job
summary.

Exit codes:
    0: All analyzed models passed.
    1: BPA failed for at least one model.
    2: Setup or configuration error.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import NamedTuple

RULES_FILE_NAME = "best_practices_semantic_model.json"
GENERAL_RULES_PATH = Path(".github/config") / RULES_FILE_NAME
DEFAULT_PATTERNS = ["**/*.SemanticModel"]
# TODO: replace with the link to the team's own work instruction. Until
# then it points to the README section that explains the rules file.
WORKINSTRUCTION_URL = (
    "https://github.com/jespervb7/shared_actions/blob/main/"
    "bpa-check/README.md#rules-files"
)

# Pinned portable release of Tabular Editor 2. It is pinned so that
# every run uses the same, checked binary.
#
# To install a newer version with --install-te2, change TE2_VERSION and
# TE2_SHA256 together:
#   1. Open https://github.com/TabularEditor/TabularEditor/releases and
#      take the version number of the release you want.
#   2. Copy the SHA256 listed under "Portable version" (the .zip, not
#      the .msi installer).
#   3. If no SHA256 is listed, download the zip from TE2_URL and compute
#      it:
#        PowerShell: (Get-FileHash <zip> -Algorithm SHA256).Hash
#        Linux/macOS: sha256sum <zip>
#      This only pins the file you downloaded, so download it from the
#      official address above.
TE2_VERSION = "2.29.0"
TE2_URL = (
    f"https://cdn.tabulareditor.com/files/TabularEditor.{TE2_VERSION}.zip"
)
TE2_SHA256 = "C0D3A7ABDA4572BAAF3AEEDF9CB342CE7AD4D9840E6438D6B13DF02267D308A4"

SEVERITIES = ("error", "warning", "info")
VIOLATION = re.compile(r'^(?P<object>.*?) violates rule "(?P<rule>.*)"$')
# What Tabular Editor puts before a name, e.g. "Table (Import) 'Sales'".
OBJECT_KIND = re.compile(r"^(?:Calculated )?(\w+)(?: \([^)]*\))? (.*)$")
TMDL_NAME = r"'(?:[^']|'')*'|[^\s=.]+"
TMDL_DECLARATION = re.compile(rf"^(\t*)(\w+) ({TMDL_NAME})")
TMDL_RELATIONSHIP_END = re.compile(
    rf"^\t(from|to)Column: ({TMDL_NAME})\.('.*'|\S+)\s*$"
)
# TMDL keyword: (indent of its declaration, name in Tabular Editor).
TMDL_KINDS = {
    "table": (0, "Table"),
    "expression": (0, "Expression"),
    "role": (0, "Role"),
    "cultureInfo": (0, "Translation"),
    "column": (1, "Column"),
    "measure": (1, "Measure"),
    "hierarchy": (1, "Hierarchy"),
    "partition": (1, "Partition"),
    "level": (2, "Level"),
}
# GitHub rejects a job summary over 1 MiB, so very long lists are cut.
MAX_SUMMARY_FINDINGS = 2000


class ConfigError(Exception):
    """Setup problem that makes the check impossible or unreliable."""


class Finding(NamedTuple):
    """One rule violation or error reported by Tabular Editor."""

    severity: str
    object: str
    rule: str


class ModelResult(NamedTuple):
    """The outcome of analyzing one semantic model."""

    name: str
    passed: bool
    findings: list[Finding]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments without the program name. None reads sys.argv.

    Returns:
        The parsed options. Exits with code 2 on invalid arguments.
    """
    parser = argparse.ArgumentParser(description="Run BPA on semantic models.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Repository root (default: current directory).",
    )
    parser.add_argument(
        "--folder",
        type=Path,
        help="Only search this folder (relative to --root), "
        "e.g. the managed folder.",
    )
    parser.add_argument(
        "--include",
        action="append",
        metavar="GLOB",
        help="Glob for semantic model folders, relative to the search folder. "
        "Repeatable. Default: **/*.SemanticModel",
    )
    parser.add_argument(
        "--skip-general-rules-check",
        action="store_true",
        help=f"Do not require {GENERAL_RULES_PATH.as_posix()}. Models without "
        "any rules file are then skipped with a warning.",
    )
    parser.add_argument(
        "--tabular-editor",
        default=os.environ.get("TABULAR_EDITOR_PATH"),
        help="TabularEditor.exe or its folder (or set TABULAR_EDITOR_PATH). "
        "Default: look on PATH and in Program Files.",
    )
    parser.add_argument(
        "--install-te2",
        action="store_true",
        help=f"Download Tabular Editor {TE2_VERSION} (portable) "
        "if it is not found. Meant for CI; without it, nothing is "
        "ever downloaded.",
    )
    parser.add_argument(
        "--te2-url",
        default=TE2_URL,
        help="Download location, e.g. an internal mirror. "
        "The SHA256 must match.",
    )
    parser.add_argument("--workinstruction-url", default=WORKINSTRUCTION_URL)
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Seconds per model (default: 600).",
    )
    return parser.parse_args(argv)


def validate_rules_file(path: Path) -> None:
    """Check that a rules file is usable before Tabular Editor reads it.

    A broken or empty file must not lead to a run that passes silently.

    Args:
        path: BPA rules file in JSON format.

    Raises:
        ConfigError: If the file is unreadable, is not a non-empty JSON
            array, or holds a rule without an ID.
    """
    try:
        rules = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConfigError(f"Cannot read rules file {path}: {error}") from error
    if not isinstance(rules, list) or not rules:
        raise ConfigError(
            f"Rules file {path} must be a non-empty JSON array of BPA rules."
        )
    if not all(isinstance(rule, dict) and rule.get("ID") for rule in rules):
        raise ConfigError(
            f"Every rule in {path} must be an object with an 'ID'."
        )


def model_source(folder: Path) -> Path | None:
    """Find what Tabular Editor has to load for a semantic model.

    Args:
        folder: Candidate semantic model folder.

    Returns:
        The TMDL "definition" folder or the model.bim file, or None if
        the folder is not a semantic model.
    """
    if (folder / "definition" / "model.tmdl").is_file():
        return folder / "definition"
    if (folder / "model.bim").is_file():
        return folder / "model.bim"
    return None


def find_models(
    search_root: Path, patterns: list[str]
) -> list[tuple[Path, Path]]:
    """Find the semantic models that match the glob patterns.

    Args:
        search_root: Folder the patterns are relative to.
        patterns: Glob patterns for semantic model folders.

    Returns:
        Sorted (model folder, source to load) pairs without duplicates.

    Raises:
        ConfigError: If a pattern matches no semantic model.
    """
    models: dict[Path, Path] = {}
    for pattern in patterns:
        matches = 0
        for folder in search_root.glob(pattern):
            source = model_source(folder) if folder.is_dir() else None
            if source:
                models[folder.resolve()] = source.resolve()
                matches += 1
        # A typo in a pattern must not result in a green pipeline.
        if not matches:
            raise ConfigError(
                f"No semantic model found for pattern '{pattern}' "
                f"in {search_root}."
            )
    return sorted(models.items())


def install_tabular_editor(url: str, timeout: int = 120) -> str:
    """Download the pinned portable Tabular Editor 2 into a user cache.

    An existing install of the pinned version is reused without
    downloading.

    Args:
        url: Location of the portable zip.
        timeout: Seconds to wait on the connection.

    Returns:
        Path to TabularEditor.exe.

    Raises:
        ConfigError: If the download fails, the SHA256 does not match or
            the zip does not contain TabularEditor.exe.
    """
    base = (
        Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
        / "TabularEditor2"
    )
    target = base / TE2_VERSION
    exe = target / "TabularEditor.exe"
    if exe.is_file():
        return str(exe)

    print(f"Installing Tabular Editor {TE2_VERSION} from {url}", flush=True)
    try:
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=base) as temp:
            archive = Path(temp) / "te2.zip"
            with (
                urllib.request.urlopen(url, timeout=timeout) as response,
                archive.open("wb") as file,
            ):
                shutil.copyfileobj(response, file)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest.lower() != TE2_SHA256.lower():
                raise ConfigError(
                    f"SHA256 mismatch for {url}: got {digest}. "
                    "Nothing was installed."
                )
            unpacked = Path(temp) / "unpacked"
            with zipfile.ZipFile(archive) as zip_file:
                zip_file.extractall(unpacked)
            if not (unpacked / "TabularEditor.exe").is_file():
                raise ConfigError(
                    f"TabularEditor.exe is not in the download from {url}."
                )
            # Move into place last, so a broken install is never
            # picked up later.
            shutil.rmtree(target, ignore_errors=True)
            unpacked.rename(target)
    except (OSError, zipfile.BadZipFile) as error:
        raise ConfigError(
            f"Could not install Tabular Editor 2: {error}"
        ) from error
    return str(exe)


def find_tabular_editor() -> str | None:
    """Look for a manually installed Tabular Editor 2.

    Returns:
        Path to TabularEditor.exe on PATH or in the default install
        folder in Program Files, or None if it is in neither.
    """
    on_path = shutil.which("TabularEditor.exe")
    if on_path:
        return on_path
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(variable)
        if base:
            exe = Path(base) / "Tabular Editor" / "TabularEditor.exe"
            if exe.is_file():
                return str(exe)
    return None


def check_tabular_editor(value: str | None, timeout: int = 60) -> str:
    """Check that Tabular Editor 2 exists and actually starts.

    Args:
        value: TabularEditor.exe or the folder it is in. None means that
            no install was found.
        timeout: Seconds to wait for the usage text.

    Returns:
        Full path to the executable.

    Raises:
        ConfigError: If it is not found, does not start, does not
            respond in time or does not print the Tabular Editor usage
            text.
    """
    hint = (
        "Install Tabular Editor 2 manually. If it is not in the default "
        "folder, pass --tabular-editor <path to TabularEditor.exe> or set "
        "TABULAR_EDITOR_PATH. In CI, --install-te2 downloads it."
    )
    if value and Path(value).is_dir():
        value = str(Path(value) / "TabularEditor.exe")
    path = shutil.which(value) if value else None
    if not path:
        where = value or "not on PATH or in Program Files"
        raise ConfigError(f"Tabular Editor 2 not found: {where}. {hint}")
    try:
        # '/?' only prints the command line usage.
        result = subprocess.run(
            [path, "/?"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ConfigError(
            f"{path} did not respond within {timeout} seconds. "
            f"Is this the TE2 "
            f"executable? {hint}"
        ) from error
    except OSError as error:
        raise ConfigError(
            f"Could not start {path}: {error}. {hint}"
        ) from error
    if "tabulareditor" not in result.stdout.lower():
        raise ConfigError(
            f"{path} did not return the Tabular Editor 2 usage text "
            f"(exit code {result.returncode}). {hint}"
        )
    return path


def ci_flags() -> list[str]:
    """Pick the Tabular Editor logging flag for the current CI system.

    Returns:
        ["-V"] on Azure DevOps, ["-G"] on GitHub Actions, otherwise [].
    """
    if os.environ.get("TF_BUILD"):
        return ["-V"]
    if os.environ.get("GITHUB_ACTIONS"):
        return ["-G"]
    return []


def run_bpa(
    tabular_editor: str, source: Path, rules: Path, timeout: int
) -> tuple[bool, str]:
    """Run BPA on one model.

    Args:
        tabular_editor: Path to TabularEditor.exe.
        source: TMDL "definition" folder or model.bim file.
        rules: BPA rules file to apply.
        timeout: Seconds before the model counts as failed.

    Returns:
        Whether Tabular Editor exited with code 0, and its output.

    Raises:
        ConfigError: If Tabular Editor cannot be started.
    """
    command = [tabular_editor, str(source), "-A", str(rules), *ci_flags()]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        prefix = "::error:: " if ci_flags() == ["-G"] else ""
        return False, (
            f"{prefix}Tabular Editor did not finish within "
            f"{timeout} seconds.\n"
        )
    except OSError as error:
        raise ConfigError(
            f"Could not start Tabular Editor: {error}"
        ) from error
    return result.returncode == 0, result.stdout


def index_tmdl(definition: Path) -> dict[str, tuple[Path, int]]:
    """Find where the objects of a TMDL model are declared.

    Args:
        definition: The TMDL "definition" folder.

    Returns:
        The file and line per object, by the name that Tabular Editor
        gives it, e.g. "Column 'Sales'[Id]". Names that fit more than
        one object are left out.
    """
    found: dict[str, list[tuple[Path, int]]] = {}
    for path in sorted(definition.rglob("*.tmdl")):
        table = start = ""
        relationship = 0
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for number, line in enumerate(text.split("\n"), start=1):
            end = TMDL_RELATIONSHIP_END.match(line)
            if end and relationship:
                column = f"'{bare_name(end[2])}'[{plain_name(end[3])}]"
                if end[1] == "from":
                    start = column
                else:
                    key = f"Relationship {start} --> {column}"
                    found.setdefault(key, []).append((path, relationship))
                continue
            match = TMDL_DECLARATION.match(line)
            if not match:
                continue
            indent, keyword, name = len(match[1]), match[2], match[3]
            if indent == 0:
                relationship = number if keyword == "relationship" else 0
                table = bare_name(name) if keyword == "table" else ""
            expected, kind = TMDL_KINDS.get(keyword, (None, ""))
            if indent != expected:
                continue
            if kind == "Table":
                key = f"Table '{table}'"
            elif kind == "Column":
                key = f"Column '{table}'[{plain_name(name)}]"
            elif kind == "Measure":
                key = f"Measure [{plain_name(name)}]"
            else:
                key = f"{kind} {plain_name(name)}"
            found.setdefault(key, []).append((path, number))
    return {key: places[0] for key, places in found.items() if not places[1:]}


def bare_name(name: str) -> str:
    """Remove the quotes around a TMDL name; inner ones stay doubled.

    Args:
        name: Name as written in TMDL.

    Returns:
        The name as it is between the quotes of 'Sales'.
    """
    return name[1:-1] if name.startswith("'") else name


def plain_name(name: str) -> str:
    """Turn a TMDL name into the name of the object.

    Args:
        name: Name as written in TMDL.

    Returns:
        The name without TMDL quoting.
    """
    return bare_name(name).replace("''", "'")


def locate(
    name: str, source: Path, index: dict[str, tuple[Path, int]]
) -> tuple[Path, int]:
    """Find the file and line to show a finding at.

    Args:
        name: Object as Tabular Editor prints it, or "" if unknown.
        source: TMDL "definition" folder or model.bim file.
        index: Result of index_tmdl.

    Returns:
        Where the object is declared. Otherwise its table, and if that
        isn't found either, the start of the model file.
    """
    match = OBJECT_KIND.match(name)
    if match:
        place = index.get(f"{match[1]} {match[2]}")
        table = re.match(r"'(?:[^']|'')*'", match[2])
        if not place and table:
            place = index.get(f"Table {table[0]}")
        if place:
            return place
    return (source / "model.tmdl" if source.is_dir() else source), 1


def link_findings(output: str, source: Path, root: Path) -> str:
    """Add the file and line to the errors and warnings for GitHub.

    GitHub then shows them in the changed files of a pull request.

    Args:
        output: What Tabular Editor printed with the -G flag.
        source: TMDL "definition" folder or model.bim file.
        root: Repository root, which GitHub's paths are relative to.

    Returns:
        The output with a location in each error and warning.
    """
    index = index_tmdl(source) if source.is_dir() else {}
    lines = []
    for line in output.splitlines():
        match = re.match(r"^\s*::(error|warning)::\s*(.*)$", line)
        if match:
            text = match[2]
            violation = VIOLATION.match(text)
            path, number = locate(
                violation["object"] if violation else "", source, index
            )
            file = escape_command(path.relative_to(root).as_posix())
            file = file.replace(":", "%3A").replace(",", "%2C")
            line = (
                f"::{match[1]} file={file},line={number}::"
                f"{escape_command(text)}"
            )
        lines.append(line)
    return "\n".join(lines) + "\n"


def escape_command(text: str) -> str:
    """Escape text for a GitHub workflow command.

    Args:
        text: Text to show.

    Returns:
        The text in the form that GitHub turns back into the original.
    """
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def parse_findings(output: str) -> list[Finding]:
    """Read the findings from Tabular Editor's GitHub Actions output.

    Errors and warnings start with "::error::" or "::warning::".
    Violations of rules with a lower severity have no prefix.

    Args:
        output: What Tabular Editor printed with the -G flag.

    Returns:
        The findings in the order they were printed.
    """
    findings: list[Finding] = []
    for line in output.splitlines():
        severity, text = "info", line.strip()
        for level in ("error", "warning"):
            if text.startswith(f"::{level}::"):
                severity, text = level, text[len(level) + 4 :].strip()
        match = VIOLATION.match(text)
        if match:
            findings.append(Finding(severity, match["object"], match["rule"]))
        elif severity != "info":
            # Not a violation, e.g. a model that can't be loaded.
            findings.append(Finding(severity, "", text))
    return findings


def escape_markdown(text: str) -> str:
    """Escape text so that a Markdown table cell shows it literally.

    Args:
        text: Text from a model or a rule.

    Returns:
        The escaped text.
    """
    return re.sub(r"([\\`*_\[\]<>|~&])", r"\\\1", text)


def build_summary(results: list[ModelResult], skipped: list[str]) -> str:
    """Build the report for the GitHub job summary.

    Args:
        results: The analyzed models.
        skipped: Names of models without a rules file.

    Returns:
        Markdown with the counts per model and a list of the findings.
    """
    lines = [
        "## Best Practice Analyzer",
        "",
        "| Semantic model | Result | Errors | Warnings | Info |",
        "|---|---|--:|--:|--:|",
    ]
    for result in results:
        found = [finding.severity for finding in result.findings]
        counts = " | ".join(str(found.count(level)) for level in SEVERITIES)
        outcome = "✅ Passed" if result.passed else "❌ Failed"
        name = escape_markdown(result.name)
        lines.append(f"| {name} | {outcome} | {counts} |")
    for name in skipped:
        lines.append(
            f"| {escape_markdown(name)} | ⚠️ Skipped: no rules file | | | |"
        )

    room = MAX_SUMMARY_FINDINGS
    for result in results:
        if not result.findings:
            continue
        findings = sorted(
            result.findings,
            key=lambda finding: SEVERITIES.index(finding.severity),
        )
        noun = "finding" if len(findings) == 1 else "findings"
        lines += [
            "",
            f"<details><summary>{html.escape(result.name)}: "
            f"{len(findings)} {noun}</summary>",
            "",
            "| Severity | Object | Rule |",
            "|---|---|---|",
        ]
        for finding in findings[:room]:
            cells = map(escape_markdown, finding)
            lines.append(f"| {' | '.join(cells)} |")
        if len(findings) > room:
            lines += [
                "",
                "The list is cut off here. The log has the rest.",
            ]
        room = max(0, room - len(findings))
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def write_summary(results: list[ModelResult], skipped: list[str]) -> None:
    """Add the report to the job summary when running on GitHub.

    Args:
        results: The analyzed models.
        skipped: Names of models without a rules file.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as file:
            file.write(build_summary(results, skipped))


def run(args: argparse.Namespace) -> int:
    """Check the setup, analyze the matching models, print a summary.

    Args:
        args: Options from parse_args.

    Returns:
        1 if any model failed, otherwise 0.

    Raises:
        ConfigError: If the setup is invalid or no model was analyzed.
    """
    executable = args.tabular_editor or find_tabular_editor()
    if not executable and args.install_te2:
        executable = install_tabular_editor(args.te2_url)
    tabular_editor = check_tabular_editor(executable)
    root = args.root.resolve()
    search_root = (root / args.folder).resolve() if args.folder else root
    if not search_root.is_dir() or not search_root.is_relative_to(root):
        raise ConfigError(
            f"Folder {search_root} does not exist inside {root}."
        )

    general_rules = root / GENERAL_RULES_PATH
    if general_rules.is_file():
        validate_rules_file(general_rules)
    elif not args.skip_general_rules_check:
        raise ConfigError(
            f"General BPA rules are missing: {GENERAL_RULES_PATH.as_posix()}\n"
            f"Add the file as described in the work instruction: "
            f"{args.workinstruction_url}\n"
            "To roll out BPA one model at a time, "
            "use --skip-general-rules-check."
        )

    models = find_models(search_root, args.include or DEFAULT_PATTERNS)

    results: list[ModelResult] = []
    skipped: list[str] = []
    for folder, source in models:
        if folder.is_relative_to(root):
            name = folder.relative_to(root).as_posix()
        else:
            name = str(folder)
        local_rules = folder / RULES_FILE_NAME
        if local_rules.is_file():
            rules = local_rules
            validate_rules_file(rules)
        elif general_rules.is_file():
            rules = general_rules
        else:
            print(f"WARNING: skipped {name}: no rules file.")
            skipped.append(name)
            continue

        origin = "model" if rules == local_rules else "general"
        print(f"\n=== {name} ({origin} rules) ===", flush=True)
        passed, output = run_bpa(tabular_editor, source, rules, args.timeout)
        results.append(ModelResult(name, passed, parse_findings(output)))
        if ci_flags() == ["-G"] and source.is_relative_to(root):
            output = link_findings(output, source, root)
        print(output, end="", flush=True)

    failed = [result.name for result in results if not result.passed]
    print(
        f"\nAnalyzed: {len(results)}, failed: {len(failed)}, "
        f"skipped: {len(skipped)}"
    )
    for name in failed:
        print(f"  FAILED: {name}")
    write_summary(results, skipped)
    if not results:
        raise ConfigError("No semantic model was analyzed.")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    """Run the check and turn setup errors into an exit code.

    Args:
        argv: Arguments without the program name. None reads sys.argv.

    Returns:
        Process exit code, as listed in the module docstring.
    """
    # Model names and Tabular Editor output can hold characters that the
    # Windows code page can't print; don't let that crash the run.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return run(parse_args(argv))
    except ConfigError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
