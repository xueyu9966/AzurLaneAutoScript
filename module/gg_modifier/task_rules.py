"""Shared task protection names. No ALAS, GUI or device dependencies."""
# Tasks that read ship attributes / fleet power, or that modify ships.
# They are restored even if they are accidentally added to "Tasks".
# The daily hard sorties are not among them: they are farm runs like the
# main stages, and the user wants them multiplied.
SENSITIVE_TASKS = [
    "Exercise", "Guild", "Daily", "Meowfficer", "Awaken",
    "Shipyard", "Tactical", "Hospital", "Restart", "Start", "GotoMain",
    "EventShop", "EventStory",
]
SENSITIVE_PREFIXES = ["Opsi", "Raid", "Coalition"]

def normalize(name):
    return str(name).lower().replace("_", "").replace(" ", "")


_PROTECTED = frozenset(normalize(task) for task in SENSITIVE_TASKS)
_PREFIXES = tuple(normalize(prefix) for prefix in SENSITIVE_PREFIXES)


def is_sensitive(resolved_task):
    name = normalize(resolved_task)
    return name in _PROTECTED or name.startswith(_PREFIXES)
