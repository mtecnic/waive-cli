"""The stage the writer owns. Empty until the design above it is approved."""

UNITS = {"s": 1, "m": 60, "h": 3600}


def parse_duration(text):
    raise NotImplementedError(text)
