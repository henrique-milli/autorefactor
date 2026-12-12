from __future__ import annotations

import fcntl
import json
import re
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from autorefactor.changesets.models import (
    Changeset,
    ChangesetStatus,
    NextChangesetResult,
    QueueDecision,
)
from autorefactor.changesets.ranking import coverage_first_mode, prep_rank

_HITL_AT_THRESHOLD_ACTIONS = frozenset({"delete_duplicate", "merge"})
_THRESHOLD_BAND_ACTIONS = frozenset({"split", "move", "extract_shared"})
_ARCHITECTURAL_WIRING_KINDS = frozenset({"orphan_kafka", "test_only_handler"})
_THRESHOLD_BAND_WIDTH = 0.05
_BEHAVIOR_SENSITIVE_MARKERS = (
    "exceptionhandler",
    "@exceptionhandler",
    "handler merge",
    "slop dedup",
    "slop:",
)
_PERSISTENCE_DEP = re.compile(
    r"\b\w*(?:Repository|DAO|Datastore|Mapper|Client)\b",
    re.IGNORECASE,
)
_DATA_DTO_TARGET = re.compile(
    r"\b\w*(?:Data|DTO|Dto)\b|/(?:data|dto)/",
    re.IGNORECASE,
)
_MAPPER_ANNOTATION = re.compile(r"@Mapper\b")
_MAPPING_ANNOTATION = re.compile(r"@Mapping\b")
_WIRING_HANDLER_FROM_TITLE = re.compile(r"handler `(\w+)\.(\w+)`", re.IGNORECASE)
_WIRING_HANDLER_FROM_EVIDENCE = re.compile(r"`(\w+)\.(\w+)`")
_DEFAULT_AUTORUN_THRESHOLD = 0.6
_AUTORUN_BLOCKED_KINDS = frozenset(
    {
        "committed_secret",
        "disabled_startup_validation",
        "draft_in_memory_map",
        "untyped_supabase_response",
    }
)
# Security findings that must never auto-proceed (secrets + unsafe Supabase access).
_SECURITY_SENSITIVE_KINDS = frozenset(
    {"committed_secret", "missing_rls", "permissive_rls_policy", "service_role_in_client"}
)


def _wiring_handler_names(changeset: Changeset) -> tuple[str | None, str | None]:
    title = changeset.title or ""
    blob = " ".join(filter(None, [title, changeset.rationale or "", changeset.brief or ""]))
    match = _WIRING_HANDLER_FROM_TITLE.search(title)
    if match:
        return match.group(1), match.group(2)
    match = _WIRING_HANDLER_FROM_EVIDENCE.search(blob)
    if match:
        return match.group(1), match.group(2)
    return None, None


def _handler_symbols_from_changeset(changeset: Changeset) -> set[str]:
    symbols: set[str] = set()
    class_name, method_name = _wiring_handler_names(changeset)
    if method_name:
        symbols.add(method_name)
        if class_name:
            symbols.add(f"{class_name}.{method_name}")
    meta_method = str((changeset.metrics_delta or {}).get("method") or "")
    if meta_method:
        symbols.add(meta_method)
    for target in changeset.targets or []:
        sym = target.symbol or ""
        if not sym:
            continue
        symbols.add(sym)
        symbols.add(sym.rsplit(".", 1)[-1])
    return symbols


def _structural_overlaps_wiring(structural: Changeset, wiring: Changeset) -> bool:
    wiring_syms = _handler_symbols_from_changeset(wiring)
    if not wiring_syms:
        return False
    for target in structural.targets or []:
        sym = target.symbol or ""
        simple = sym.rsplit(".", 1)[-1]
        if simple in wiring_syms or sym in wiring_syms:
            return True
        for ws in wiring_syms:
            if sym.endswith("." + ws) or ws in sym:
                return True
    return False


def unwired_handler_structural_hitl(
    changeset: Changeset,
    queue: list[Changeset],
) -> bool:
    """Split/extract_shared on handlers flagged by wiring siblings cannot auto_proceed."""
    action = (changeset.action or "").strip().lower()
    if action not in {"split", "extract_shared"}:
        return False
    if changeset.metrics_delta.get("followup"):
        return False
    wiring = [
        c
        for c in queue
        if c.id != changeset.id
        and str((c.metrics_delta or {}).get("kind") or "") in _ARCHITECTURAL_WIRING_KINDS
        and not c.metrics_delta.get("followup")
    ]
    return any(_structural_overlaps_wiring(changeset, w) for w in wiring)


def _changeset_text_blob(changeset: Changeset) -> str:
    parts = [
        changeset.title or "",
        changeset.rationale or "",
        changeset.brief or "",
        " ".join(changeset.evidence_refs or []),
    ]
    for target in changeset.targets or []:
        parts.extend([target.path or "", target.symbol or ""])
    return " ".join(parts)


def behavior_sensitive_dedup(changeset: Changeset) -> bool:
    """True for merge/delete_duplicate items that need HITL at the confidence band."""
    action = (changeset.action or "").strip().lower()
    if action not in _HITL_AT_THRESHOLD_ACTIONS:
        return False
    blob = _changeset_text_blob(changeset).lower()
    return any(marker in blob for marker in _BEHAVIOR_SENSITIVE_MARKERS)


def placement_risk_move(changeset: Changeset) -> bool:
    """Move into data/DTO types that inject persistence/repository dependencies."""
    if (changeset.action or "").strip().lower() != "move":
        return False
    blob = _changeset_text_blob(changeset)
    if not _PERSISTENCE_DEP.search(blob):
        return False
    return bool(_DATA_DTO_TARGET.search(blob))


def _low_confidence_hitl(changeset: Changeset, min_confidence: float) -> bool:
    action = (changeset.action or "").strip().lower()
    if action in _HITL_AT_THRESHOLD_ACTIONS:
        return changeset.confidence < min_confidence
    return changeset.confidence < min_confidence


def _threshold_band_hitl(changeset: Changeset, min_confidence: float) -> bool:
    action = (changeset.action or "").strip().lower()
    if action not in _THRESHOLD_BAND_ACTIONS:
        return False
    band_hi = min_confidence + _THRESHOLD_BAND_WIDTH
    return min_confidence < changeset.confidence <= band_hi


def _behavior_sensitive_band_hitl(changeset: Changeset, min_confidence: float) -> bool:
    if not behavior_sensitive_dedup(changeset):
        return False
    band_hi = min_confidence + _THRESHOLD_BAND_WIDTH
    if changeset.confidence < min_confidence:
        return False
    return changeset.confidence <= band_hi


def security_sensitive_hitl(changeset: Changeset) -> bool:
    """Committed secrets/credentials and unsafe access policies must never auto_proceed."""
    kind = str((changeset.metrics_delta or {}).get("kind") or "").lower()
    if kind in _SECURITY_SENSITIVE_KINDS:
        return True
    blob = _changeset_text_blob(changeset).lower()
    if "committed_secret" in blob or "committed credential" in blob:
        return True
    if "mongodb+srv://" in blob or ("password=" in blob and "mongodb" in blob):
        return True
    return False


def slop_kind_hitl(changeset: Changeset) -> bool:
    """Behavioral/slop kinds must never auto_proceed on numeric confidence alone."""
    kind = str((changeset.metrics_delta or {}).get("kind") or "").lower()
    if kind in _AUTORUN_BLOCKED_KINDS - {"committed_secret"}:
        return True
    blob = _changeset_text_blob(changeset).lower()
    return any(token in blob for token in ("disabled_startup_validation", "draft_in_memory_map"))


def _target_identity_key(target) -> tuple[str, str, str]:  # noqa: ANN001
    return (
        target.repo or "",
        (target.path or "").replace("\\", "/").lstrip("./"),
        target.symbol or "",
    )


def is_self_merge_changeset(changeset: Changeset) -> bool:
    """True when merge/delete_duplicate targets collapse to one repo+path+symbol."""
    action = (changeset.action or "").strip().lower()
    if action not in _HITL_AT_THRESHOLD_ACTIONS:
        return False
    if len(changeset.targets or []) < 2:
        return False
    keys = {_target_identity_key(t) for t in changeset.targets}
    return len(keys) <= 1


def self_merge_hitl(changeset: Changeset) -> bool:
    """Overload self-merge pairs must never auto_proceed."""
    return is_self_merge_changeset(changeset)


def _ensure_tests_dep_ids(changeset: Changeset, queue: list[Changeset]) -> set[str]:
    by_id = {c.id: c for c in queue}
    out: set[str] = set()
    for dep_id in changeset.depends_on or []:
        dep = by_id.get(dep_id)
        if dep and (dep.action or "").strip().lower() == "ensure_tests":
            out.add(dep_id)
    return out


def uncovered_structural_hitl(
    changeset: Changeset,
    queue: list[Changeset] | None = None,
) -> bool:
    """Structural primaries on uncovered production units need HITL without ensure_tests prep."""
    if (changeset.metrics_delta or {}).get("followup"):
        return False
    action = (changeset.action or "").strip().lower()
    if action not in {"split", "extract_shared", "move"}:
        return False
    metrics = changeset.metrics_delta or {}
    if not metrics.get("needs_coverage"):
        return False
    if queue and _ensure_tests_dep_ids(changeset, queue):
        return False
    return True


def blast_radius_hitl(changeset: Changeset) -> bool:
    """Multi-target extract_shared or cross-class delete_duplicate needs HITL."""
    action = (changeset.action or "").strip().lower()
    targets = changeset.targets or []
    if action == "extract_shared" and len(targets) >= 6:
        return True
    if action == "delete_duplicate" and len(targets) >= 2:
        classes = {
            (t.symbol or "").rsplit(".", 1)[0]
            for t in targets
            if (t.symbol or "").strip()
        }
        classes.discard("")
        if len(classes) >= 2:
            return True
    return False


def ensure_tests_padding_hitl(
    changeset: Changeset,
    min_confidence: float = _DEFAULT_AUTORUN_THRESHOLD,
) -> bool:
    """Low-confidence ensure_tests still HITL; high-confidence prep autoruns."""
    if (changeset.action or "").strip().lower() != "ensure_tests":
        return False
    return float(changeset.confidence) < float(min_confidence)


def architectural_wiring_hitl(changeset: Changeset) -> bool:
    """Orphan Kafka / test-only handlers need wire-vs-remove decisions — never auto_proceed."""
    kind = str((changeset.metrics_delta or {}).get("kind") or "")
    return kind in _ARCHITECTURAL_WIRING_KINDS


def framework_sensitive_split(changeset: Changeset) -> bool:
    """MapStruct @Mapper/@Mapping interface splits need HITL — partial extract breaks compile-time codegen."""
    action = (changeset.action or "").strip().lower()
    if action != "split":
        return False
    blob = _changeset_text_blob(changeset)
    return bool(_MAPPER_ANNOTATION.search(blob) or _MAPPING_ANNOTATION.search(blob))


def apply_confidence_gates(
    changeset: Changeset,
    *,
    min_confidence: float = _DEFAULT_AUTORUN_THRESHOLD,
) -> Changeset:
    """Cap risky framework-proxy splits below autorun threshold at queue write time."""
    from autorefactor.changesets.ranking import is_threshold_band_structure_split

    updated = changeset
    if framework_sensitive_split(changeset):
        cap = max(0.05, min_confidence - 0.01)
        if changeset.confidence <= cap:
            updated = changeset
        else:
            note = (
                "\n\n**MapStruct note:** partial interface splits risk compile-time mapper "
                "generation — review `uses` / `@Context` constraints before applying."
            )
            brief = changeset.brief if note.strip() in changeset.brief else changeset.brief + note
            metrics = dict(changeset.metrics_delta or {})
            metrics["confidence_capped"] = True
            metrics["original_confidence"] = changeset.confidence
            metrics["framework_sensitive_split"] = True
            updated = changeset.model_copy(
                update={"confidence": cap, "brief": brief, "metrics_delta": metrics}
            )

    if is_threshold_band_structure_split(updated) and _threshold_band_hitl(updated, min_confidence):
        metrics = dict(updated.metrics_delta or {})
        extras: list[str] = []
        cosine = metrics.get("cosine")
        shape = metrics.get("shape_similarity")
        if cosine is not None:
            extras.append(f"embedding cosine={float(cosine):.3f}")
        if shape is not None:
            extras.append(f"shape similarity={float(shape):.3f}")
        if not extras:
            blob = _changeset_text_blob(updated)
            for key, pattern in (
                ("cosine", r"cosine=([\d.]+)"),
                ("shape", r"shape=([\d.]+)"),
            ):
                match = re.search(pattern, blob, re.IGNORECASE)
                if match:
                    extras.append(f"embedding {key}={float(match.group(1)):.3f}")
        if extras:
            suffix = f"\n\n**Similarity evidence:** {', '.join(extras)}."
            if suffix.strip() not in (updated.brief or ""):
                updated = updated.model_copy(update={"brief": (updated.brief or "") + suffix})
    return updated


def changeset_needs_hitl(
    changeset: Changeset,
    min_confidence: float,
    *,
    deps_satisfied: bool = True,
    queue: list[Changeset] | None = None,
) -> tuple[bool, str | None]:
    """Shared autorun vs HITL gate used by next_pending and queue counts.

    Unsatisfied deps are waiting (``blocked_deps``), not a user confirmation.
    High-confidence items auto-proceed unless a real judgment kind applies.
    UI-approved items (``user_decision=proceed``) skip HITL.
    """
    if not deps_satisfied:
        return False, "blocked_deps"
    decision = (changeset.user_decision or "").strip().lower()
    if decision == "proceed":
        return False, None
    if changeset.disposition == "needs_approval":
        return True, "agent_needs_approval"
    action = (changeset.action or "").strip().lower()
    if action == "ensure_tests":
        return False, None
    if security_sensitive_hitl(changeset):
        return True, "security_sensitive"
    if slop_kind_hitl(changeset):
        return True, "slop_sensitive"
    if self_merge_hitl(changeset):
        return True, "self_merge"
    if architectural_wiring_hitl(changeset):
        return True, "architectural_wiring"
    if queue and unwired_handler_structural_hitl(changeset, queue):
        return True, "wiring_blocked_structural"
    if framework_sensitive_split(changeset):
        return True, "framework_sensitive_split"
    if placement_risk_move(changeset):
        return True, "placement_risk"
    plan_disp = str((changeset.metrics_delta or {}).get("plan_disposition") or "").strip().lower()
    if plan_disp == "review":
        return True, "plan_review"
    # Planner keep: do not re-open as low_confidence FP dumpster.
    if plan_disp == "keep":
        if _threshold_band_hitl(changeset, min_confidence):
            return True, "threshold_band"
        if _behavior_sensitive_band_hitl(changeset, min_confidence):
            return True, "behavior_sensitive_dedup"
        if action in _HITL_AT_THRESHOLD_ACTIONS and changeset.confidence == min_confidence:
            return True, "low_confidence"
        return False, None
    if _low_confidence_hitl(changeset, min_confidence):
        return True, "low_confidence"
    if _threshold_band_hitl(changeset, min_confidence):
        return True, "threshold_band"
    if _behavior_sensitive_band_hitl(changeset, min_confidence):
        return True, "behavior_sensitive_dedup"
    if action in _HITL_AT_THRESHOLD_ACTIONS and changeset.confidence == min_confidence:
        return True, "low_confidence"
    return False, None


DECISION_STATUS = {
    "implemented": ChangesetStatus.DONE,
    "already_covered": ChangesetStatus.DONE,
    "declined": ChangesetStatus.SKIPPED,
    "deferred": ChangesetStatus.BLOCKED,
    "needs_approval": ChangesetStatus.PENDING,
    "ready": ChangesetStatus.IN_PROGRESS,
    "approved": ChangesetStatus.PENDING,
    "reset": ChangesetStatus.PENDING,
}
USER_DECISION = {"approved": "proceed", "declined": "skip", "deferred": "blocked"}


def record_decision(
    history: list[QueueDecision], item: Changeset, disposition: str, actor: str,
    reason: str, evidence: list[str], *, gate: str | None = None,
) -> None:
    history.append(QueueDecision(
        item_id=item.id, finding_key=item.finding_key, disposition=disposition,
        actor=actor, at=datetime.now(UTC).isoformat(), reason=reason,
        evidence=evidence, files=item.evidence_files, test_inventory=item.test_inventory,
        legacy_fingerprint=item.target_fingerprint if not item.evidence_files else None,
        gate=gate,
    ))
    item.status = DECISION_STATUS[disposition]
    item.disposition = disposition
    item.notes = reason
    item.review_evidence = evidence
    item.user_decision = USER_DECISION.get(disposition) if actor == "user" else None
    item.reopened = None


def set_user_decision(
    out_dir: Path, changeset_id: str, decision: str | None, *,
    reason: str = "", evidence: list[str] | None = None, expected: str | None = None,
) -> Changeset:
    from autorefactor.queue import finding_key, queue_store, review_revision

    actions = {value: key for key, value in USER_DECISION.items()}
    actions[None] = actions[""] = "reset"
    if decision not in actions:
        raise ValueError(f"invalid decision: {decision}")
    with queue_store(out_dir).transaction() as (items, history):
        item = next((row for row in items if row.id == changeset_id), None)
        if item is None:
            raise KeyError(f"changeset not found: {changeset_id}")
        if expected is not None and review_revision(item) != expected:
            raise ValueError("This item changed. Reload the queue and review it again.")
        if item.status in {ChangesetStatus.IN_PROGRESS, ChangesetStatus.DONE}:
            raise ValueError("This item is assigned or completed.")
        item.finding_key = item.finding_key or finding_key(item, legacy=True)
        record_decision(history, item, actions[decision], "user",
                        reason.strip() or item.notes, evidence or item.review_evidence)
    return item


def hitl_questions_for_reason(
    changeset: Changeset,
    min_confidence: float,
    reason: str,
    *,
    unmet_deps: list[str] | None = None,
) -> list[str]:
    if reason == "blocked_deps":
        deps = ", ".join(unmet_deps or [])
        return [
            f"Waiting: dependencies not done yet: {deps}.",
            f"'{changeset.title}' ({changeset.action}) cannot apply until prep is complete.",
            "Leave this item pending until its prerequisites are complete.",
        ]
    if reason == "units_unresolved":
        return ["Targets could not be resolved in the index. Leave this item pending for review."]
    if reason == "security_sensitive":
        return [
            "Security-sensitive finding (committed secret or unsafe access policy) — never auto_proceed.",
            f"Proceed with '{changeset.title}' ({changeset.action}) only after confirming "
            "the fix (rotate/externalize secrets; tighten RLS predicates; keep service-role "
            "keys server-side).",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "slop_sensitive":
        return [
            "Behavioral/slop finding (disabled validation, draft in-memory map, etc.) — "
            "never auto_proceed on numeric confidence alone.",
            f"Proceed with '{changeset.title}' ({changeset.action}) only after confirming "
            "the fix matches the rationale (enable/remove/replace, not a blind split).",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "self_merge":
        return [
            "Self-merge: merge/delete_duplicate targets share the same repo+path+symbol — "
            "likely an overload false positive.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "blast_radius":
        return [
            "High blast-radius structural change (multi-target extract_shared or "
            "cross-class delete_duplicate) — confirm before applying.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "uncovered_structural":
        return [
            "Structural change on production units without Jacoco coverage prep — "
            "confirm or run ensure_tests first.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "architectural_wiring":
        return [
            "Architectural Kafka wiring — choose wire_kafka_consumer or remove_dead_wiring "
            "(never auto-apply extract_shared on a test-only handler).",
            f"How should '{changeset.title}' ({changeset.action}) be resolved?",
            "Reply wire_kafka_consumer, remove_dead_wiring, skip, or blocked.",
        ]
    if reason == "wiring_blocked_structural":
        return [
            "Handler split/extract_shared blocked until Kafka wiring decision completes — "
            "wire_kafka_consumer or remove_dead_wiring must be resolved first.",
            f"Proceed with '{changeset.title}' ({changeset.action}) anyway?",
            "Reply yes to continue, skip to skip, or resolve wiring first.",
        ]
    if reason == "placement_risk":
        return [
            "Placement move injects persistence/repository dependencies into a data/DTO type — "
            "confirm before applying.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or provide guidance.",
        ]
    if reason == "plan_review":
        return [
            "Planner marked this for human review (uncertain keep vs trash / high blast radius).",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or blocked.",
        ]
    if reason == "framework_sensitive_split":
        return [
            "MapStruct @Mapper/@Mapping interface split — partial helper extraction can break "
            "compile-time mapper generation; confirm `uses` / `@Context` wiring before applying.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or provide guidance.",
        ]
    if reason == "threshold_band":
        band_hi = min_confidence + _THRESHOLD_BAND_WIDTH
        return [
            (
                f"Confidence {changeset.confidence:.2f} is in the review band "
                f"({min_confidence:.2f}, {band_hi:.2f}] — confirm before auto-applying."
            ),
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or provide guidance.",
        ]
    if reason == "behavior_sensitive_dedup":
        return [
            "Behavior-sensitive merge/dedup requires human confirmation at this confidence band.",
            f"Proceed with '{changeset.title}' ({changeset.action})?",
            "Reply yes to continue, skip to skip, or provide guidance.",
        ]
    return [
        f"Confidence {changeset.confidence:.2f} is at or below threshold {min_confidence:.2f}.",
        f"Proceed with '{changeset.title}' ({changeset.action})?",
        "Reply yes to continue, skip to skip, or provide guidance.",
    ]


class ChangesetStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> tuple[list[Changeset], list[QueueDecision]]:
        if not self.path.exists():
            return [], []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            raw = {"changesets": raw}
        return (
            [Changeset.model_validate(item) for item in raw.get("changesets", [])],
            [QueueDecision.model_validate(row) for row in raw.get("history", [])],
        )

    def load(self) -> list[Changeset]:
        return self._read()[0]

    @contextmanager
    def transaction(self):
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            items, history = self._read()
            yield items, history
            payload = {
                "changesets": [apply_confidence_gates(c).model_dump(mode="json") for c in items],
                "history": [row.model_dump(mode="json") for row in history],
            }
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, mode="w", encoding="utf-8", delete=False,
            ) as output:
                tmp = Path(output.name)
                try:
                    json.dump(payload, output, indent=2)
                    output.close()
                    tmp.replace(self.path)
                finally:
                    tmp.unlink(missing_ok=True)

    def save(self, changesets: list[Changeset]) -> None:
        with self.transaction() as (items, _):
            items[:] = changesets

    def list(self) -> list[Changeset]:
        return self.load()

    def get(self, changeset_id: str) -> Changeset | None:
        for item in self.load():
            if item.id == changeset_id:
                return item
        return None

    def mark(
        self, changeset_id: str, status: ChangesetStatus | str, notes: str = "",
        *, fingerprint: str | None = None,
    ) -> Changeset:
        status = ChangesetStatus(status)
        outcomes = {
            ChangesetStatus.DONE: "implemented",
            ChangesetStatus.SKIPPED: "declined",
            ChangesetStatus.BLOCKED: "deferred",
            ChangesetStatus.PENDING: "reset",
        }
        with self.transaction() as (items, history):
            item = next((row for row in items if row.id == changeset_id), None)
            if item is None:
                raise KeyError(f"changeset not found: {changeset_id}")
            item.target_fingerprint = fingerprint or item.target_fingerprint
            if status in outcomes:
                record_decision(history, item, outcomes[status], "cli",
                                notes or item.notes, item.review_evidence)
            else:
                item.status = status
                item.notes = notes or item.notes
        return item

    @staticmethod
    def _sort_pending_key(c: Changeset, cov_first: bool, prerequisites: set[str]) -> tuple:
        ui_approved = 1 if (c.user_decision or "").strip().lower() == "proceed" else 0
        return (
            -(1 if c.status == ChangesetStatus.IN_PROGRESS else 0),
            -ui_approved,  # UI-approved items drain before unreviewed HITL
            c.action == "ensure_tests" and c.id not in prerequisites,
            prep_rank(c, coverage_first=cov_first),
            -int(bool(c.metrics_delta.get("cross_repo"))),
            -c.confidence,
            -int(c.metrics_delta.get("estimated_loc_removed") or 0),
        )

    @staticmethod
    def _deps_satisfied(changeset: Changeset, ids_done: set[str]) -> bool:
        return all(dep in ids_done for dep in (changeset.depends_on or []))

    def next_pending(
        self, *, min_confidence: float = 0.0,
        unresolved: Callable[[Changeset], bool] | None = None,
        items: list[Changeset] | None = None,
    ) -> NextChangesetResult:
        items = self.load() if items is None else items
        pending = [
            c
            for c in items
            if c.status in {ChangesetStatus.PENDING, ChangesetStatus.IN_PROGRESS}
        ]
        if not pending:
            return NextChangesetResult(done=True)
        ids_done = {c.id for c in items if c.status == ChangesetStatus.DONE}
        cov_first = coverage_first_mode(items)
        prerequisites = {dep for item in pending for dep in item.depends_on}
        pending = [c for c in pending if not c.metrics_delta.get("test_behavior") or c.id in prerequisites]
        if not pending:
            return NextChangesetResult(done=True)
        pending.sort(key=lambda c: self._sort_pending_key(c, cov_first, prerequisites))
        review = None
        for chosen in pending:
            if not self._deps_satisfied(chosen, ids_done):
                continue
            if chosen.status == ChangesetStatus.IN_PROGRESS and chosen.disposition == "ready":
                return NextChangesetResult(changeset=chosen)
            needs, reason = changeset_needs_hitl(chosen, min_confidence, queue=items)
            if not needs and unresolved and unresolved(chosen):
                needs, reason = True, "units_unresolved"
            if not needs:
                return NextChangesetResult(changeset=chosen)
            if review is None or review[1] == "agent_needs_approval":
                review = chosen, reason
        if review is None:
            chosen = pending[0]
            unmet = [d for d in (chosen.depends_on or []) if d not in ids_done]
            return NextChangesetResult(
                changeset=chosen,
                hitl_reason="blocked_deps",
                questions=hitl_questions_for_reason(
                    chosen, min_confidence, "blocked_deps", unmet_deps=unmet
                ),
            )
        chosen, reason = review
        return NextChangesetResult(
            changeset=chosen,
            needs_confirmation=True,
            hitl_reason=reason,
            questions=hitl_questions_for_reason(chosen, min_confidence, reason)
            if reason
            else [],
        )
