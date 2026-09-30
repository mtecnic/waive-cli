"""One answer to "what is this server's base URL".

It was written twice -- the config validator and discovery each had their own copy --
and neither stripped `/v1`. Every other tool writes an OpenAI-compatible server as
`http://localhost:11434/v1`, and the wires append `/v1/...` themselves, so pasting that
form produced `/v1/v1/models` and a 404 whose only hint was "not reachable yet".
"""

from __future__ import annotations


def normalise_address(address: str) -> str:
    """Turn ``host:port``, a bare host or a pasted ``.../v1`` URL into a base URL."""
    address = address.strip().rstrip("/")
    if address.lower().endswith("/v1"):
        address = address[: -len("/v1")]
    if not address.startswith(("http://", "https://")):
        address = f"http://{address}"
    return address
