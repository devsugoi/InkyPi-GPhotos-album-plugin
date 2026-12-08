"""Which photo to show next. Pure functions over a small JSON-able state dict.

State:
    last_id, last_index  -- the photo currently shown
    bag, round_shown     -- shuffle: photos still to show / already shown this round
    history              -- stack of shown photo ids (top = current), for "previous"
"""
import random as _random

HISTORY_MAX = 20


def _push_history(state, item_id):
    history = state.setdefault("history", [])
    history.append(item_id)
    del history[:-HISTORY_MAX]


def _commit(state, cands, item_id):
    state["last_id"] = item_id
    state["last_index"] = cands.index(item_id)


def choose_next(state, candidate_ids, order="sequential", action="next", rng=None, target=None):
    """Return (photo_id, new_state). photo_id is None when there are no candidates."""
    rng = rng or _random
    cands = list(candidate_ids)
    state = dict(state or {})
    if not cands:
        return None, state
    cset = set(cands)
    state["history"] = [h for h in state.get("history", []) if h in cset]
    state["bag"] = [b for b in state.get("bag", []) if b in cset]
    state["round_shown"] = [r for r in state.get("round_shown", []) if r in cset]
    last_id = state.get("last_id") if state.get("last_id") in cset else None
    n = len(cands)
    if action == "show" and target not in cset:
        action = "next"  # that photo is hidden, deleted or unknown: carry on as normal

    if action == "previous":
        history = state["history"]
        if len(history) >= 2:
            history.pop()
            target = history[-1]
        else:
            idx = cands.index(last_id) if last_id else state.get("last_index", 0)
            target = cands[(idx - 1) % n]
            state["history"] = [target]
        _commit(state, cands, target)
        return target, state

    if action == "show":
        pass  # show exactly this photo (chosen in the editor)
    elif action == "random":
        pool = [c for c in cands if c != last_id] or cands
        target = rng.choice(pool)
    elif order == "shuffle":
        bag, shown = state["bag"], state["round_shown"]
        if bag or shown:
            # photos that appeared in the album since the last pick go first
            fresh = [c for c in cands if c not in bag and c not in shown]
            rng.shuffle(fresh)
            bag[:0] = fresh
        if not bag:
            bag = cands[:]
            rng.shuffle(bag)
            if n > 1 and bag[0] == last_id:
                bag.append(bag.pop(0))
            shown = []
        target = bag.pop(0)
        shown.append(target)
        state["bag"], state["round_shown"] = bag, shown
    else:  # sequential
        if last_id is not None:
            target = cands[(cands.index(last_id) + 1) % n]
        elif "last_id" in state:
            # the photo that was showing was removed: continue at its old position
            target = cands[state.get("last_index", 0) % n]
        else:
            target = cands[0]

    if action in ("random", "show"):
        # a photo picked by hand counts as shown in the current shuffle round
        if target in state["bag"]:
            state["bag"].remove(target)
        if target not in state["round_shown"]:
            state["round_shown"].append(target)

    _commit(state, cands, target)
    _push_history(state, target)
    return target, state
