"""Normalise the operator's proxy env before any client is built.

httpx cannot parse a bracketed IPv6 entry such as ``[::1]`` inside ``NO_PROXY``;
a shell that sets one would otherwise break every test that constructs a real
client. Brackets carry no meaning here, so drop them instead of disabling
proxy support.
"""

import os


def _unbracketed(value: str) -> str:
    return ",".join(part.replace("[", "").replace("]", "") for part in value.split(","))


for _name in ("NO_PROXY", "no_proxy"):
    _value = os.environ.get(_name)
    if _value:
        os.environ[_name] = _unbracketed(_value)
