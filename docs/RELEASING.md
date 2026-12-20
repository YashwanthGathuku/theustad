# Releasing TheUstad

How a version goes public. Everything on the branch is ready before step 1;
these are the owner's switches, in order.

## One-time setup

1. **PyPI account.** Sign in to <https://pypi.org> with two-factor
   authentication on.
2. **Trusted publisher on PyPI.** Account settings → Publishing → *Add a new
   pending publisher*:

   | Field | Value |
   |---|---|
   | PyPI project name | `theustad` |
   | Owner | `YashwanthGathuku` |
   | Repository name | `theustad` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   No token is created or stored anywhere; PyPI trusts the workflow's
   identity for this one project.
3. **The `pypi` environment on GitHub.** Repository → Settings →
   Environments → *New environment* `pypi`. Add yourself under *Required
   reviewers*, so no release reaches PyPI without your approval, and limit
   deployment to tags matching `v*`.
4. **Private vulnerability reporting.** Settings → Code security → enable
   *Private vulnerability reporting*. `SECURITY.md` tells reporters to use it.

## Each release

1. **Merge.** Review and merge the release pull request into `master`.
   Close the pull requests it supersedes.
2. **Make the repositories public** (first release only). Settings →
   General → Danger Zone → *Change visibility* → Public, for `theustad` and
   for `theustad-verify`.
3. **Tag.** On the merged `master`:

   ```bash
   git switch master && git pull
   git tag -a v1.2.0 -m "TheUstad 1.2.0"
   git push origin v1.2.0
   ```

   The tag must equal `v` + the version in `pyproject.toml`; the workflow
   refuses anything else.
4. **Approve.** The *Release* workflow runs the tests, builds, checks and
   smoke-tests the package, then waits for your approval on the `pypi`
   environment. Approve it and it publishes.
5. **GitHub release.** The workflow creates it after PyPI accepts the upload:
   the wheel and sdist, with the `CHANGELOG.md` section for the version as
   its notes. Check the release page.
6. **Check it from outside.**

   ```bash
   python3 -m venv /tmp/theustad-check
   /tmp/theustad-check/bin/pip install theustad==1.2.0
   /tmp/theustad-check/bin/theustad --version
   ```

7. **Replace old plugin copies.** A Claude Code plugin uploaded to your
   account before 1.1 keeps running its own hooks next to a newer copy. 1.1
   copies take a lock and judge each event once, but a 1.0 copy does not,
   so upload the 1.1 plugin or remove the old one.

## If something goes wrong

- **The workflow fails before publishing:** nothing reached PyPI. Fix on
  `master`, delete the tag (`git push origin :refs/tags/v1.2.0` and
  `git tag -d v1.2.0`), and tag again.
- **A bad version reached PyPI:** PyPI never lets a version number be reused.
  *Yank* it on PyPI (it stays installable only by exact pin), fix, bump to
  the next patch version, and release that.

## Licensing

TheUstad is under the PolyForm Shield License 1.0.0: any use except providing
a competing product. A license for anything Shield does not allow (a
competing product, or terms without the noncompete) is a separate agreement
you write and sign with each licensee; nothing in the repository grants one.
