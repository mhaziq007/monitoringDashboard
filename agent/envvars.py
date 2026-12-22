"""Environment settings, named WYRMWATCH_<NAME>.

Installs made before the project was renamed set HOMELAB_<NAME> instead;
those are still read, so an update does not lose a node's settings.
"""

import os
from typing import Optional

PREFIXES = ("WYRMWATCH_", "HOMELAB_")


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    for prefix in PREFIXES:
        value = os.environ.get(prefix + name)
        if value is not None:
            return value
    return default
