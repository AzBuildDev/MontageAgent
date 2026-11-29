"""Local receipt, approval audit, and resumable checkpoint chain."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

try:
    from .editing_blueprint import canonical_sha256, route, route_sha256, validate_blueprint
except ImportError:  # direct script compatibility
    from editing_blueprint import canonical_sha256, route, route_sha256, validate_blueprint

GENESIS_HASH = "0" * 64
STAGE_STATUSES = {"pending", "in_progress", "completed", "blocked"}


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try: os.unlink(temp_name)
        except FileNotFoundError: pass
        raise


def _atomic_jsonl_append(path: Path, entry: dict[str, Any]) -> None:
    prior = path.read_bytes() if path.exists() else b""
    line = (json.dumps(entry, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(prior); handle.write(line); handle.flush(); os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try: os.unlink(temp_name)
        except FileNotFoundError: pass
        raise


class ProductionShell:
    def __init__(self, root: str | Path):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        self.receipt_path = self.root / "project-receipt.json"
        self.decisions = self.root / "decision-log.jsonl"
        self.checkpoint = self.root / "checkpoint.json"
        self.checkpoint_history = self.root / "checkpoint-history.jsonl"
        self.receipt_data: dict[str, Any] | None = None

    def receipt(self, blueprint: dict[str, Any]) -> dict[str, Any]:
        validate_blueprint(blueprint)
        mode, profile = blueprint["mode"], blueprint["production_profile"]
        descriptor = route(mode, profile)
        result = {"schema_version": 1, "blueprint_id": blueprint["blueprint_id"], "blueprint_sha256": canonical_sha256(blueprint), "mode": mode, "production_profile": profile, "route_id": descriptor["route_id"], "route_sha256": route_sha256(mode, profile)}
        if self.receipt_path.exists():
            existing = json.loads(self.receipt_path.read_text(encoding="utf-8"))
            if existing != result: raise ValueError("project receipt is immutable")
        else:
            _atomic_json(self.receipt_path, result)
        self.receipt_data = result
        return result

    def _load_receipt(self) -> dict[str, Any]:
        if self.receipt_data is None:
            if not self.receipt_path.exists(): raise ValueError("project receipt is missing")
            self.receipt_data = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        expected = {"schema_version", "blueprint_id", "blueprint_sha256", "mode", "production_profile", "route_id", "route_sha256"}
        if not expected <= self.receipt_data.keys(): raise ValueError("receipt is incomplete")
        descriptor = route(self.receipt_data["mode"], self.receipt_data["production_profile"])
        if self.receipt_data["route_id"] != descriptor["route_id"] or self.receipt_data["route_sha256"] != route_sha256(self.receipt_data["mode"], self.receipt_data["production_profile"]): raise ValueError("receipt route identity is invalid")
        return self.receipt_data

    def _decision_rows(self) -> list[dict[str, Any]]:
        if not self.decisions.exists(): return []
        return [json.loads(line) for line in self.decisions.read_text(encoding="utf-8").splitlines() if line.strip()]

    @staticmethod
    def _entry_hash(entry: dict[str, Any]) -> str:
        return canonical_sha256({k: v for k, v in entry.items() if k != "entry_hash"})

    def verify_decision_log(self) -> bool:
        previous = GENESIS_HASH; revisions: dict[str, int] = {}
        for row in self._decision_rows():
            required = {"id", "revision", "actor", "created_at", "decision", "payload", "prev_hash", "entry_hash"}
            if not required <= row.keys() or not isinstance(row["revision"], int) or row["revision"] < 1 or not isinstance(row["actor"], str) or not row["actor"] or not isinstance(row["payload"], dict): raise ValueError("malformed decision log entry")
            if row["prev_hash"] != previous or row["entry_hash"] != self._entry_hash(row): raise ValueError("decision log hash chain is invalid")
            prior = revisions.get(row["id"], 0)
            if row["revision"] != prior + 1: raise ValueError("decision revisions must be contiguous")
            if row["decision"] == "human_approval": self._validate_approval_payload(row)
            revisions[row["id"]] = row["revision"]; previous = row["entry_hash"]
        return True

    def _validate_approval_payload(self, row: dict[str, Any]) -> None:
        receipt = self._load_receipt()
        payload = row["payload"]
        if row.get("actor") != "human" or payload.get("stage") not in route(receipt["mode"], receipt["production_profile"])["approval_gates"] or payload.get("blueprint_sha256") != receipt["blueprint_sha256"] or not isinstance(payload.get("approved"), bool): raise ValueError("approval decision has invalid actor, stage, blueprint SHA, or approved state")

    def append_decision(self, decision: dict[str, Any]) -> dict[str, Any]:
        required = {"id", "revision", "actor", "created_at", "decision", "payload"}
        if not isinstance(decision, dict) or not required <= decision.keys() or not isinstance(decision["id"], str) or not decision["id"] or not isinstance(decision["revision"], int) or decision["revision"] < 1 or not isinstance(decision["actor"], str) or not decision["actor"] or not isinstance(decision["payload"], dict): raise ValueError("decision requires valid id, revision, actor, and payload")
        if decision["decision"] == "human_approval": self._validate_approval_payload(decision)
        self.verify_decision_log()
        rows = self._decision_rows(); prior = max((r["revision"] for r in rows if r["id"] == decision["id"]), default=0)
        if decision["revision"] != prior + 1: raise ValueError("decision revision must be the next append-only revision")
        entry = dict(decision); entry["prev_hash"] = rows[-1]["entry_hash"] if rows else GENESIS_HASH; entry["entry_hash"] = self._entry_hash(entry)
        _atomic_jsonl_append(self.decisions, entry)
        return entry

    def _approval_exists(self, stage: str) -> bool:
        self.verify_decision_log(); latest: dict[str, dict[str, Any]] = {}
        for row in self._decision_rows(): latest[row["id"]] = row
        receipt = self._load_receipt()
        for row in latest.values():
            payload = row["payload"]
            if row["decision"] == "human_approval" and payload.get("stage") == stage and payload.get("blueprint_sha256") == receipt["blueprint_sha256"] and payload.get("approved") is True: return True
        return False

    def _route_from_receipt(self) -> dict[str, Any]:
        receipt = self._load_receipt(); return route(receipt["mode"], receipt["production_profile"])

    def _initial_ledger(self, selected: dict[str, Any]) -> dict[str, str]:
        return {stage: "pending" for stage in selected["required_stages"]}

    def _validate_ledger(self, ledger: dict[str, Any], selected: dict[str, Any]) -> None:
        stages = selected["required_stages"]
        if not isinstance(ledger, dict) or set(ledger) != set(stages) or any(status not in STAGE_STATUSES for status in ledger.values()): raise ValueError("checkpoint stage ledger is invalid")
        for index, stage in enumerate(stages):
            if ledger[stage] != "pending" and any(ledger[prior] != "completed" for prior in stages[:index]): raise ValueError("checkpoint ledger skips a prior stage")
        for stage in selected["approval_gates"]:
            if ledger[stage] == "completed" and not self._approval_exists(stage): raise ValueError("checkpoint ledger contains revoked approval")

    def save_checkpoint(self, stage: str, status: str = "pending", *, blueprint_sha256: str | None = None, mode: str | None = None, production_profile: str | None = None, **state: Any) -> dict[str, Any]:
        receipt = self._load_receipt(); selected = self._route_from_receipt()
        current = self.resume() if self.checkpoint.exists() else None
        if blueprint_sha256 and blueprint_sha256 != receipt["blueprint_sha256"]: raise ValueError("checkpoint blueprint SHA does not match receipt")
        if mode is not None and mode != receipt["mode"] or production_profile is not None and production_profile != receipt["production_profile"]: raise ValueError("checkpoint route spoof does not match receipt")
        if stage not in selected["required_stages"] or status not in STAGE_STATUSES: raise ValueError("stage/status is not valid for receipt route")
        ledger = dict(current["ledger"] if current else self._initial_ledger(selected))
        if current and ledger[stage] == "completed" and status != "completed": raise ValueError("completed stage cannot be silently reopened")
        ledger[stage] = status
        self._validate_ledger(ledger, selected)
        self.verify_decision_log(); previous_checkpoint = GENESIS_HASH; previous_history = GENESIS_HASH
        if self.checkpoint.exists():
            previous = json.loads(self.checkpoint.read_text(encoding="utf-8")); previous_checkpoint = previous["checkpoint_sha256"]
        history_entries = self._history_rows()
        if history_entries: previous_history = history_entries[-1]["history_entry_hash"]
        if self.checkpoint.exists():
            archived = {"previous_history_entry_hash": previous_history, "checkpoint": previous}
            archived["history_entry_hash"] = canonical_sha256(archived)
            _atomic_jsonl_append(self.checkpoint_history, archived)
            previous_history = archived["history_entry_hash"]
        checkpoint = {"schema_version": 1, "blueprint_sha256": receipt["blueprint_sha256"], "mode": receipt["mode"], "production_profile": receipt["production_profile"], "route_id": receipt["route_id"], "route_sha256": receipt["route_sha256"], "stage": stage, "status": status, "ledger": ledger, "state": state, "previous_checkpoint_sha256": previous_checkpoint, "previous_history_entry_hash": previous_history}
        checkpoint["checkpoint_sha256"] = canonical_sha256(checkpoint); _atomic_json(self.checkpoint, checkpoint); return checkpoint

    def _history_rows(self) -> list[dict[str, Any]]:
        if not self.checkpoint_history.exists(): return []
        return [json.loads(line) for line in self.checkpoint_history.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _verify_checkpoint_chain(self, current: dict[str, Any]) -> None:
        previous_history = GENESIS_HASH; previous_checkpoint = GENESIS_HASH
        for row in self._history_rows():
            if row.get("previous_history_entry_hash") != previous_history or row.get("history_entry_hash") != canonical_sha256({"previous_history_entry_hash": row.get("previous_history_entry_hash"), "checkpoint": row.get("checkpoint")}): raise ValueError("checkpoint history chain is invalid")
            archived = row["checkpoint"]
            if archived.get("previous_checkpoint_sha256") != previous_checkpoint or archived.get("checkpoint_sha256") != canonical_sha256({k: v for k, v in archived.items() if k != "checkpoint_sha256"}): raise ValueError("checkpoint history checkpoint link is invalid")
            previous_history = row["history_entry_hash"]; previous_checkpoint = archived["checkpoint_sha256"]
        if current.get("previous_checkpoint_sha256") != previous_checkpoint or current.get("previous_history_entry_hash") != previous_history: raise ValueError("current checkpoint does not link to history")

    def resume(self) -> dict[str, Any] | None:
        if not self.checkpoint.exists(): return None
        receipt = self._load_receipt(); self.verify_decision_log(); current = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        if current.get("checkpoint_sha256") != canonical_sha256({k: v for k, v in current.items() if k != "checkpoint_sha256"}): raise ValueError("checkpoint integrity is invalid")
        if current.get("blueprint_sha256") != receipt["blueprint_sha256"] or current.get("route_id") != receipt["route_id"] or current.get("route_sha256") != receipt["route_sha256"]: raise ValueError("checkpoint receipt binding is invalid")
        selected = self._route_from_receipt()
        if current.get("stage") not in selected["required_stages"] or current.get("status") not in STAGE_STATUSES: raise ValueError("checkpoint stage/status is invalid")
        self._validate_ledger(current.get("ledger"), selected)
        self._verify_checkpoint_chain(current); return current
