"""Tests over the `examples/` library.

`examples/` is data: README files with tagged fenced blocks plus the files they show.
The static guards in `test_corpus.py` walk every example; each topic's own module
executes the README's `run` blocks through the CLI with a scripted model. Nothing under
`examples/` imports `waive` -- see `corpus.py`.
"""
