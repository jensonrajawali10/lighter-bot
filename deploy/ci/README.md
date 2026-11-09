# CI workflow (parked here until Jenson enables it)

`github-actions-ci.yml` runs the offline test suite on Ubuntu and Windows (Python 3.12), proves the lighter-sdk signer
loads on Linux, and runs the dYdX adapter against the real official client (built from dYdX's GitHub at a pinned
commit; offline, no keys, nothing broadcast).

It is parked outside `.github/workflows/` because GitHub refuses workflow files pushed with the current CLI token: the
token lacks the `workflow` scope. To turn CI on, either:

- run `gh auth refresh -h github.com -s workflow` yourself (a browser approval), then move the file to
  `.github/workflows/ci.yml` and push; or
- create `.github/workflows/ci.yml` in the GitHub web editor with this file's content.

Each push to `mainnet-ready` or `master` then runs it (about 10-15 runner minutes; Windows minutes count double on
private repos).
