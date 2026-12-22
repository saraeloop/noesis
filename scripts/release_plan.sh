#!/usr/bin/env bash
# Read-only with respect to Git. Python Semantic Release writes the changelog
# only in the disposable runner checkout. It never pushes or creates tags.
set -euo pipefail
# The workflow redirects this script's stdout to GITHUB_OUTPUT. Prevent
# semantic-release --print from also writing the current version on a no-op.
unset GITHUB_OUTPUT
previous=$(git tag --merged HEAD --list 'v[1-9]*' --sort=-version:refname | head -1)
if [[ -z "$previous" ]]; then
  # The archived 1.0.0 line is outside main's ancestry.
  version=$(python -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["tool"]["hatch"]["version"]["fallback-version"].removesuffix(".dev0"))')
elif [[ "$(git rev-parse "$previous^{commit}")" == "$(git rev-parse HEAD)" ]]; then
  version=${previous#v}
  if [[ "$previous" != v1.1.0 ]]; then
    semantic-release changelog
  fi
else
  version=$(semantic-release version --print)
  if [[ "v$version" == "$previous" ]]; then
    echo "No release-worthy changes since $previous" >&2
    exit 0
  fi
  semantic-release version --no-commit --no-tag --no-push --skip-build >&2
fi
[[ "$version" =~ ^[1-9][0-9]*\.[0-9]+\.[0-9]+$ ]]
awk -v tag="v$version" '/^## / { if (found) exit; found=($2 == tag); next } found { print }' CHANGELOG.md > NOTES.md
grep -q '[^[:space:]]' NOTES.md
cat >> NOTES.md <<'EOF'

## Install

```bash
uv add noesis-core
```
EOF
printf 'version=%s\nprevious=%s\n' "$version" "$previous"
