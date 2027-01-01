"""Tests for run_bpa.py.

Tests that need the real Tabular Editor 2 are skipped unless
TABULAR_EDITOR_PATH points to TabularEditor.exe.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_bpa

FIXTURE = Path(__file__).parent / "fixtures" / "repo"
PASSING = "models/Passing.SemanticModel"
FAILING = "models/Failing.SemanticModel"
TE2 = os.environ.get("TABULAR_EDITOR_PATH")
needs_te2 = pytest.mark.skipif(not TE2, reason="TABULAR_EDITOR_PATH not set")


@pytest.fixture(autouse=True)
def no_job_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep test results out of the summary of a GitHub run."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Copy the fixture repository, so tests can change it."""
    return Path(shutil.copytree(FIXTURE, tmp_path / "repo"))


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Path]]:
    """Replace Tabular Editor; models named Failing fail.

    Returns:
        The (model folder name, rules file) pairs that were analyzed.
    """
    analyzed: list[tuple[str, Path]] = []

    def fake_run(
        exe: str, source: Path, rules: Path, timeout: int
    ) -> tuple[bool, str]:
        analyzed.append((source.parent.name, rules))
        return "Failing" not in source.parent.name, ""

    monkeypatch.setattr(run_bpa, "check_tabular_editor", lambda value: "te2")
    monkeypatch.setattr(run_bpa, "run_bpa", fake_run)
    return analyzed


def check(repo: Path, *options: str) -> int:
    """Run the script on a repository and return the exit code."""
    return run_bpa.main(["--root", str(repo), *options])


def add_model_rules(repo: Path, model: str) -> Path:
    """Give a model its own copy of the general rules."""
    source = repo / run_bpa.GENERAL_RULES_PATH
    return Path(shutil.copy(source, repo / model / run_bpa.RULES_FILE_NAME))


def test_all_models_by_default(repo: Path, calls: list) -> None:
    """Every model is analyzed and one failure gives exit code 1."""
    assert check(repo) == 1
    assert [name for name, _ in calls] == [
        "Failing.SemanticModel",
        "Passing.SemanticModel",
    ]


def test_include_is_repeatable_without_duplicates(
    repo: Path, calls: list
) -> None:
    """Overlapping globs analyze a model once."""
    include = ["--include", "**/Pass*", "--include", PASSING]
    assert check(repo, *include) == 0
    assert len(calls) == 1


def test_include_without_match_is_an_error(repo: Path, calls: list) -> None:
    """A typo in one glob must not pass silently."""
    include = ["--include", PASSING, "--include", "**/Typo.SemanticModel"]
    assert check(repo, *include) == 2
    assert not calls


def test_folder_limits_the_search(repo: Path, calls: list) -> None:
    """Only models below --folder are analyzed."""
    shutil.copytree(repo / PASSING, repo / "managed" / "M.SemanticModel")
    assert check(repo, "--folder", "managed") == 0
    assert [name for name, _ in calls] == ["M.SemanticModel"]


@pytest.mark.parametrize("folder", ["missing", ".."])
def test_invalid_folder(repo: Path, calls: list, folder: str) -> None:
    """A folder that is missing or outside the root is an error."""
    assert check(repo, "--folder", folder) == 2


def test_model_rules_replace_general_rules(repo: Path, calls: list) -> None:
    """A rules file in the model folder wins over the general rules."""
    local = add_model_rules(repo, PASSING)
    check(repo)
    used = dict(calls)
    assert used["Passing.SemanticModel"] == local.resolve()
    general = (repo / run_bpa.GENERAL_RULES_PATH).resolve()
    assert used["Failing.SemanticModel"] == general


def test_missing_general_rules(
    repo: Path, calls: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """The error names the file and links to the work instruction."""
    (repo / run_bpa.GENERAL_RULES_PATH).unlink()
    url = "https://example.com/instruction"
    assert check(repo, "--workinstruction-url", url) == 2
    error = capsys.readouterr().err
    assert run_bpa.GENERAL_RULES_PATH.as_posix() in error
    assert url in error


def test_skip_general_rules_check(
    repo: Path, calls: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only models with their own rules are analyzed."""
    add_model_rules(repo, PASSING)
    (repo / run_bpa.GENERAL_RULES_PATH).unlink()
    assert check(repo, "--skip-general-rules-check") == 0
    assert [name for name, _ in calls] == ["Passing.SemanticModel"]
    assert f"WARNING: skipped {FAILING}" in capsys.readouterr().out


def test_nothing_analyzed_is_an_error(repo: Path, calls: list) -> None:
    """A run that skips every model must not pass."""
    (repo / run_bpa.GENERAL_RULES_PATH).unlink()
    assert check(repo, "--skip-general-rules-check") == 2


@pytest.mark.parametrize("text", ["", "[]", "{}", "{oops", '[{"Name": "x"}]'])
def test_invalid_rules_file(repo: Path, calls: list, text: str) -> None:
    """A rules file that would check nothing is an error."""
    (repo / run_bpa.GENERAL_RULES_PATH).write_text(text, encoding="utf-8")
    assert check(repo) == 2
    assert not calls


def test_model_bim_is_found(tmp_path: Path) -> None:
    """A model.bim is loaded when there is no TMDL definition."""
    bim = tmp_path / "model.bim"
    assert run_bpa.model_source(tmp_path) is None
    bim.touch()
    assert run_bpa.model_source(tmp_path) == bim


def test_tabular_editor_not_found(repo: Path) -> None:
    """A wrong path is a setup error, not a BPA failure."""
    assert check(repo, "--tabular-editor", "no-such.exe") == 2


@pytest.fixture
def no_te2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hide installed copies; return an empty Program Files folder."""
    for name in ("PATH", "ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.setenv(name, str(tmp_path / "programs"))
    monkeypatch.delenv("TABULAR_EDITOR_PATH", raising=False)
    return tmp_path / "programs"


def test_manual_install_is_found(no_te2: Path) -> None:
    """The default install folder needs no option or variable."""
    assert run_bpa.find_tabular_editor() is None
    exe = no_te2 / "Tabular Editor" / "TabularEditor.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    assert run_bpa.find_tabular_editor() == str(exe)


@pytest.mark.parametrize("install", [False, True])
def test_download_only_with_flag(
    repo: Path,
    calls: list,
    no_te2: Path,
    monkeypatch: pytest.MonkeyPatch,
    install: bool,
) -> None:
    """Only --install-te2 downloads a missing Tabular Editor."""
    urls: list[str] = []
    monkeypatch.setattr(run_bpa, "install_tabular_editor", urls.append)
    check(repo, *(["--install-te2"] if install else []))
    assert len(urls) == install


def test_missing_install_explains_what_to_do(
    repo: Path, no_te2: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without an install, the error asks for a manual one."""
    assert check(repo) == 2
    assert "Install Tabular Editor 2 manually" in capsys.readouterr().err


def test_wrong_executable_is_rejected() -> None:
    """A program that isn't Tabular Editor fails the check."""
    with pytest.raises(run_bpa.ConfigError, match="usage text"):
        run_bpa.check_tabular_editor(sys.executable)


@pytest.fixture
def te2_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a small download and an empty install location."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("TabularEditor.exe", "fake")
    path = tmp_path / "te2.zip"
    path.write_bytes(content.getvalue())
    return path


def test_install_and_reuse(
    te2_zip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified download is installed once and then reused."""
    digest = hashlib.sha256(te2_zip.read_bytes()).hexdigest()
    monkeypatch.setattr(run_bpa, "TE2_SHA256", digest)
    exe = run_bpa.install_tabular_editor(te2_zip.as_uri())
    assert Path(exe).read_text() == "fake"
    te2_zip.unlink()
    assert run_bpa.install_tabular_editor(te2_zip.as_uri()) == exe


def test_install_rejects_wrong_hash(te2_zip: Path, tmp_path: Path) -> None:
    """Nothing is installed when the SHA256 differs."""
    with pytest.raises(run_bpa.ConfigError, match="SHA256 mismatch"):
        run_bpa.install_tabular_editor(te2_zip.as_uri())
    assert not list((tmp_path / "cache").rglob("*.exe"))


def test_unprintable_names_do_not_crash(
    repo: Path, calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names outside the Windows code page are still printed."""
    (repo / PASSING).rename(repo / "models" / "売上.SemanticModel")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, "cp1252"))
    assert check(repo, "--include", "**/売上.SemanticModel") == 0
    sys.stdout.flush()
    assert "売上" in raw.getvalue().decode("utf-8")


def test_parse_findings() -> None:
    """Severities are recognized and other output is ignored."""
    output = """
Tabular Editor 2.29.0 (build 2.29.9750.30716)
::error:: Measure [a] violates rule "Rule "A" here"
::warning:: Column 'T'[b] violates rule "B"
Table 'T' violates rule "C"
::error:: Error loading file
No objects in violation of Best Practices.
"""
    assert run_bpa.parse_findings(output) == [
        ("error", "Measure [a]", 'Rule "A" here'),
        ("warning", "Column 'T'[b]", "B"),
        ("info", "Table 'T'", "C"),
        ("error", "", "Error loading file"),
    ]


def test_summary_lists_models_and_findings() -> None:
    """Counts, skipped models and escaped findings are in the report."""
    findings = [
        run_bpa.Finding("info", "Measure [x|y]", "I"),
        run_bpa.Finding("error", "Measure [z]", "E"),
    ]
    results = [
        run_bpa.ModelResult("Good", True, []),
        run_bpa.ModelResult("Bad", False, findings),
    ]
    text = run_bpa.build_summary(results, ["New"])
    assert "| Good | ✅ Passed | 0 | 0 | 0 |" in text
    assert "| Bad | ❌ Failed | 1 | 0 | 1 |" in text
    assert "| New | ⚠️ Skipped: no rules file |" in text
    assert r"| info | Measure \[x\|y\] | I |" in text
    assert text.index("| error |") < text.index("| info |")


def test_long_summary_is_cut_off() -> None:
    """A huge list stays below GitHub's limit and says it was cut."""
    findings = [run_bpa.Finding("info", "x" * 200, "y" * 200)] * 3000
    result = run_bpa.ModelResult("Big", True, findings)
    text = run_bpa.build_summary([result, result], [])
    assert len(text.encode("utf-8")) < 1024 * 1024
    assert text.count("The list is cut off here") == 2


TMDL = """table 'It''s, 100%'

\tmeasure 'a = b' =
\t\t\tVAR x = 1
\t\t\tRETURN x

\tcolumn Id
\t\tdataType: int64

\thierarchy Calendar

\t\tlevel Year
\t\t\tcolumn: Id
"""
RELATIONSHIPS = """relationship 1234
\tfromColumn: 'It''s, 100%'.Id
\ttoColumn: Date.'Date Id'
"""


@pytest.fixture
def definition(tmp_path: Path) -> Path:
    """Create a TMDL folder with names that need quoting."""
    folder = tmp_path.resolve() / "M.SemanticModel" / "definition"
    (folder / "tables").mkdir(parents=True)
    (folder / "model.tmdl").write_text("model Model\n")
    (folder / "relationships.tmdl").write_text(RELATIONSHIPS)
    (folder / "tables" / "T.tmdl").write_text(TMDL)
    for name in ("A", "B"):
        text = f"table {name}\n\n\thierarchy Same\n"
        (folder / "tables" / f"{name}.tmdl").write_text(text)
    return folder


@pytest.mark.parametrize(
    ("name", "file", "line"),
    [
        ("Table (Import) 'It''s, 100%'", "tables/T.tmdl", 1),
        ("Measure [a = b]", "tables/T.tmdl", 3),
        ("Column 'It''s, 100%'[Id]", "tables/T.tmdl", 7),
        ("Hierarchy Calendar", "tables/T.tmdl", 10),
        ("Level Year", "tables/T.tmdl", 12),
        (
            "Relationship 'It''s, 100%'[Id] --> 'Date'[Date Id]",
            "relationships.tmdl",
            1,
        ),
        # An unknown column falls back to its table.
        ("Column 'It''s, 100%'[New]", "tables/T.tmdl", 1),
        # Two tables have this hierarchy, so neither is picked.
        ("Hierarchy Same", "model.tmdl", 1),
        ("Model Model", "model.tmdl", 1),
        ("", "model.tmdl", 1),
    ],
)
def test_locate(definition: Path, name: str, file: str, line: int) -> None:
    """Findings point to the declaration, or to a safe fallback."""
    index = run_bpa.index_tmdl(definition)
    assert run_bpa.locate(name, definition, index) == (definition / file, line)


def test_link_findings(definition: Path) -> None:
    """Only errors and warnings get a location, and text is escaped."""
    output = """Loading model...
::warning:: Measure [a = b] violates rule "100%"
Measure [a = b] violates rule "info"
::error:: Error loading file
"""
    root = definition.parents[1]
    folder = "M.SemanticModel/definition"
    assert run_bpa.link_findings(output, definition, root).splitlines() == [
        "Loading model...",
        f"::warning file={folder}/tables/T.tmdl,line=3::"
        'Measure [a = b] violates rule "100%25"',
        'Measure [a = b] violates rule "info"',
        f"::error file={folder}/model.tmdl,line=1::Error loading file",
    ]


def test_link_findings_in_a_bim_file(tmp_path: Path) -> None:
    """A model.bim gets its annotations on the file as a whole."""
    bim = tmp_path / "model.bim"
    bim.write_text("{}")
    output = '::warning:: Measure [a] violates rule "b"'
    linked = run_bpa.link_findings(output, bim, tmp_path)
    assert linked.startswith("::warning file=model.bim,line=1::Measure [a]")


@needs_te2
def test_real_te2_finding_is_linked(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The error of the real program points to the measure."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("TF_BUILD", raising=False)
    assert check(repo, "--include", FAILING) == 1
    place = f"{FAILING}/definition/tables/Sales.tmdl,line=3"
    assert f"::error file={place}::Measure [bad" in capsys.readouterr().out


@needs_te2
def test_real_te2_findings_reach_the_summary(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output format of the real program is understood."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert check(repo) == 1
    text = summary.read_text(encoding="utf-8")
    assert "Failing.SemanticModel | ❌ Failed | 1 | 0 | 0 |" in text
    assert "Passing.SemanticModel | ✅ Passed | 0 | 0 | 0 |" in text


@needs_te2
@pytest.mark.parametrize(("model", "expected"), [(PASSING, 0), (FAILING, 1)])
def test_real_te2(repo: Path, model: str, expected: int) -> None:
    """Real Tabular Editor loads TMDL and sets the exit code."""
    assert check(repo, "--include", model) == expected


@needs_te2
def test_real_te2_folder_is_accepted(repo: Path) -> None:
    """The folder of TabularEditor.exe works as well as the exe."""
    folder = str(Path(TE2).parent)
    options = ["--tabular-editor", folder, "--include", PASSING]
    assert check(repo, *options) == 0


@needs_te2
def test_real_te2_warning_does_not_fail(repo: Path) -> None:
    """A rule below severity 3 is reported but does not fail."""
    rules = repo / run_bpa.GENERAL_RULES_PATH
    text = rules.read_text(encoding="utf-8")
    rules.write_text(text.replace('"Severity": 3', '"Severity": 2'))
    assert check(repo, "--include", FAILING) == 0


@needs_te2
def test_real_te2_broken_model_fails(repo: Path) -> None:
    """A model that can't be loaded fails."""
    model = repo / PASSING / "definition" / "model.tmdl"
    model.write_text("not tmdl", encoding="utf-8")
    assert check(repo, "--include", PASSING) == 1


@needs_te2
def test_real_te2_invalid_rule_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule that can't be evaluated fails, also with CI flags."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    rules = repo / run_bpa.GENERAL_RULES_PATH
    text = rules.read_text(encoding="utf-8")
    rules.write_text(text.replace("Name.StartsWith", "Nope.Foo"))
    assert check(repo, "--include", PASSING) == 1
