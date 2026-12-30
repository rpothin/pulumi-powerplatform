# Contributing to pulumi-powerplatform

This guide explains how to propose ideas and how the owner develops and maintains the project.

## Project direction and contribution intake

This is an owner-maintained project. Use [Discussions](https://github.com/rpothin/pulumi-powerplatform/discussions) for questions, ideas, and early exploration. Use [Issues](https://github.com/rpothin/pulumi-powerplatform/issues) for actionable proposals; describe the problem, the expected outcome, and any relevant evidence so the owner can assess it.

Community implementation pull requests are not invited. The repository currently restricts pull request creation to collaborators, so people without collaborator access cannot open one directly; this access restriction is not a judgment on a proposal. Owner-authored and owner-authorized automated maintenance pull requests remain part of the project workflow, subject to the same restriction. Opening a discussion or issue does not commit the owner to implement a proposal.

Do not report security vulnerabilities in public Issues or Discussions. Use the repository's [private vulnerability reporting form](https://github.com/rpothin/pulumi-powerplatform/security/advisories/new) instead.

Follow the [Code of Conduct](CODE_OF_CONDUCT.md) in all project spaces.

The sections below document how the project is built and maintained. They are not an invitation to submit unsolicited implementation pull requests.

## Development Setup

```bash
# Clone the repository
git clone https://github.com/rpothin/pulumi-powerplatform.git
cd pulumi-powerplatform

# Install in development mode with all dev dependencies
pip install -e ".[dev]"
```

## Running Tests

```bash
python -m pytest tests/ -v
```

Tests are organized as:

- `test_<resource>.py` — check/diff validation for each resource handler
- `test_<resource>_crud.py` — create/read/update/delete with mocked SDK clients
- `test_get_<function>_invoke.py` — function/invoke tests with mocked SDK
- `test_provider.py` — schema validation tests

## Linting

```bash
ruff check provider/ tests/
```

## Project Structure

```
provider/rpothin_powerplatform/
├── provider.py              # Main provider (CRUD/invoke dispatch)
├── config.py                # Configuration resolution (args + env vars)
├── client.py                # SDK client factory (Azure Identity auth)
├── utils.py                 # Shared helpers (pv_str, etc.)
├── resources/               # Resource handlers (one file per resource)
│   ├── environment_group.py
│   ├── dlp_policy.py
│   └── ...
├── functions/               # Data source handlers (one file per function)
│   ├── get_environments.py
│   └── ...
└── raw_api/                 # Raw REST API for SDK gaps (see below)
    ├── __init__.py
    └── client.py
```

## Maintainer Reference: Adding a New Resource

1. **Create the handler** in `provider/rpothin_powerplatform/resources/my_resource.py`:
   - Implement `check()`, `diff()`, `create()`, `read()`, `update()` (or subset), `delete()`
   - Use `from rpothin_powerplatform.utils import pv_str as _pv_str` for the shared helper
   - Follow the pattern of existing resources (e.g., `environment_group.py`)

2. **Register in `provider.py`**:
   - Add a type token constant (e.g., `_MY_RESOURCE = "powerplatform:index:MyResource"`)
   - Import the handler class
   - Initialize it in `configure()` and add to `_handler_for_type()`

3. **Add to `schema.json`**:
   - Define the resource under `resources` with `inputProperties`, `properties`, and `requiredInputs`

4. **Add an SDK class** in `sdk/python/rpothin_powerplatform/my_resource.py`:
   - Extend `pulumi.CustomResource`
   - Use `Optional[str] = None` for constructor parameters
   - Export from `__init__.py`

5. **Add an example** in `examples/my_resource/__main__.py`

6. **Add tests**:
   - `tests/test_my_resource.py` for check/diff
   - `tests/test_my_resource_crud.py` for create/read/update/delete with mocked SDK

## Handling SDK Gaps — The `raw_api/` Pattern

The `powerplatform-management` SDK does not cover all Power Platform REST APIs.
Known gaps include:

- **Environment creation** — not yet available in the SDK
- **Environment update** — properties and settings
- **Tenant Settings** — global tenant configuration
- **Solution Management** — solution import/export
- **Data Records** — Dataverse CRUD operations

For these cases, use the `raw_api/` module which provides direct HTTP access via
the Kiota `HttpxRequestAdapter`. This reuses the same authentication and transport
as the SDK:

```python
from rpothin_powerplatform.raw_api import RawApiClient

raw = RawApiClient(self._client.adapter)
result = await raw.request("GET", "/providers/Microsoft.BusinessAppPlatform/environments")
```

The `RawApiClient` is currently a scaffold — it will be fully implemented when the
first resource requires raw REST access (e.g., Environment creation).

## Known Limitations

- **DLP Policy delete**: The SDK does not expose a direct DELETE endpoint for
  rule-based policies. The provider works around this by deleting each rule set
  individually. A future version may use `raw_api/` for direct deletion.

- **Retry logic**: HTTP 429 and 5xx errors are retried automatically via
  `retry_with_backoff` in `utils.py`. Use it for all SDK/API calls in
  resource handlers.

## CI/CD

The GitHub Actions CI pipeline runs on every push and PR:

- **Lint**: `ruff check` on provider and test code
- **Test**: `pytest` across Python 3.10, 3.11, 3.12
- **Schema validation**: Structural checks on `schema.json`
- **SDK sync**: When a PR changes `schema.json`, SDK generation checks the PR
  head. If regeneration produces changes, download the `regenerated-sdk-patch`
  artifact, run `git apply --index sdk.patch` on the PR branch, review and
  include the result in the schema-change commit as described in `AGENTS.md`,
  then push the PR branch. The workflow never pushes to a branch.
  The separate `sdk-sync-check` verifies the committed SDKs.

## Releasing

Releases use `.github/workflows/release.yaml` in two stages. Don't rename the
workflow file or the `pypi`, `npmjs`, `nuget` and `maven` environments: registry
trusted publishing is bound to them.

1. **Build** (no tag, release or publish):

   ```bash
   gh workflow run release.yaml --ref main -f mode=build -f version=vX.Y.Z
   ```

   The build fails if the version already exists as a tag or on any registry. It
   builds each provider archive on a native runner (`ubuntu-latest`,
   `ubuntu-24.04-arm`, `macos-15-intel`, `macos-latest`, `windows-latest`), rejects
   native binaries for the wrong platform, and smoke-tests each extracted archive
   with `pulumi package get-schema`. It also builds every SDK package, inspects
   all packages for local config, test data and tenant identifiers, and uploads a
   `release-bundle` artifact with a checksum manifest. The run summary shows the
   publish command.

2. **Publish** the verified build (dispatch from `main`):

   ```bash
   gh workflow run release.yaml --ref main -f mode=publish -f version=vX.Y.Z -f build_run_id=<build run ID>
   ```

   Publish mode checks the build run and its checksums, confirms the built commit
   is on `main`, then tags that commit and publishes exactly those packages. Each
   registry job still waits for its environment approval. Re-running a single
   failed publish job is safe: each skips a version that is already published.

> [!NOTE]
> Linux ARM64 provider archives ship without the authentication broker
> (`pymsalruntime` has no Linux ARM64 wheels). The provider doesn't use brokered
> authentication; client secret and `DefaultAzureCredential` work as on other
> platforms. `scripts/release-artifacts.py` builds the archives locally with the
> same checks.

## Dependency Version Notes

### .NET (`sdk/dotnet/Rpothin.Powerplatform.csproj`)

The `Pulumi` NuGet package and the `@pulumi/pulumi` npm package are published on
independent schedules. Before bumping the lower bound of the `Pulumi` NuGet
`PackageReference`, verify that the target version is available on
[nuget.org/packages/Pulumi](https://www.nuget.org/packages/Pulumi) — a version
that exists for npm may not yet be published to NuGet.
