# bpa-check

A composite action that runs the Best Practice Analyzer (BPA) of
[Tabular Editor 2](https://github.com/TabularEditor/TabularEditor) on the
semantic models in the calling repository. Use it when the repository
keeps its own BPA rules; [`powerbi-bpa`](../README.md#power-bi-best-practice-analyzer)
applies one bundled ruleset instead.

## Usage

```yaml
jobs:
  bpa:
    runs-on: windows-latest   # Tabular Editor 2 is Windows-only
    steps:
      - uses: actions/checkout@v6
      - uses: jespervb7/shared_actions/bpa-check@v1
        with:
          folder: managed      # optional
          include: |           # optional, one glob per line
            **/Sales*.SemanticModel
            **/Finance.SemanticModel
```

A glob that matches no model is an error, so that a typo can't result in
a green run. The inputs and their defaults are in
[`action.yml`](action.yml).

## Rules files

Every rules file is a non-empty JSON array of BPA rules, named
`best_practices_semantic_model.json`. For each model the action uses:

1. The file in the model's `.SemanticModel` folder, if there is one. It
   replaces the general rules; the two are not combined.
2. Otherwise the general rules in `.github/config/`.

The general rules are required. To introduce BPA one model at a time, set
`skip-general-rules-check: true` and add a rules file to each model that
is ready. Models without one are skipped with a warning. At least one
model must be analyzed.

## Results

| Exit code | Meaning |
|---|---|
| 0 | All analyzed models passed |
| 1 | A model violates a rule of severity 3 or higher, can't be loaded, or has a rule that can't be evaluated |
| 2 | Setup error, such as missing rules or no matching model |

Violations below severity 3 are reported but don't fail the run.

## Tabular Editor version

In CI, the action downloads a pinned version and checks its SHA256, so
that every run uses the same binary. An existing install is used instead
when `tabular-editor-path` or `TABULAR_EDITOR_PATH` points to one, or
when it is on `PATH` or in Program Files. To
update the version, follow the comment above `TE2_VERSION` in
[`run_bpa.py`](run_bpa.py).

## Running locally

The script never downloads Tabular Editor unless it gets `--install-te2`,
which the action passes in CI. Locally, install
[Tabular Editor 2](https://github.com/TabularEditor/TabularEditor/releases)
by hand first. The script finds it on `PATH` and in Program Files. For
any other location, such as an unzipped portable version, set
`TABULAR_EDITOR_PATH` to the exe or its folder.

Then run the script from the root of the repository to analyze. It needs
Python 3.9 or newer and no packages:

```powershell
python C:\path\to\shared_actions\bpa-check\run_bpa.py
```

Run the tests from this folder. Without `TABULAR_EDITOR_PATH`, the tests
that need the real Tabular Editor are skipped:

```powershell
python -m pip install pytest
$env:TABULAR_EDITOR_PATH = "C:\Program Files (x86)\Tabular Editor\TabularEditor.exe"
python -m pytest
```
