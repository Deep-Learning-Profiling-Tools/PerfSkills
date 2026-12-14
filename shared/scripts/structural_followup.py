"""Reopen an evidenced structural option when same-parent edits stop paying off."""

from application_phases import sample_for
from edit_followup import remaining
from edit_leverage import enabled, threshold
from experiment_support import candidate_dir, load
from phase_opportunity import application_phases
from screen_outcome import describe


_WEAK = {"regression", "no-clear-change"}
_KINDS = {"launch_boundary": "launch loop", "shared_loop": "shared loop"}


def _scope(meta):
    tag = meta.get("trial") or {}
    return set(tag.get("phases") or [tag.get("phase")]) - {None, "objective"}


def _site(choice):
    if launch := choice.get("launch_boundary"):
        return launch.get("file"), launch.get("loop_line"), launch.get("wait_line")
    location = (choice.get("shared_loop") or {}).get("at", "")
    file, _, span = location.rpartition(":")
    first, _, last = span.partition("-")
    if first.isdecimal() and last.isdecimal():
        return file, int(first), int(last)
    return None, None, None


def _untouched(run, candidates, siblings, leader, site):
    file, first, last = site
    if not file or type(first) is not int or type(last) is not int or not 0 < first <= last:
        return False
    for name in siblings:
        changes = load(candidate_dir(run, name) / "source-changes.json", {})
        stamp = candidates[name].get("measurement_fingerprint")
        if (not stamp or changes.get("status") != "complete" or changes.get("parent") != leader
                or changes.get("measurement_fingerprint") != stamp):
            return False
        for row in changes.get("files", []):
            if row.get("file") != file:
                continue
            for edit in row.get("edits", []):
                start, count = edit["parent"]
                if start <= last and start + max(count, 1) - 1 >= first:
                    return False
    return True


def compare(plan, run, state, cid, decision, hint, current_choice):
    """Use same-parent results to price a different implementation of the work."""
    if (not enabled(plan) or decision.get("status") not in _WEAK or remaining(plan, state) < 1
            or decision.get("declared_followup") or hint.get("action") == "compare-untried-edit"):
        return {}, {}
    leader = decision["retained"]
    candidates = state["candidates"]
    scopes = _scope(candidates[cid])
    if candidates[cid].get("parent") != leader or not scopes:
        return {}, {}
    order = list(candidates)
    earlier = order[:order.index(cid) + 1]
    siblings = [name for name in earlier if candidates[name].get("parent") == leader and candidates[name].get("result")]
    # Another phase can be explored without resetting the history of this one.
    comparable = [name for name in siblings if scopes & _scope(candidates[name])]
    recent = comparable[-2:]
    stalled_scopes = scopes.intersection(*(_scope(candidates[name]) for name in recent))
    if (len(recent) < 2 or not stalled_scopes
            or any(describe(plan, state, name)["status"] not in _WEAK for name in recent)):
        return {}, {}

    choices = [current_choice]
    for name in reversed([leader, *siblings[:-1]]):
        packet = load(candidate_dir(run, name) / "evidence.json", {}).get("agent") or {}
        saved = packet.get("decision") or {}
        previous = saved.get("next_trial") or {}
        if previous.get("parent") == leader and previous.get("structural_alternative"):
            return {}, {}
        choices.append(saved.get("scope_choice") or {})
    for choice in choices:
        kind = next((key for key in _KINDS if choice.get(key)), None)
        phase = choice.get("phase")
        suggested = hint.get("parent") == leader and hint.get("phase") == phase
        if (kind and choice.get("parent") == leader and choice.get("inspect")
                and (phase in stalled_scopes or suggested)):
            break
    else:
        return {}, {}
    if not _untouched(run, candidates, siblings, leader, _site(choice)):
        return {}, {}
    sample = sample_for(run, state, leader)
    phases = {row["phase"]: row["seconds"] for row in application_phases(run, plan, sample, limit=None)}
    phase = choice["phase"]
    duration = phases.get(phase, 0.)
    margin_s = threshold(plan) * (sample.get("wall_s") or 0)
    if not 0 < margin_s < duration:
        return {}, {}
    proposal = {"action": "compare-edit-scopes", "parent": leader, "phase": phase,
                "structural_alternative": _KINDS[kind], "recent_weak_screens": recent,
                "cut_pct_to_clear_margin": round(100 * margin_s / duration, 1)}
    other = hint.get("phase")
    if other != phase and hint.get("parent") == leader and phases.get(other, 0.) > margin_s:
        proposal["other_phase"] = {"phase": other, "cut_pct_to_clear_margin": round(100 * margin_s / phases[other], 1)}
    return choice, proposal
