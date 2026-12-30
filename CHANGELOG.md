# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Documentation

#### Documented the Entra ID directory role required by `getDlpPolicies`

Re-testing the four new AVM component resources and three new invoke
functions from v0.4.0/v0.4.1 across the
[`rpothin/pulumi-powerplatform-test`](https://github.com/rpothin/pulumi-powerplatform-test)
harness's 5-language matrix surfaced a `403 Forbidden` on
`powerplatform:index:getDlpPolicies` — even after the api-version fix in
#80 — using a service principal that worked fine for every other operation
in the provider, including full `DlpPolicy` CRUD, `getSecurityRoles`, and
`getDlpPolicyMigrationConfig`.

Root cause: `getDlpPolicies` calls the governance API's tenant-wide "list
all DLP policies" endpoint, which — unlike every other DLP-related
operation, all of which operate on a single policy by ID — requires the
service principal's Azure AD app registration to hold the **Power Platform
Administrator** Microsoft Entra ID directory role as an active assignment.
Simply registering the app via `pac admin application register` (which the
existing "Prerequisites" section implicitly assumed was sufficient) does
not grant this. This was confirmed live: granting the role resolved the
403 immediately, with a full green re-run across all 132 CI jobs
([run 30183032568](https://github.com/rpothin/pulumi-powerplatform-test/actions/runs/30183032568)).

`docs/installation-configuration.md` now documents this requirement
explicitly, including how it differs from a standard application-user
registration and how to grant it. This is a documentation-only change;
no provider code or schema changed.

### Fixed

#### Provider archives for Windows, macOS and Linux ARM64 contained Linux x86-64 binaries

Every provider archive was built on one Linux x86-64 runner, so the Windows,
macOS and Linux ARM64 archives bundled native dependencies that can't load on
those platforms. Each archive is now built on a native runner, checked for
mismatched binaries, and smoke-tested with the Pulumi CLI before release.

Linux ARM64 archives now ship without the authentication broker, which has no
Linux ARM64 build. The provider never uses brokered authentication; client
secret and `DefaultAzureCredential` authentication are unchanged.

The release workflow now builds and verifies all artifacts before creating a tag
or publishing, then publishes exactly the verified packages.

The archives' `venv/bin/python3` launcher no longer resolves to itself when Pulumi
puts it first on `PATH`. Previously this caused endless recursion when Pulumi
started the provider on macOS.

#### Pulumi Registry schema version

The root schema no longer declares a placeholder version, allowing the Pulumi
Registry to use the release version when publishing future provider releases.
Release archives no longer rewrite the schema; provider and SDK package versions
continue to be set from the release tag.

#### AVM components (`ResEnvironment`, `ResDlpPolicy`, `ResTenantSettings`, `ResDeploymentPipeline`): every `pulumi preview`/dry-run crashed with `Unsupported value type: ... Computed`

Immediately after the fix above (released as v0.4.3) resolved the child-resource
dispatch bug, live end-to-end component tests in the
[`rpothin/pulumi-powerplatform-test`](https://github.com/rpothin/pulumi-powerplatform-test)
harness repo surfaced a second, distinct crash
([CI run 30142354558](https://github.com/rpothin/pulumi-powerplatform-test/actions/runs/30142354558)):
every `pulumi preview` (and the dry-run pass inside every `pulumi up`) for
`ResEnvironment` failed with `Unexpected <class 'Exception'>: Unsupported value
type: <class 'pulumi.provider.experimental.property_value.Computed'>` while the
provider server marshaled `ConstructResponse.state`.

`construct_bridge.py`'s `_output_to_pv()` represented an unknown component
output (e.g. a child resource's `id`, and anything derived from it such as
`resourceId`, which is *always* unknown during preview) as
`PropertyValue(Computed(), ...)`. That construction itself is valid —
`PropertyValue.__init__`, `PropertyValue.type`, and the SDK's own
`PropertyValue.computed()` static constructor all accept/produce a bare
`Computed()` value — but `PropertyValue.marshal()` has no branch for
`Computed` in its nested `marshal_value()` helper; it falls through to
`raise ValueError(f"Unsupported value type: {type(value)}")`. This is a
genuine gap in the installed `pulumi==3.230.0` Python SDK (confirmed still
present on the `pulumi/pulumi` `master` branch as of this writing, so bumping
the pinned `pulumi` dependency would not have helped), not a misuse on our
part. Since `ConstructResponse.state` is marshaled via
`PropertyValue.marshal_map()` on every real `construct()` RPC call, this made
the bug 100%-reproducible on every preview for all four AVM components, in
every language, because they all share this `construct_bridge.py` plumbing.

`_output_to_pv()` now represents an unknown output using
`pulumi.runtime.rpc.UNKNOWN` — the same well-known sentinel GUID string
(`"04da6b54-80e4-46f7-96ec-b56ff0331ba9"`) that Pulumi's classic
(non-experimental) marshaling path has always used to tell the engine "this
value is computed" — wrapped in an ordinary string `PropertyValue`, instead of
a bare `Computed()`. A plain string marshals successfully today and produces
the same wire representation the engine already knows how to interpret as
unknown, regardless of which SDK-side code path produced it. The input
direction (`pv_to_input`, which still legitimately handles `Computed()`
values arriving from the engine) is unaffected and unchanged.

Only `res-environment` failed so far in the harness repo's CI; the other
three components (`ResDlpPolicy`, `ResTenantSettings`,
`ResDeploymentPipeline`) share the exact same `construct_bridge.py` output
plumbing and should be fixed by this same change, but that has not yet been
confirmed via a live/dry preview run of those specific components.

#### `getDlpPolicies`, `getDlpPolicyMigrationConfig`, and the `DlpPolicy` resource's governance API calls failed with real HTTP 400 "The query parameters are invalid"

Confirmed in live end-to-end CI (all 5 language SDKs) against v0.4.3, calling
`getDlpPolicies` with zero inputs (per its contract — no required inputs):

```
Provider[...].Invoke(powerplatform:index:getDlpPolicies) failed: Unexpected <class 'RuntimeError'>: getDlpPolicies failed with status 400: The server returned an unexpected status code and no error class is registered for this code 400. Response body: unavailable
```

The Power Platform governance `ruleBasedPolicies`/`ruleSets` REST API requires
an explicit `api-version` query parameter on every call — confirmed via the
[official Microsoft Learn docs](https://learn.microsoft.com/en-us/rest/api/power-platform/governance/rule-based-policies/list-rule-based-policies),
which document `2024-10-01` as the only valid value. `get_dlp_policies.py`
called the underlying kiota-generated `governance.rule_based_policies.get()`
method with no query parameters at all, so the service rejected every call
with a 400. The same root cause was also present (though never previously
exercised live, since a separate `pulumi preview`-blocking bug crashed every
preview before real apply-time CRUD could run) in
`get_dlp_policy_migration_config.py` and in every governance call made by the
`DlpPolicy` resource (`create`/`read`/`update`/`delete`).

All governance/DLP call sites now build an explicit `RequestConfiguration`
with `api_version="2024-10-01"`, matching the existing convention already used
by `get_apps.py`, `get_connectors.py`, and `get_environments.py`.

Separately, the error-handling code in all three files referenced a
`response_body` attribute that does not exist on `kiota_abstractions.APIError`
(it only has `message`/`response_status_code`/`response_headers`) — for
status codes with no registered error class (like this endpoint's 400),
kiota's `HttpxRequestAdapter.throw_failed_responses()` never reads the raw
response body at all, so it is genuinely unavailable through this SDK code
path. Error messages now surface `response_headers` instead (e.g. a
correlation/request ID), which is real diagnostic information actually
captured by the SDK.

Discovered via live end-to-end component tests in the same
`rpothin/pulumi-powerplatform-test` harness repo, re-run against v0.4.3 after
PR #78.

#### AVM components (`ResEnvironment`, `ResDlpPolicy`, `ResTenantSettings`, `ResDeploymentPipeline`): child-resource CRUD dispatch failed with `NotImplementedError`

`PowerPlatformProvider._handler_for_type()` did an exact dict lookup against
plain resource-type tokens (e.g. `powerplatform:index:Environment`). This
works for top-level custom resources, but the four AVM components run their
entire `construct()` server-side and internally instantiate plain child
custom resources (e.g. `Environment`, `DlpPolicy`, `TenantSettings`,
`DataRecord`, `PipelineSharing`). When the engine round-trips those children
back into the same provider process for Check/Diff/Create/Read/Update/Delete,
it reports a composite, `$`-joined qualified type —
`ParentComponentToken$ChildResourceToken` (e.g.
`powerplatform:components:ResEnvironment$powerplatform:index:Environment`) —
instead of the plain child token, because `CreateRequest.type` (and its
Check/Diff/Read/Update siblings) derive from the request URN via Pulumi's
`_extract_type()` helper, which — unlike `pulumi.urn._parse_urn` — does not
strip the qualified-type prefix. The dict lookup on that composite string
always missed, so `create()`/`update()`/`delete()` raised
`NotImplementedError(f"... not implemented for resource type: {request.type}")`
immediately on every `pulumi preview`/`pulumi up`, breaking all four
components in every language SDK.

`_handler_for_type()` now normalizes the incoming type by taking the last
`$`-delimited segment (`resource_type.rsplit("$", 1)[-1]`) before doing the
lookup — mirroring the same convention Pulumi's own SDK uses in
`pulumi.urn._parse_urn`. Since `check`, `diff`, `create`, `read`, `update`,
and `delete` all route through `_handler_for_type()`, this single fix
restores correct dispatch across the board for both plain and composite
tokens.

Discovered via live end-to-end component tests in the separate
[`rpothin/pulumi-powerplatform-test`](https://github.com/rpothin/pulumi-powerplatform-test)
harness repo
([CI run 30140749814](https://github.com/rpothin/pulumi-powerplatform-test/actions/runs/30140749814)),
which failed identically across the Python, TypeScript, Go, .NET, and Java
SDK matrix jobs for `ResEnvironment` and `ResDlpPolicy` — a systemic,
100%-reproducible bug affecting v0.4.0/v0.4.1 and current `main`, not a
flaky or environment-specific failure.

### Added

#### Node.js SDK: `./components` subpath export

`sdk/nodejs/package.json` now declares an `exports` map so the component
resources can be imported directly from a `components` subpath, in addition
to the existing full-package import:

```ts
// New: deep import
import { ResEnvironment } from "@rpothin/powerplatform/components";

// Still works: full-package import
import * as pp from "@rpothin/powerplatform";
pp.components.ResEnvironment;
```

This is purely additive — the `main`/`types` root entry points are
unchanged, so existing imports of `@rpothin/powerplatform` continue to work
without modification.

> [!NOTE]
> `scripts/normalize-nodejs-sdk.py` now injects this `exports` field into the
> generated `sdk/nodejs/package.json` alongside the existing `main`/`types`/
> `files` fields, so it survives future SDK regeneration.

## [0.4.1] — Backward-compatibility patch for v0.4.0

### Fixed

#### `EnvironmentDataverseArgs` backward-compatibility alias restored

`sdk/python/rpothin_powerplatform/_inputs.py` now re-exports
`EnvironmentDataverseArgs` and `EnvironmentDataverseArgsDict` as aliases for
`DataverseArgs` and `DataverseArgsDict` respectively.

Code that was using the pre-v0.4.0 name continues to work without any changes:

```python
# Still works in v0.4.1+
dataverse_block = pp.EnvironmentDataverseArgs(
    currency_code="USD",
    language_code=1033,
    ...
)
```

### Migration guide for `get_*` invoke functions (breaking change from v0.4.0)

The five `get_*` invoke functions (`get_environments`, `get_connectors`,
`get_apps`, `get_flows`, `get_data_records`) now return **typed result objects**
instead of plain dicts. This is standard Pulumi SDK behavior; property access
replaces subscript access:

| Function | Old pattern (broken since v0.4.0) | New pattern |
|---|---|---|
| `get_environments()` | `result["environments"]` | `result.environments` |
| `get_connectors()` | `result["connectors"]` | `result.connectors` |
| `get_apps()` | `result["apps"]` | `result.apps` |
| `get_flows()` | `result["flows"]` | `result.flows` |
| `get_data_records()` | `result.value["records"]` | `result.records` |

Example migration:

```python
# Before (v0.3.x / hand-maintained SDK)
result = await get_environments()
envs = result["environments"]

# After (v0.4.0+ / generated SDK)
result = await get_environments()
envs = result.environments
```

For `get_data_records`, the `.value` wrapper no longer exists:

```python
# Before
result = await get_data_records(environment_id=..., entity_collection=...)
records = result.value["records"]

# After
result = await get_data_records(environment_id=..., entity_collection=...)
records = result.records
```

---

## [Unreleased — v0.4.0 changes]

### Added
- **Component Resources** (AVM-aligned multi-language Pulumi component resources):
  - `ResEnvironment` (`powerplatform:components:ResEnvironment`): composes `Environment`, `ManagedEnvironment`, `EnvironmentSettings`
  - `ResDlpPolicy` (`powerplatform:components:ResDlpPolicy`): composes `DlpPolicy`
  - `ResTenantSettings` (`powerplatform:components:ResTenantSettings`): composes `TenantSettings`
  - `ResDeploymentPipeline` (`powerplatform:components:ResDeploymentPipeline`): composes `DataRecord` instances for pipeline, stages, and team membership; links dev environment via `PipelineSharing`
- **New resources**: `DataRecord`, `TenantSettings`, `ManagedEnvironment`, `EnvironmentSettings`, `PipelineSharing`, `EnterprisePolicyLink`, `AdminManagementApplication`, `EnvironmentApplicationAdmin`
- **New functions**: `getDlpPolicies`, `getDlpPolicyMigrationConfig`, `getSecurityRoles`
- Component resource examples in `examples/components/`
- Schema merge tooling (`scripts/merge_schema.py`) for embedding component schemas into the provider schema

### Removed
- `PocComponent` proof-of-concept scaffold (replaced by real component implementations)

### Breaking Changes

#### Python SDK now schema-generated (Phase 1 — Option G)

The `sdk/python/` package is now fully generated from `schema.json` by
`pulumi package gen-sdk` and must not be edited by hand. Regenerate it with
`bash scripts/regen-sdks.sh` after any `schema.json` change.

**Renamed types** — the generated SDK uses shorter, module-qualified names:

| Before (hand-maintained) | After (generated) | Location |
|---|---|---|
| `rpothin_powerplatform.environment.EnvironmentDataverse` | `rpothin_powerplatform.outputs.Dataverse` | `outputs.py` |
| `rpothin_powerplatform.environment.EnvironmentDataverseArgs` | `rpothin_powerplatform._inputs.DataverseArgs` | `_inputs.py` |

Migration in existing code:

```python
# Before
from rpothin_powerplatform.environment import EnvironmentDataverse, EnvironmentDataverseArgs

# After
from rpothin_powerplatform.outputs import Dataverse as EnvironmentDataverse
from rpothin_powerplatform._inputs import DataverseArgs as EnvironmentDataverseArgs
```

**`ProviderArgs` no longer accepts constructor arguments** — the old
hand-maintained SDK had `tenant_id`, `client_id`, and `client_secret` as
constructor parameters on `ProviderArgs`. This was inconsistent with how Pulumi
providers work: credentials are always resolved via Pulumi config keys (or
environment variables), not via SDK constructor arguments. The generated
`ProviderArgs` class is now empty (no constructor args). Provider credentials are
accessed as module-level properties via the `config` sub-package:

```python
import rpothin_powerplatform as pp

# Access provider config values (read-only, from pulumi config or env vars)
print(pp.config.client_id)
print(pp.config.tenant_id)
```

**New runtime dependencies** — the generated `_utilities.py` requires `parver`
and `semver` at import time. These packages are declared in the root
`pyproject.toml` dev extras and are installed automatically when running
`pip install -e ".[dev]"` for development and testing.
