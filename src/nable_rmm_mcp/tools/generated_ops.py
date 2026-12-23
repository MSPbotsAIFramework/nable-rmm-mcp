"""Operation table for the generated tools: the ops_* fragments merged, plus vendor hooks for generated.py."""
import importlib

OPS: list[dict] = []
SECRET_TOOLS: set[str] = set()
EFFECTS: dict[str, str] = {}

for _mod, _attr in (
    ("ops_checks", "OPS_CHECKS"),
    ("ops_mav", "OPS_MAV"),
    ("ops_misc", "OPS_MISC"),
    ("ops_assets", "OPS_ASSETS"),
):
    try:
        _m = importlib.import_module(f"{__package__}.{_mod}")
    except ImportError:
        continue
    OPS.extend(getattr(_m, _attr, ()))
    SECRET_TOOLS |= set(getattr(_m, "SECRET_TOOLS", ()))
    EFFECTS.update(getattr(_m, "EFFECTS", {}))

EXTRA_PARAM = None
DROP_FIELDS = frozenset(("apikey", "api_key", "password", "passwd", "secret", "token", "accesstoken", "privatekey", "productkey", "licensekey", "serialkey"))
DROP_PATTERN = r"pass(word|wd|phrase)|secret|token|api[-_]?key|private[-_]?key|credential"
UNTESTED = True
# the answer is an installer file, not XML: it cannot be carried as text
EXCLUDED: dict[str, str] = {"nable_rmm_get_site_installation_package": "returns a binary installer file"}
NEVER_SERVED: frozenset = frozenset()
# state changes that cannot be undone through this API
OVERWRITES = frozenset((
    "nable_rmm_task_run_now", "nable_rmm_patch_retry", "nable_rmm_patch_reprocess",
    "nable_rmm_patch_approve", "nable_rmm_clear_check", "nable_rmm_mav_quarantine_release",
))
