"""The file the plan in this example is about. No retries, no timeout, on purpose."""

from urllib.request import urlopen


def fetch(url):
    """Return the body at `url` as text."""
    with urlopen(url) as response:
        return response.read().decode("utf-8")
