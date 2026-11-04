# Waive in GitHub Actions

`action.yml` at the root of this repository runs Waive in a workflow. It installs Waive
with `uv`, writes your `~/.ramp/config.yaml` from the `config` input, and runs one of
three commands. Your model server must be reachable from the runner -- a self-hosted
runner on the same network as your vLLM or llama.cpp box is the usual setup; a hosted
provider (`waive providers add openrouter`) works from GitHub's runners.

## A task

```yaml
- uses: actions/checkout@v4
- uses: mtecnic/waive-cli@<commit-sha>
  id: waive
  with:
    prompt: "Update the changelog for the last three commits"
    until: "python -m pytest -q"
    config: |
      providers:
        - name: box
          url: http://10.0.0.5:8000
      model:
        default: box/qwen3-coder
- run: echo "${{ steps.ramp.outputs.outcome }}"
```

## Review every pull request

```yaml
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  review:
    runs-on: self-hosted
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: mtecnic/waive-cli@<commit-sha>
        with:
          command: review
          base: origin/${{ github.base_ref }}
          post: "true"
          fail-on: high
        env:
          GH_TOKEN: ${{ github.token }}
```

The review runs in plan mode: the agent can read the repository to check a hunk, and
can change nothing. Findings come back as validated JSON; `post` sends them as one
review with an inline comment per finding that names a line.

## Fix a failing run

```yaml
- run: python -m pytest -q 2>&1 | tee test.log
  continue-on-error: true
  id: tests
- if: steps.tests.outcome == 'failure'
  uses: mtecnic/waive-cli@<commit-sha>
  with:
    command: fix-ci
    log-file: test.log
    until: "python -m pytest -q"
```

`fix-ci` runs in `auto` mode by default. With bubblewrap on the runner
(`sudo apt-get install -y bubblewrap`), the model's commands run sandboxed; GitHub's
Ubuntu 24.04 images restrict unprivileged user namespaces, so check `waive doctor`.

## Outputs

`outcome` (`ok` · `error` · `iteration_limit` · `cancelled`), `text` (the final answer,
or the review as a list), `files-changed` (one per line). The step's exit status is
Waive's: non-zero on an error, a missed `until`, or a review at or above `fail-on`.
