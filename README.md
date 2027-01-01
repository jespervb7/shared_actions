# shared_actions

Reusable GitHub Actions building blocks for my repositories.

| Component | Type | Purpose |
|---|---|---|
| [`powerbi-bpa`](powerbi-bpa/action.yml) | Composite action | Runs Tabular Editor 2's Best Practice Analyzer (BPA) on Power BI semantic models |
| [`powerbi-bpa.yml`](.github/workflows/powerbi-bpa.yml) | Reusable workflow | Wraps `powerbi-bpa` in a ready-made Windows job |
| [`bpa-check`](bpa-check/README.md) | Composite action | Runs BPA with the calling repository's own rules, general or per model |
| [`bpa-check.yml`](.github/workflows/bpa-check.yml) | Reusable workflow | Wraps `bpa-check` in a ready-made Windows job |

## Power BI Best Practice Analyzer

Finds every `*.SemanticModel` folder (PBIP, TMDL `definition/` or
`model.bim`) in the calling repository and runs the BPA ruleset on it
with Tabular Editor 2. The log has a collapsed setup group, then one
group per model whose title shows the result:

```
▶ Setup: ruleset general_ruleset.json (66 rules), 2 models
▶ ✅ Sales: 0 errors, 3 warnings, 1 info
▶ ❌ Finance: 2 errors, 1 warning, 0 info
INFO: BPA summary (Tabular Editor 2.29.0): 1 passed, 1 failed.
```

- A report is written to the run's **Summary** page: a table with the
  counts per model and a collapsible list of violated rules per model.
- Rule violations appear as `::warning::` / `::error::` annotations.
- The run fails if any model has an error-level violation (severity 3),
  can't be loaded, or Tabular Editor fails. Warnings don't fail it.
- Tabular Editor is downloaded (portable build) on the runner when it
  isn't installed. Locally it is never installed; install it by hand.
- Rules saved in a model's own annotations are applied on top of the
  ruleset.

### Option 1: reusable workflow (one job, least setup)

```yaml
name: Best Practice Analyzer
on:
  pull_request:
    paths: ["**/*.SemanticModel/**"]

jobs:
  bpa:
    uses: jespervb7/shared_actions/.github/workflows/powerbi-bpa.yml@v1
    with:
      path: src          # optional
```

The workflow picks `windows-latest` and checks out your repository for
you.

### Option 2: composite action (add it to your own job)

```yaml
jobs:
  bpa:
    runs-on: windows-latest   # required: Tabular Editor 2 is Windows-only
    steps:
      - uses: actions/checkout@v6
      - uses: jespervb7/shared_actions/powerbi-bpa@v1
        with:
          path: src          # optional
```

Use this when you want your own steps before or after the analysis.

### Inputs (both options)

| Input | Default | Description |
|---|---|---|
| `path` | `.` | A `*.SemanticModel` folder, or a folder to search for them |
| `ruleset` | bundled general ruleset | Your own ruleset JSON, relative to your repository root |
| `tabular-editor-download-url` | latest release | Pin a Tabular Editor 2 portable zip, e.g. `https://github.com/TabularEditor/TabularEditor/releases/download/2.29.0/TabularEditor.Portable.zip` |
| `python-version` | empty | Python for `actions/setup-python`; empty uses the Python already on the runner |
| `runs-on` | `windows-latest` | Reusable workflow only: the Windows runner label |

### Running locally

The script only uses the Python standard library. With Tabular Editor 2
installed, run it from the root of the repository to analyze:

```powershell
python C:\path\to\shared_actions\powerbi-bpa\run_bpa.py --path src
```

Environment variables (optional):

| Variable | Purpose |
|---|---|
| `TABULAR_EDITOR_PATH` | `TabularEditor.exe` or its folder, if it isn't on `PATH` or in Program Files |
| `TABULAR_EDITOR_DOWNLOAD_URL` | Portable zip to install in CI (set by the action input) |
| `BPA_PATH` / `BPA_RULESET` | Defaults for `--path` / `--ruleset` (set by the action inputs) |

## Versioning

Releases follow [semantic versioning](https://semver.org/). One version
covers the whole repository. Callers choose how to pin it:

| Reference | What the caller gets |
|---|---|
| `@v1` | The newest `v1.x.x`: fixes and new features, no breaking changes |
| `@v1.0.0` | Exactly that version |

For an exact version, call the action itself
(`jespervb7/shared_actions/bpa-check@v1.0.0`). The reusable workflows
always run the newest `v1` action, also when called with `@v1.0.0`.

### Release a version

1. Merge the change into `main`.
2. Pick the version: raise the last number for a fix, the middle one for
   a new optional input or feature, and the first one for a breaking
   change. A ruleset change that turns passing builds red is breaking.
3. Run the [Release workflow](https://github.com/jespervb7/shared_actions/actions/workflows/release.yml)
   on `main` with that version, e.g. `v1.0.1`. It creates the tag and
   moves the major tag to it.

Before a new major version, change the `@v1` references in
[`powerbi-bpa.yml`](.github/workflows/powerbi-bpa.yml) and
[`bpa-check.yml`](.github/workflows/bpa-check.yml) to the new one. The
release fails if one is left. Repositories on `@v1` stay there until they
change their reference.

## Private repository access

If this repository is private, allow other repositories to use it:
**Settings → Actions → General → Access → Accessible from repositories
owned by the user**. Public repositories need no setup.
