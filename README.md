# shared_actions

Reusable GitHub Actions building blocks for my repositories.

| Component | Type | Purpose |
|---|---|---|
| [`bpa-check`](bpa-check/README.md) | Composite action | Runs Tabular Editor 2's Best Practice Analyzer (BPA) on Power BI semantic models, with the calling repository's own rules |
| [`bpa-check.yml`](.github/workflows/bpa-check.yml) | Reusable workflow | Wraps `bpa-check` in a ready-made Windows job |

## Versioning

Releases follow [semantic versioning](https://semver.org/). One version
covers the whole repository. Callers choose how to pin it:

| Reference to an action | What the caller gets |
|---|---|
| `bpa-check@v1` | The newest `v1.x.x`: fixes and new features, no breaking changes |
| `bpa-check@v1.0.0` | Exactly that version |

The tags only pin the actions. The reusable workflows run the action from
`main`, whichever tag the caller uses, so their callers get each change
as soon as it is merged. Only the workflows in `v1.0.0` still run the
`v1` action. To stay on a released version, call the action itself.

### Release a version

1. Merge the change into `main`.
2. Pick the version: raise the last number for a fix, the middle one for
   a new optional input or feature, and the first one for a breaking
   change. A ruleset change that turns passing builds red is breaking.
3. Run the [Release workflow](https://github.com/jespervb7/shared_actions/actions/workflows/release.yml)
   on `main` with that version, e.g. `v1.0.1`. It creates the tag and
   moves the major tag to it.

Callers of an action at `@v1` stay there after a new major version, until
they change their reference.

## Private repository access

If this repository is private, allow other repositories to use it:
**Settings → Actions → General → Access → Accessible from repositories
owned by the user**. Public repositories need no setup.
