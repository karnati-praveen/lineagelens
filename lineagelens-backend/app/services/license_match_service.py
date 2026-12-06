from __future__ import annotations
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol
logger = logging.getLogger(__name__)
_SHINGLE_K = 5
_CLEAN_THRESHOLD: float = 0.10
_MATCH_THRESHOLD: float = 0.35
_SCANNER_VERSION = "kgram-shingle-1"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_INSUFFICIENT_CORPUS = "insufficient_corpus"
STATUS_CLEAN_WITHIN_CORPUS = "clean_within_corpus"
STATUS_REVIEW = "review"
STATUS_MATCH = "match"
STATUS_SCAN_ERROR = "scan_error"
CLEAN_STATES = frozenset({"clean", STATUS_CLEAN_WITHIN_CORPUS})
@dataclass(frozen=True, slots=True)
class MatchResult:
    match_status: str
    best_match_license: str | None
    similarity: float
    scanner_version: str = _SCANNER_VERSION
    corpus_id: str | None = None
    corpus_digest: str | None = None
    corpus_size: int = 0
    match_threshold: float = _MATCH_THRESHOLD
    review_threshold: float = _CLEAN_THRESHOLD
    @property
    def coverage(self) -> str:
        """Human-readable coverage state for surfacing in certs/UI."""
        if self.match_status in (STATUS_NOT_CONFIGURED, STATUS_INSUFFICIENT_CORPUS):
            return "no_corpus"
        if self.match_status == STATUS_SCAN_ERROR:
            return "scan_failed"
        return "scanned"
def _corpus_digest(corpus: list[dict]) -> str | None:
    """Stable short digest of the corpus identity (sorted entry ids)."""
    if not corpus:
        return None
    ids = sorted(str(entry.get("id", "")) for entry in corpus)
    return hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:16]
def _classify(*, configured: bool, corpus: list[dict], best_sim: float, best_id: str | None,) -> MatchResult:
    """Map (corpus presence, similarity) to an honest MatchResult."""
    digest = _corpus_digest(corpus)
    common = dict(corpus_digest=digest, corpus_size=len(corpus),)
    if not configured:
        return MatchResult(STATUS_NOT_CONFIGURED, None, 0.0, **common)
    if not corpus:
        return MatchResult(STATUS_INSUFFICIENT_CORPUS, None, 0.0, **common)
    if best_sim >= _MATCH_THRESHOLD:
        status, lic = STATUS_MATCH, best_id
    elif best_sim >= _CLEAN_THRESHOLD:
        status, lic = STATUS_REVIEW, best_id
    else:
        status, lic = STATUS_CLEAN_WITHIN_CORPUS, None
    return MatchResult(status, lic, round(best_sim, 4), corpus_id=lic, **common)
class Matcher(Protocol):
    def scan(self, code: str) -> MatchResult: ...
def _normalize(code: str) -> list[str]:
    """Strip line/block comments, lowercase, tokenize on word boundaries."""
    code = re.sub(r"//[^\n]*", " ", code)
    code = re.sub(r"/\*.*?\*/", " ", code, flags=re.DOTALL)
    code = re.sub(r"#[^\n]*", " ", code)
    return re.findall(r"\w+", code.lower())
def compute_shingles(code: str, k: int = _SHINGLE_K) -> set[int]:
    """Return the set of k-gram shingle hashes for *code*."""
    tokens = _normalize(code)
    if not tokens:
        return set()
    if len(tokens) < k:
        gram_str = " ".join(tokens)
        h = int(hashlib.sha256(gram_str.encode()).hexdigest()[:16], 16)
        return {h}
    shingles: set[int] = set()
    for i in range(len(tokens) - k + 1):
        gram_str = " ".join(tokens[i : i + k])
        h = int(hashlib.sha256(gram_str.encode()).hexdigest()[:16], 16)
        shingles.add(h)
    return shingles
def _jaccard(a: set[int], b: set[int]) -> float:
    if not a and not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0
@lru_cache(maxsize=1)
def _load_corpus() -> list[dict]:
    """Load license fingerprint corpus from LICENSE_FINGERPRINT_PATH."""
    path = os.environ.get("LICENSE_FINGERPRINT_PATH", "").strip()
    if not path:
        return []
    if not os.path.isfile(path):
        logger.warning("LICENSE_FINGERPRINT_PATH %r does not exist — license matching disabled.", path)
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        logger.error("Failed to load license fingerprint corpus from %r: %s", path, exc)
        return []
def _is_corpus_configured() -> bool:
    """True if an operator has configured a corpus source (env path set)."""
    return bool(os.environ.get("LICENSE_FINGERPRINT_PATH", "").strip())
def corpus_summary() -> dict:
    """Current corpus identity/coverage, independent of any single record."""
    configured = _is_corpus_configured()
    corpus = _load_corpus() if configured else []
    return {"configured": configured, "corpusDigest": _corpus_digest(corpus), "corpusSize": len(corpus), "scannerVersion": _SCANNER_VERSION, "matchThreshold": _MATCH_THRESHOLD, "reviewThreshold": _CLEAN_THRESHOLD,}
def _best_match(code_shingles: set[int], corpus: list[dict]) -> tuple[float, str | None]:
    best_sim = 0.0
    best_id: str | None = None
    for entry in corpus:
        entry_shingles: set[int] = set(entry.get("shingles", []))
        sim = _jaccard(code_shingles, entry_shingles)
        if sim > best_sim:
            best_sim = sim
            best_id = entry.get("id")
    return best_sim, best_id
def _corpus_match(code_shingles: set[int]) -> MatchResult:
    """Compare *code_shingles* against the env-configured corpus (honest states)."""
    corpus = _load_corpus()
    best_sim, best_id = _best_match(code_shingles, corpus) if corpus else (0.0, None)
    return _classify(configured=_is_corpus_configured(), corpus=corpus, best_sim=best_sim, best_id=best_id,)
class LocalMatcher:
    """Deterministic offline k-gram shingle matcher."""
    def __init__(self, corpus: list[dict] | None = None) -> None:
        self._corpus = corpus
    def _effective_corpus(self) -> list[dict]:
        return self._corpus if self._corpus is not None else _load_corpus()
    def _configured(self) -> bool:
        return self._corpus is not None or _is_corpus_configured()
    def scan(self, code: str) -> MatchResult:
        return self.scan_shingles(compute_shingles(code))
    def scan_shingles(self, code_shingles: set[int]) -> MatchResult:
        """Match pre-computed shingles against this matcher's corpus."""
        corpus = self._effective_corpus()
        best_sim, best_id = _best_match(code_shingles, corpus) if corpus else (0.0, None)
        return _classify(configured=self._configured(), corpus=corpus, best_sim=best_sim, best_id=best_id,)
_default_matcher = LocalMatcher()
async def scan_and_record(session, record, *, matcher: Matcher | None = None) -> MatchResult:
    """Scan *record* for license contamination, persist the result, and return it."""
    m = matcher or _default_matcher
    code = record.inserted_code or ""
    proxy_scan = None
    if record.provenance_payload:
        proxy_scan = record.provenance_payload.get("licenseScan")
    try:
        if (proxy_scan and isinstance(proxy_scan, dict) and isinstance(proxy_scan.get("shingles"), list)):
            code_shingles = set(int(s) for s in proxy_scan["shingles"])
            if isinstance(m, LocalMatcher):
                result = m.scan_shingles(code_shingles)
            else:
                result = _corpus_match(code_shingles)
        else:
            result = m.scan(code)
    except Exception as exc:
        logger.error("License scan failed for record — recording scan_error: %s", exc)
        result = MatchResult(STATUS_SCAN_ERROR, None, 0.0)
    record.license_status = result.match_status
    record.license_match_license = result.best_match_license
    record.license_similarity = result.similarity
    if isinstance(record.provenance_payload, dict):
        record.provenance_payload = {**record.provenance_payload, "licenseScanResult": {"status": result.match_status, "scannerVersion": result.scanner_version, "corpusDigest": result.corpus_digest, "corpusSize": result.corpus_size, "matchThreshold": result.match_threshold, "reviewThreshold": result.review_threshold, "coverage": result.coverage,},}
    session.add(record)
    return result
