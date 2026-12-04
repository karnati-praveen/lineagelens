import base64
import hashlib
import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

def compute_merkle_root(hashes: List[str]) -> Optional[str]:
    """Computes a basic Merkle Root from a list of SHA-256 hashes.

    An odd node is paired with itself, so [a, b, c] and [a, b, c, c] have the
    SAME root (the CVE-2012-2459 ambiguity). Distinct leaves are therefore a
    precondition and duplicates are refused rather than silently accepted;
    chain hashes are always distinct (each commits to its record uuid and
    predecessor).
    """
    if not hashes:
        return None
    if len(set(hashes)) != len(hashes):
        raise ValueError("duplicate leaves make the Merkle root ambiguous")
        
    current_level = hashes[:]
    
    while len(current_level) > 1:
        next_level = []
        for i in range(0, len(current_level), 2):
            left = current_level[i]
            right = current_level[i+1] if (i+1) < len(current_level) else left
            
            combined = left + right
            digest = hashlib.sha256(combined.encode('utf-8')).hexdigest()
            next_level.append(digest)
            
        current_level = next_level
        
    return current_level[0]

async def request_rfc3161_timestamp(merkle_root: str, *, tsa_url: str | None = None) -> str:
    """Obtain a real RFC 3161 timestamp token (base64 DER) for ``merkle_root``.

    There is no mock: without a configured TSA (``TSA_URL``) the caller gets a
    RuntimeError and must fail closed instead of persisting fake assurance. With
    one, the same minimal RFC 3161 client as the witness backend does the POST
    and only a *granted* PKIStatus is accepted (a refusing TSA still answers 200).
    """
    if tsa_url is None:
        from app.core.config import get_settings

        tsa_url = (get_settings().tsa_url or "").strip()
    if not tsa_url:
        logger.error("TSA notarization requested for root %s with no TSA configured", merkle_root)
        raise RuntimeError("No RFC 3161 TSA configured — refusing to fabricate a timestamp.")

    import asyncio

    from app.services.witness_service import submit_timestamp_request

    token = await asyncio.to_thread(submit_timestamp_request, tsa_url, merkle_root)
    return base64.b64encode(token).decode()
