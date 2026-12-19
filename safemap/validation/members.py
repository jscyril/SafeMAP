"""A recursive group is validated member by member and accepted as a whole."""
from __future__ import annotations

from dataclasses import replace

from ..models import MigrationPlan
from .unit_harness import UnitBehavior

SEPARATOR = "#"


def expand_members(plans: list[MigrationPlan]) -> list[MigrationPlan]:
    """Plans for the harnesses: a group becomes one plan per planned member,
    with unit id `<unit>#<function>`; every other plan is passed through."""
    expanded = []
    for plan in plans:
        if not plan.members:
            expanded.append(plan)
            continue
        for member in plan.members:
            if member.status != "planned":
                continue
            expanded.append(replace(
                plan,
                unit_id=f"{plan.unit_id}{SEPARATOR}{member.function}",
                function=member.function,
                target_signature=member.target_signature,
                handle_role=member.handle_role,
                handle_types=list(member.handle_types),
                signature_issues=list(member.signature_issues),
                members=[],
                bundled_helpers=[],
            ))
    return expanded


def member_ids(plans: list[MigrationPlan], unit_ids: list[str]) -> list[str]:
    """The harness ids of `unit_ids`: a group's planned members, else the unit."""
    by_unit = {plan.unit_id: plan for plan in plans}
    ids = []
    for unit_id in unit_ids:
        plan = by_unit.get(unit_id)
        if plan is not None and plan.members:
            ids += [f"{unit_id}{SEPARATOR}{m.function}" for m in plan.members if m.status == "planned"]
        else:
            ids.append(unit_id)
    return ids


def merge_members(
    unit_id: str, results: dict[str, UnitBehavior], static: set[str] | frozenset = frozenset(),
) -> UnitBehavior | None:
    """Passed if every member passed, except that a `static` member no sequence
    calls on its own is tested through the members that call it (C code outside
    the file cannot call it either); at least one member must pass. Otherwise
    the first member that did not pass, named in the reason (its
    counterexample is the feedback)."""
    members = [result for key, result in sorted(results.items()) if key.startswith(unit_id + SEPARATOR)]
    if not members:
        return None
    unseen = [r.function for r in members if r.function in static and r.status == "not_exercised"]
    failing = next((r for r in members if r.status != "passed" and r.function not in unseen), None)
    if failing is None and len(unseen) == len(members):
        failing = members[0]
    if failing is not None:
        return replace(failing, unit_id=unit_id, reason=f"{failing.function}: {failing.reason or failing.status}")
    members = [result for result in members if result.function not in unseen]
    first = members[0]
    return replace(
        first,
        unit_id=unit_id,
        caller_tested=unseen,
        reason="; ".join(
            [f"{result.function}: {result.reason}" for result in members]
            + [f"{name}: tested through its callers" for name in unseen]
        ),
        cases=sum(result.cases for result in members),
        defined_cases=sum(result.defined_cases for result in members),
        undefined_cases=sum(result.undefined_cases for result in members),
        matched=sum(result.matched for result in members),
        mismatched=sum(result.mismatched for result in members),
        weakly_validated=any(result.weakly_validated for result in members),
        harness="sequence" if any(result.harness == "sequence" for result in members) else first.harness,
        sequences=sum(result.sequences for result in members),
        no_observable_output=all(result.no_observable_output for result in members),
    )


def merge_all(plans: list[MigrationPlan], results: dict[str, UnitBehavior]) -> dict[str, UnitBehavior]:
    """`results` keyed by unit again: group verdicts merged, others unchanged."""
    merged = {key: value for key, value in results.items() if SEPARATOR not in key}
    for plan in plans:
        if plan.members:
            static = {member.function for member in plan.members if member.is_static}
            verdict = merge_members(plan.unit_id, results, static)
            if verdict is not None:
                merged[plan.unit_id] = verdict
    return merged
