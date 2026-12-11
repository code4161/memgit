# Security

## Reporting a vulnerability

Email codeforyou4161@gmail.com with details and steps to reproduce. Please allow a
reasonable window for a fix before public disclosure. There is no paid bounty; reporters
are credited in the release notes if they wish. The same contact is at
https://memgit.dev/.well-known/security.txt.

## How releases are published

Every release starts from an annotated version tag in this repository. Release tags
cannot be moved or deleted once pushed.

- PyPI, npm and the VS Code Marketplace are published by GitHub Actions in this
  repository, from the release tag. npm and the VS Code Marketplace use trusted
  publishing: GitHub proves the identity of the workflow run, and no publishing token is
  stored anywhere. Both publishing jobs run in a protected release environment.
- Each npm release of memgit-mcp carries a provenance statement that names the GitHub
  run and commit it was built from.
- The VS Code extension is scanned for known malicious code patterns before it is
  published, inside the same job.
- Third-party GitHub Actions are pinned to exact commits.
- Commits to main are signed.

## Checking what you installed

Compare the PyPI package with the hash PyPI publishes:

    pip download memgit==<version> --no-deps --no-binary :all:
    shasum -a 256 memgit-<version>.tar.gz

Check the npm package's signatures and provenance from a project that depends on it:

    npm audit signatures

The CHANGELOG lists what each release contains, and https://memgit.dev/security
describes how memgit protects stored memory.
