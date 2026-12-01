#!/bin/sh
# Make the public commit and tag for a release, without pushing.
#
#   scripts/publish_release.sh 0.6.0
#
# The public history is one commit per release, each on top of the one
# before: users update with `git merge --ff-only` to the new tag, so a release
# that does not descend from the previous one breaks every update. The commit
# carries the tree of `main` as it is (commit everything first) and is signed
# with your release key when one is configured (see docs/RELEASING.md).
set -eu
version="${1:?usage: scripts/publish_release.sh X.Y.Z}"
tag="v$version"
cd "$(git rev-parse --show-toplevel)"

grep -q "__version__ = \"$version\"" src/vibetrack/__init__.py \
  || { echo "src/vibetrack/__init__.py is not at $version" >&2; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "commit your changes first" >&2; exit 1; }
git rev-parse -q --verify "refs/tags/$tag" >/dev/null && { echo "tag $tag exists" >&2; exit 1; }

git fetch -q origin 2>/dev/null || true
if git rev-parse -q --verify refs/remotes/origin/main >/dev/null; then
  parent="-p refs/remotes/origin/main"
  echo "on top of the last public release: $(git log -1 --format='%h %s' refs/remotes/origin/main)"
else
  parent=""
  echo "the first public release (origin has no main yet)"
fi

email="$(git config user.email)"
# shellcheck disable=SC2086
commit="$(git commit-tree "main^{tree}" $parent -m "VibeTrack $version")"
git branch -f public "$commit"
if git config user.signingkey >/dev/null; then
  git tag -s "$tag" -m "VibeTrack $version" "$commit"
else
  git tag -a "$tag" -m "VibeTrack $version" "$commit"
  echo "note: the tag is not signed (no user.signingkey); see docs/RELEASING.md"
fi
echo "public commit $commit by $email, tag $tag"
echo "check it, then publish:"
echo "  git push origin public:main $tag"
