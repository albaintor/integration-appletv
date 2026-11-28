"""Exercise the real pyatv SRP implementation without an Apple TV."""

import binascii
import hashlib

from pyatv.auth.hap_srp import SRPAuthHandler
import pytest
from srptools import SRPContext, SRPServerSession, constants


@pytest.mark.parametrize("pin", ["0123", "6420", "0000"])
def test_hap_srp_pairing_with_real_dependency(pin):
    """Exercise the actual client/server SRP exchange and encrypted pairing data."""
    client = SRPAuthHandler()
    client.initialize()
    # This is the call that failed on the Remote with srptools 2.0.0.
    client.step1(pin)

    context = SRPContext(
        "Pair-Setup",
        pin,
        prime=constants.PRIME_3072,
        generator=constants.PRIME_3072_GEN,
        hash_func=hashlib.sha512,
    )
    _, verifier, salt = context.get_user_data_triplet()
    server = SRPServerSession(context, verifier)
    public, proof = client.step2(binascii.unhexlify(server.public), binascii.unhexlify(salt))
    server.process(binascii.hexlify(public).decode(), salt)
    assert server.verify_proof(binascii.hexlify(proof))
    assert client.shared_key == server.key
    assert client.step3(name="Test Remote")
