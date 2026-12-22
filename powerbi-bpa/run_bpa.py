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

In GitHub Actions each model's output is wrapped in its own
``::group::``, and Tabular Editor emits ``::warning::``/``::error::``
annotations. Locally plain headers are printed instead. The exit
code is non-zero if any model fails.

Environment variables (all optional):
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
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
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


def emit(line: str) -> None:
    """Write a raw line to stdout, unprefixed.

    Workflow commands such as ``::group::`` only work at the start of
    a line, so they bypass ``logging``.

    Args:
        line: The text to write.
    """
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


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
    else:
        emit(f"\n=== {title} ===")
    try:
        yield
    finally:
        if is_github_actions():
            emit("::endgroup::")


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
        raise RuntimeError("Tabular Editor 2 needs a Windows machine.")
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


def run_bpa(exe: Path, source: Path, ruleset: Path) -> bool:
    """Run the Best Practice Analyzer on one model.

    Tabular Editor's output is streamed to stdout as is, so its
    workflow annotations reach the CI log.

    Args:
        exe: Path to ``TabularEditor.exe``.
        source: The model's ``definition`` folder or ``model.bim``.
        ruleset: Path to the BPA ruleset JSON.

    Returns:
        ``True`` if the model passed (no error-level violations).
    """
    command = [str(exe), str(source), "-A", str(ruleset)]
    if is_github_actions():
        command.append("-G")
    elif os.environ.get("TF_BUILD", "").lower() == "true":
        command.append("-V")

    has_errors = False
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as process:
        for line in process.stdout or ():
            line = line.rstrip()
            emit(line)
            if line.startswith(("::error", "##vso[task.logissue type=error")):
                has_errors = True
        try:
            process.wait(timeout=TE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            logger.error("Tabular Editor timed out on %s", source)
            return False
    return process.returncode == 0 and not has_errors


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
        default=Path(),
        help=(
            "A *.SemanticModel folder or a folder to search for them. "
            "Default: the current working directory."
        ),
    )
    parser.add_argument(
        "--ruleset",
        type=Path,
        default=DEFAULT_RULESET,
        help="BPA ruleset JSON. Default: the bundled general ruleset.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Install/find Tabular Editor and analyze the models.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        ``0`` if every model passed, otherwise ``1``.
    """
    log_format = "%(levelname)s: %(message)s"
    out = sys.stdout
    logging.basicConfig(level=logging.INFO, format=log_format, stream=out)
    args = parse_args(argv)
    path = args.path.resolve()
    ruleset = args.ruleset.resolve()

    try:
        exe = ensure_tabular_editor()
        if not ruleset.is_file():
            raise FileNotFoundError(f"BPA ruleset not found: {ruleset}")
        logger.info("BPA ruleset found: %s", ruleset)
        models = find_models(path)
    except (RuntimeError, FileNotFoundError, OSError) as exc:
        logger.error("%s", exc)
        return 1

    if not models:
        logger.error("No *.SemanticModel folders found under %s", path)
        return 1

    failed: list[str] = []
    title = "Running Best Practice Analyzer (BPA) for Semantic Model"
    for model_dir in models:
        name = model_dir.name.removesuffix(".SemanticModel")
        with log_group(f"{title}: {name}"):
            source = model_source(model_dir)
            if source is None:
                logger.error("No definition/ or model.bim in %s", name)
                failed.append(name)
            elif not run_bpa(exe, source, ruleset):
                failed.append(name)

    passed = len(models) - len(failed)
    logger.info("BPA summary: %d passed, %d failed.", passed, len(failed))
    for name in failed:
        logger.error("Failed: %s", name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
