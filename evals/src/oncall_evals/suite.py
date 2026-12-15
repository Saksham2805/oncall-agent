"""The scenarios of the evaluation suite.

Most faults are a feature flag flipped on, so an agent that finds the flag change and names
it (config_or_flag_change) is right about the cause even when the symptom is CPU, memory or
latency; those scenarios accept both categories. F10, F13 and F15 to F20 are not flag changes
(bad deploys and Chaos Mesh faults) and accept only their own category.

F03 (cartFailure) and F04 (productCatalogFailure) are in the chaos catalog but not here, because
neither reliably raises its alert at the demo's traffic: F03 only fails EmptyCart, about 5% of
cart's requests, so the error ratio stays under the 5% threshold even at 100%; F04 only fails one
specific product, which the load generator rarely requests, and produced no errors in 7 minutes.
"""

from oncall_evals.scenarios import Scenario

FLAG = "config_or_flag_change"

SCENARIOS: list[Scenario] = [
    Scenario(id="F01", fault_id="F01"),
    Scenario(id="F01-25", fault_id="F01", override={"variant": "25%"}),
    Scenario(id="F01-100", fault_id="F01", override={"variant": "100%"}),
    # The cause is a flag on payment, but the failure is payment being unreachable.
    Scenario(id="F02", fault_id="F02", accept_categories=[FLAG], restart_after=["checkout"]),
    Scenario(id="F06", fault_id="F06", accept_categories=[FLAG]),
    Scenario(id="F07", fault_id="F07", accept_categories=[FLAG], restart_after=["email"]),
    Scenario(id="F09", fault_id="F09", accept_categories=[FLAG]),
    Scenario(id="F10", fault_id="F10"),
    Scenario(id="F11", fault_id="F11", accept_categories=[FLAG]),
    Scenario(id="F12", fault_id="F12", accept_categories=[FLAG]),
    Scenario(id="F13", fault_id="F13"),
    Scenario(id="F14", fault_id="F14", accept_categories=[FLAG]),
    # Not feature flags: bad deploys and Chaos Mesh faults.
    Scenario(id="F15", fault_id="F15"),
    Scenario(id="F16", fault_id="F16"),
    Scenario(id="F17", fault_id="F17"),
    Scenario(id="F18", fault_id="F18"),
    Scenario(id="F19", fault_id="F19"),
    Scenario(id="F20", fault_id="F20", restart_after=["currency"]),
]
