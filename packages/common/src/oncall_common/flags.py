"""flagd configuration documents (the demo's feature flags)."""

from typing import Any

FLAGD_CONFIGMAP = "flagd-config"
FLAGD_FILE = "demo.flagd.json"


def set_flag_variant(document: dict[str, Any], flag: str, variant: str) -> str:
    """Set a flag's default variant in a flagd document; return the previous variant."""
    flags = document["flags"]
    if flag not in flags:
        raise KeyError(f"flag '{flag}' not in flagd config")
    if variant not in flags[flag]["variants"]:
        raise ValueError(
            f"variant '{variant}' not valid for {flag}: {sorted(flags[flag]['variants'])}"
        )
    previous = flags[flag]["defaultVariant"]
    flags[flag]["defaultVariant"] = variant
    return previous
