#!/usr/bin/env bash
# Fail unless VERSION (vX.Y.Z) is new: newer than the latest GitHub release, with
# no Git tag and no published package on PyPI, npm, NuGet, the Go proxy or Maven Central.
# Requires GH_TOKEN and GITHUB_REPOSITORY.
set -euo pipefail

VERSION="${1:?usage: check-release-version.sh vX.Y.Z}"
REPO="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"

if ! [[ "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "::error::Version '$VERSION' does not match the required format vX.Y.Z (e.g. v0.1.0)"
  exit 1
fi
PLAIN="${VERSION#v}"

LATEST=$(gh release list --repo "$REPO" --limit 1 --json tagName --jq '.[0].tagName // ""')
if [ -n "$LATEST" ]; then
  HIGHEST=$(printf '%s\n%s\n' "${LATEST#v}" "$PLAIN" | sort -V | tail -n1)
  if [ "$HIGHEST" != "$PLAIN" ] || [ "${LATEST#v}" = "$PLAIN" ]; then
    echo "::error::New version '$VERSION' must be greater than the latest release '$LATEST'"
    exit 1
  fi
fi

for TAG in "$VERSION" "sdk/go/powerplatform/$VERSION"; do
  if gh api "repos/$REPO/git/ref/tags/$TAG" --silent 2>/dev/null; then
    echo "::error::Tag '$TAG' already exists"
    exit 1
  fi
done

FAILED=0
check_absent() {
  local registry="$1" url="$2" code
  code=$(curl -sS -L -o /dev/null -w '%{http_code}' --max-time 30 "$url" || echo "000")
  case "$code" in
    200) echo "::error::$VERSION is already published on $registry"; FAILED=1 ;;
    404|410) echo "$registry: $PLAIN not published" ;;
    *) echo "::error::Could not confirm $registry state (HTTP $code)"; FAILED=1 ;;
  esac
}

check_absent PyPI "https://pypi.org/pypi/rpothin-powerplatform/$PLAIN/json"
check_absent npm "https://registry.npmjs.org/@rpothin%2Fpowerplatform/$PLAIN"
check_absent NuGet "https://api.nuget.org/v3-flatcontainer/rpothin.powerplatform/$PLAIN/rpothin.powerplatform.nuspec"
check_absent "Go proxy" "https://proxy.golang.org/github.com/rpothin/pulumi-powerplatform/sdk/go/powerplatform/@v/$VERSION.info"
check_absent "Maven Central" "https://repo.maven.apache.org/maven2/io/github/rpothin/powerplatform/$PLAIN/powerplatform-$PLAIN.pom"

exit "$FAILED"
