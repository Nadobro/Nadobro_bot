import json
from datetime import datetime, timezone
from typing import Optional

from src.nadobro.models.database import get_bot_state_raw, set_bot_state
from src.nadobro.users.user_service import get_user

ONBOARDING_PREFIX = "onboarding:"
ONBOARDING_V2_PREFIX = "onboarding_v2:"

ONBOARDING_STEPS = ["welcome", "mode", "key", "funding", "risk", "template"]
SKIPPABLE_STEPS = {"risk", "template"}


# --- New onboarding (language → ToS → dashboard) ---
def _onb_v2_key(telegram_id: int) -> str:
    return f"{ONBOARDING_V2_PREFIX}{telegram_id}"


def get_new_onboarding_state(telegram_id: int) -> dict:
    raw = get_bot_state_raw(_onb_v2_key(telegram_id))
    state = {"language": "en", "tos_accepted": False}
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception:
            pass
    return state


def set_new_onboarding_language(telegram_id: int, language: str):
    state = get_new_onboarding_state(telegram_id)
    state["language"] = language
    set_bot_state(_onb_v2_key(telegram_id), state)


def set_new_onboarding_tos_accepted(telegram_id: int):
    state = get_new_onboarding_state(telegram_id)
    state["tos_accepted"] = True
    set_bot_state(_onb_v2_key(telegram_id), state)


def is_new_onboarding_complete(telegram_id: int) -> bool:
    state = get_new_onboarding_state(telegram_id)
    return bool(state.get("tos_accepted"))


def _state_key(telegram_id: int, network: str) -> str:
    return f"{ONBOARDING_PREFIX}{telegram_id}:{network}"


def _default_state() -> dict:
    return {
        "current_step": "welcome",
        "completed_steps": [],
        "skipped_steps": [],
        "selected_template": None,
        "onboarding_complete": False,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _compute_complete(state: dict) -> bool:
    completed = set(state.get("completed_steps", []))
    skipped = set(state.get("skipped_steps", []))
    for step in ONBOARDING_STEPS:
        if step in SKIPPABLE_STEPS:
            if step not in completed and step not in skipped:
                return False
        elif step not in completed:
            return False
    return True


def get_onboarding_state(telegram_id: int) -> tuple[str, dict]:
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    state = _default_state()
    raw = get_bot_state_raw(_state_key(telegram_id, network))
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception:
            pass
    state["onboarding_complete"] = _compute_complete(state)
    return network, state


def save_onboarding_state(telegram_id: int, network: str, state: dict):
    state = dict(state)
    state["onboarding_complete"] = _compute_complete(state)
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_bot_state(_state_key(telegram_id, network), state)


def update_onboarding_state(telegram_id: int, mutator):
    network, state = get_onboarding_state(telegram_id)
    mutator(state)
    save_onboarding_state(telegram_id, network, state)
    return network, state


def _first_missing_step(state: dict) -> Optional[str]:
    completed = set(state.get("completed_steps", []))
    skipped = set(state.get("skipped_steps", []))
    for step in ONBOARDING_STEPS:
        if step in SKIPPABLE_STEPS:
            if step not in completed and step not in skipped:
                return step
        elif step not in completed:
            return step
    return None


def get_resume_step(telegram_id: int) -> str:
    """Unified: new onboarding (language + ToS) gates completion."""
    if is_new_onboarding_complete(telegram_id):
        return "complete"
    return "welcome"


def set_current_step(telegram_id: int, step: str):
    if step not in ONBOARDING_STEPS:
        return
    update_onboarding_state(telegram_id, lambda s: s.update({"current_step": step}))


def mark_step_completed(telegram_id: int, step: str):
    if step not in ONBOARDING_STEPS:
        return

    def _mutate(state: dict):
        completed = list(dict.fromkeys(state.get("completed_steps", [])))
        if step not in completed:
            completed.append(step)
        skipped = [x for x in state.get("skipped_steps", []) if x != step]
        state["completed_steps"] = completed
        state["skipped_steps"] = skipped
        state["current_step"] = _first_missing_step(state) or "template"

    update_onboarding_state(telegram_id, _mutate)


def skip_step(telegram_id: int, step: str):
    if step not in SKIPPABLE_STEPS:
        return

    def _mutate(state: dict):
        skipped = list(dict.fromkeys(state.get("skipped_steps", [])))
        if step not in skipped:
            skipped.append(step)
        completed = [x for x in state.get("completed_steps", []) if x != step]
        state["skipped_steps"] = skipped
        state["completed_steps"] = completed
        state["current_step"] = _first_missing_step(state) or "template"

    update_onboarding_state(telegram_id, _mutate)


def set_selected_template(telegram_id: int, template_id: str):
    def _mutate(state: dict):
        state["selected_template"] = template_id
        completed = list(dict.fromkeys(state.get("completed_steps", [])))
        if "template" not in completed:
            completed.append("template")
        state["completed_steps"] = completed

    update_onboarding_state(telegram_id, _mutate)


def is_onboarding_complete(telegram_id: int) -> bool:
    _, state = get_onboarding_state(telegram_id)
    return bool(state.get("onboarding_complete"))


def get_onboarding_progress(telegram_id: int) -> dict:
    network, state = get_onboarding_state(telegram_id)
    completed = set(state.get("completed_steps", []))
    skipped = set(state.get("skipped_steps", []))
    total = len(ONBOARDING_STEPS)
    done = len(completed.union(skipped))
    return {
        "network": network,
        "state": state,
        "done": done,
        "total": total,
        "percent": int((done / total) * 100) if total else 0,
    }
