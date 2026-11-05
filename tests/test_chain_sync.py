"""theustadlib/chain.py has a twin: theustad_verify/chain.py in theustad-verify.

That repository ships this same file so anyone can check a TheUstad audit
log without TheUstad.  If the copies drift, a log written here can hold a
record the public writer refuses, as the "external" record kind did on
Nov 5, 2026.  The hash is pinned on both sides: change chain.py here and this
test (and its twin, theustad-verify's tests/test_upstream_sync.py) fails until
the other copy and both hashes match.
"""

import hashlib
from pathlib import Path

CHAIN = Path(__file__).resolve().parents[1] / "theustadlib" / "chain.py"
CHAIN_SHA256 = "276340ccfd94bd40825690c8fd9f4e50ace4e6afdbb7705438fabb2033780fcc"


def test_chain_is_the_same_file_theustad_verify_ships():
    # Line endings normalised: Git checks the file out with CRLF on Windows.
    actual = hashlib.sha256(CHAIN.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert actual == CHAIN_SHA256, (
        "theustadlib/chain.py changed. Make the same change in theustad-verify's "
        "theustad_verify/chain.py, then set CHAIN_SHA256 here and in its "
        "tests/test_upstream_sync.py to the new hash."
    )
