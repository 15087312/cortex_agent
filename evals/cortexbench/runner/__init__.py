"""CortexBench runner exports, loaded on demand for isolated CLI entry points."""

from importlib import import_module

_EXPORTS = {
    "ALL_ARMS": "ablation",
    "build_module_ablation_configs": "ablation",
    "render_ablation_markdown": "ablation",
    "run_ablation_matrix": "ablation",
    "run_module_ablations": "ablation",
    "run_pilot_cost_estimate": "ablation",
    "select_pilot_scenarios": "ablation",
    "run_scenario_once": "executor",
    "run_suite": "executor",
    "DEFAULT_STRESS_ARMS": "stress",
    "DEFAULT_STRESS_SPANS": "stress",
    "build_stress_scenario": "stress",
    "render_stress_markdown": "stress",
    "run_stress_scaling": "stress",
}
__all__ = [
    "ALL_ARMS",
    "DEFAULT_STRESS_ARMS",
    "DEFAULT_STRESS_SPANS",
    "build_module_ablation_configs",
    "build_stress_scenario",
    "render_ablation_markdown",
    "render_stress_markdown",
    "run_ablation_matrix",
    "run_module_ablations",
    "run_pilot_cost_estimate",
    "run_scenario_once",
    "run_stress_scaling",
    "run_suite",
    "select_pilot_scenarios",
]


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value
