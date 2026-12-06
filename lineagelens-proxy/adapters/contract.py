"""Provider-collapse adapter contract (PART 5 #54)."""
from __future__ import annotations
from dataclasses import asdict, dataclass
ADAPTER_CONTRACT_VERSION = "1.0"
CANONICAL_EDIT_REQUIRED_FIELDS = frozenset({"tool_use_id", "tool_name", "edit_index", "file_path", "old_string", "new_string"})
RESULT_UNKNOWN = "unknown"
RESULT_CAPTURE_UNAVAILABLE = "capture_unavailable"
RESULT_CAPTURED = "captured"
class AdapterContractError(Exception):
    """Raised by the conformance kit when an adapter violates the contract."""
@dataclass(frozen=True)
class CanonicalEdit:
    """Typed mirror of the edit dict every adapter's parse function returns."""
    tool_use_id: str
    tool_name: str
    edit_index: int
    file_path: str
    old_string: str
    new_string: str
    def to_dict(self) -> dict:
        return asdict(self)
    @classmethod
    def from_dict(cls, d: dict) -> "CanonicalEdit":
        missing = CANONICAL_EDIT_REQUIRED_FIELDS - d.keys()
        if missing:
            raise AdapterContractError(f"edit dict missing required fields: {sorted(missing)}")
        return cls(tool_use_id=d["tool_use_id"], tool_name=d["tool_name"], edit_index=d["edit_index"], file_path=d["file_path"], old_string=d["old_string"], new_string=d["new_string"],)
@dataclass(frozen=True)
class AdapterCapability:
    """Static, per-adapter capability/fidelity declaration."""
    provider: str
    contract_version: str = ADAPTER_CONTRACT_VERSION
    supports_multi_edit: bool = False
    supports_streaming: bool = False
    supports_tool_results: bool = False
    fidelity: str = "full"
    def to_dict(self) -> dict:
        return asdict(self)
def validate_edit_dicts(edits: list[dict]) -> list[str]:
    """Return a list of contract violations for a batch of edit dicts (empty = OK)."""
    problems: list[str] = []
    for i, edit in enumerate(edits):
        missing = CANONICAL_EDIT_REQUIRED_FIELDS - edit.keys()
        if missing:
            problems.append(f"edit[{i}] missing required fields: {sorted(missing)}")
            continue
        for key in ("file_path", "old_string", "new_string", "tool_use_id", "tool_name"):
            if not isinstance(edit[key], str):
                problems.append(f"edit[{i}].{key} must be a string, got {type(edit[key]).__name__}")
        if not isinstance(edit["edit_index"], int):
            problems.append(f"edit[{i}].edit_index must be an int")
    return problems
def classify_capture_result(*, tool_name: str, mutating_tool_names: set[str], edits: list[dict], input_was_dict: bool,) -> str:
    """Classify what happened when parsing one tool call/use, for diagnostics."""
    if tool_name not in mutating_tool_names:
        return RESULT_UNKNOWN
    if edits:
        return RESULT_CAPTURED
    if not input_was_dict:
        return RESULT_CAPTURE_UNAVAILABLE
    return RESULT_UNKNOWN
