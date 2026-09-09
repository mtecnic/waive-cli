#!/bin/sh
# Tag the current commit, and print the push command rather than running it.
# Called from the release-checklist skill as `sh scripts/tag.sh <version>`.
set -e

version=$1
if [ -z "$version" ]; then
    echo "usage: sh scripts/tag.sh <version>" >&2
    exit 2
fi

git tag -a "v$version" -m "release $version"
echo "tagged v$version - push it yourself with: git push origin v$version"
