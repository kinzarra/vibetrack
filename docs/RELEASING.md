# Releasing VibeTrack

Versions follow [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

- **PATCH** (0.4.1): bug fixes only.
- **MINOR** (0.5.0): new features; existing data and commands keep working.
- **MAJOR** (1.0.0): a change that needs the user to do something.

The only place the version is written is `__version__` in
`src/vibetrack/__init__.py`; `pyproject.toml` reads it from there. The
dashboard's About page shows that version and the release notes from
`CHANGELOG.md`.

## Release steps

1. Bump the version in `src/vibetrack/__init__.py`:

   ```python
   __version__ = "0.5.0"
   ```

2. Add the entry at the top of `CHANGELOG.md` (newest first):

   ```markdown
   ## [0.5.0] - 2027-01-15
   _A short title for the release_

   ### Added
   - What a user can do now, in one plain sentence.

   ### Changed
   - What works differently.

   ### Fixed
   - What was broken and now works.
   ```

   Leave out the groups you do not need. Write for users, not about the code.

3. Run the tests and the secret scan:

   ```sh
   uv run pytest
   gitleaks git --redact --no-banner
   ```

4. Check the About page: `uv run vibetrack web`, open
   <http://127.0.0.1:7878/about>, see the new version, its date and the
   "What's new" list.

5. Commit, then make the public commit and tag with the script, and push:

   ```sh
   git add -A && git commit -m "Release 0.6.0"
   scripts/publish_release.sh 0.6.0
   git push origin public:main v0.6.0
   ```

   The public history is one commit per release, **each on top of the one
   before**: users update with `git merge --ff-only` to the new tag, so a
   release that does not descend from the previous one breaks every update.
   The script takes the last public release (`origin/main`) as the parent,
   puts the tree of your `main` in one commit, and signs the tag when you have
   a signing key. Never push your working `main` itself: it has every
   work-in-progress commit.

6. Create the GitHub release from the tag, with the changelog entry as the
   notes (the text between the `## [0.5.0]` heading and the next one):

   ```sh
   awk '/^## \[0.5.0\]/{f=1; next} /^## \[/{f=0} f' CHANGELOG.md > /tmp/notes.md
   gh release create v0.5.0 --title "VibeTrack 0.5.0" --notes-file /tmp/notes.md
   ```

## How users update

Within about 6 hours of the GitHub release, every user's dashboard shows a
banner with the new version, its notes (the release body) and **Update now**
(see "Updates" in the README). The check reads
`/repos/kinzarra/vibetrack/releases/latest`, so:

- the tag must be `vX.Y.Z` and `__version__` in that tag must be `X.Y.Z`
  (the update refuses a tag that carries another version);
- drafts and pre-releases are never offered;
- the tag must be on `main`: the update moves the user's branch to the tag
  fast-forward only.

By hand, or when the button cannot (local changes):

```sh
cd vibetrack
git pull
uv sync
uv run vibetrack install --wait
```

`vibetrack update` does the same as the button from the terminal. Runs that
were in progress are not lost: the scheduler restarts once they have
finished. A release that changes the LaunchAgent (the plist written by
`vibetrack install`) must say "run `vibetrack install`" in its notes: a soft
restart does not reload the plist.

After the update, the About link in the dashboard shows a dot until the About
page is opened once; the page lists what changed.

## Signing releases

Updates check the release tag's signature once `src/vibetrack/release_signers`
lists a key; until then they do not. To turn it on (once):

```sh
ssh-keygen -t ed25519 -f ~/.ssh/vibetrack_release -C "you@users.noreply.github.com"
git config user.signingkey ~/.ssh/vibetrack_release.pub
git config gpg.format ssh
echo "you@users.noreply.github.com $(cat ~/.ssh/vibetrack_release.pub)" >> src/vibetrack/release_signers
```

Commit `release_signers`, then sign every release tag: `git tag -s v0.6.0 -m "VibeTrack 0.6.0"`
instead of `git tag -a`. An update refuses a tag that is not signed by a listed key.
