# Private package index on AWS: plan

Status: not started. Written on 2026-12-22 so the decision is not lost.

## Why

The first idea for distributing `pow-rag-mcp` inside the company was a private index on S3 and
CloudFront, rehearsed with `setup-pypi.bat` and a local pypiserver. The package is on public PyPI
now, so nothing depends on a private index today. A private index is still useful for builds that
must not be public and for machines that cannot reach PyPI.

## What already exists

- The index URL is a parameter: `setup_mcp_config.py --uvx --index-url` and
  `remote_mcp_setup.py --index-url`.
- The package and command names are declared once, `DIST_NAME` and `COMMAND_NAME` in
  `docker/defaults.env`, and `tests/deploy/test_package_names.py` checks them.
- The Docker image and volume names are parameters: `--image`, `--data-volume`, `IMAGE_NAME` and
  `DATA_VOLUME`.

## Steps

1. Choose CodeArtifact (recommended) or S3 + CloudFront. See *Private index on AWS* in
   `doc/PIP_INSTALL_GUIDE.md`.
2. Create the repository with an external connection to PyPI, publish `pow-rag-mcp` once, and
   check that its origin controls read `Publish: ALLOW` and `Upstream: BLOCK`.
3. Publish from CI: a release job gets a token and runs `uv publish` against the repository.
4. Install on a machine: get a token, run `uv tool install pow-rag-mcp` with the repository as
   index, then `remote_mcp_setup.py --index-url <repository> --stable`. Give uv the credentials
   through environment variables, never in `mcp.json` or in the repository.
5. Optional, Docker: push the image to Amazon ECR and let `setup-docker` pull it instead of
   building it.

## Open questions

- Who owns the AWS account and the IAM roles for publishing and for reading?
- Token renewal on developer machines: a token lasts 12 hours at most.
- Does the MCP server itself move to AWS (ECS with the HTTP transport)? That needs HTTP
  authentication first (item 1 of the evaluation).
