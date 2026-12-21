"""The post-quantum hybrid: ed25519 + ML-DSA-65, accepted only if both hold.

What can go wrong is not the lattice maths, which is somebody else's library.
It is a downgrade: a verifier that accepts the ed25519 half alone, or a bundle
that strips the ML-DSA half and calls itself plain ed25519, gives back exactly
the quantum exposure the hybrid exists to remove.
"""

from __future__ import annotations

import pytest

from echo_memory.exchange import bundle, sign

HYBRID = "33" * 32 + "44" * 32
ED_SEED = "11" * 32

ENV = {
    sign.KEYS_ENV: f"q1:{sign.ALG_HYBRID}:{HYBRID},k1:{ED_SEED}",
    sign.KEY_ID_ENV: "q1",
}

pytestmark = pytest.mark.skipif(not sign.HAVE_MLDSA, reason="needs ML-DSA")


def _manifest() -> bundle.Manifest:
    return bundle.Manifest(
        format_version=bundle.FORMAT_VERSION,
        bundle_id="b-pq",
        deployment_id="dep-a",
        account="acct-a",
        memory="shared",
        created_at="2026-12-20T00:00:00+00:00",
        redaction_policy_id="minimal",
        fact_count=1,
        content_digest="sha256:" + "0" * 64,
        source_chain_head={"seq": 1, "digest": "sha256:beef", "keyed": False},
    )


def _signed(env=ENV) -> bundle.Manifest:
    m = _manifest()
    return m.signed(sign.sign(m.unsigned(), env=env))


def _anchors():
    return {"q1": sign.trust_anchor("q1", env=ENV)}


def test_ml_dsa_is_available_here():
    """Stated, so a build that loses ML-DSA learns it here and not from a
    partner whose verifier refuses every bundle."""
    assert sign.HAVE_MLDSA


def test_a_declared_hybrid_key_signs_with_the_hybrid_by_default():
    signature = _signed().signature
    assert signature["alg"] == sign.ALG_HYBRID
    assert len(bytes.fromhex(signature["value"])) == 64 + 3309


def test_round_trip_and_the_reason_says_both_halves():
    ok, reason = sign.check(_signed(), anchors=_anchors())
    assert ok and "both halves" in reason


def test_the_anchor_is_public_and_the_documented_size():
    anchor = sign.trust_anchor("q1", env=ENV)
    assert anchor.alg == sign.ALG_HYBRID
    assert len(anchor.material) == sign.HYBRID_PUBLIC_BYTES == 1984
    assert bytes.fromhex(HYBRID) not in anchor.material
    assert "ML-DSA-65" in anchor.describe()


def test_the_anchor_round_trips_through_parse_anchors():
    anchor = sign.trust_anchor("q1", env=ENV)
    parsed = sign.parse_anchors(f"q1:{anchor.alg}:{anchor.material.hex()}")
    assert sign.verify(_signed(), anchors=parsed)


def test_a_tampered_manifest_fails():
    m = _signed()
    forged = bundle.Manifest(**{**m.unsigned(), "fact_count": 2}).signed(m.signature)
    ok, reason = sign.check(forged, anchors=_anchors())
    assert not ok and "does not match" in reason


@pytest.mark.parametrize("half", ["ed25519", "ml-dsa"])
def test_a_corrupted_half_fails_alone(half):
    """Both halves are required: breaking either one refuses the bundle."""
    m = _signed()
    raw = bytearray(bytes.fromhex(m.signature["value"]))
    raw[3 if half == "ed25519" else 64 + 3] ^= 0xFF
    forged = _manifest().signed({**m.signature, "value": raw.hex()})
    assert not sign.verify(forged, anchors=_anchors())


def test_stripping_the_ml_dsa_half_is_refused():
    m = _signed()
    stripped = bytes.fromhex(m.signature["value"])[:64].hex()
    for alg in (sign.ALG_HYBRID, sign.ALG_ED25519):
        forged = _manifest().signed({**m.signature, "alg": alg, "value": stripped})
        assert not sign.verify(forged, anchors=_anchors()), alg


def test_the_ed25519_half_is_not_a_plain_ed25519_signature():
    """Domain separation: lifted out and presented against the ed25519 part of
    the anchor as an ordinary ed25519 key, it must not verify."""
    m = _signed()
    anchor = sign.trust_anchor("q1", env=ENV)
    plain = {"q1": sign.TrustedKey("q1", sign.ALG_ED25519, anchor.material[:32])}
    lifted = bytes.fromhex(m.signature["value"])[:64].hex()
    forged = _manifest().signed({**m.signature, "alg": sign.ALG_ED25519, "value": lifted})
    assert not sign.verify(forged, anchors=plain)


def test_a_plain_ed25519_bundle_is_refused_by_a_hybrid_anchor():
    env = {**ENV, sign.KEY_ID_ENV: "k1"}
    m = _manifest()
    signed = m.signed({**sign.sign(m.unsigned(), env=env), "key_id": "q1"})
    ok, reason = sign.check(signed, anchors=_anchors())
    assert not ok and "trusted for ed25519+ml-dsa-65" in reason


def test_a_hybrid_key_of_the_wrong_length_is_refused():
    env = {sign.KEYS_ENV: f"q1:{sign.ALG_HYBRID}:{'33' * 32}", sign.KEY_ID_ENV: "q1"}
    with pytest.raises(sign.SignatureError, match="64"):
        sign.sign(_manifest().unsigned(), env=env)


def test_a_two_part_key_keeps_its_old_algorithm():
    """No existing key changes algorithm underneath its partners."""
    env = {sign.KEYS_ENV: f"k1:{ED_SEED}", sign.KEY_ID_ENV: "k1"}
    assert sign.sign(_manifest().unsigned(), env=env)["alg"] == sign.ALG_ED25519
    assert sign.trust_anchor("k1", env=env).alg == sign.ALG_ED25519


def test_an_unknown_algorithm_in_a_key_spec_is_refused():
    env = {sign.KEYS_ENV: "q1:rsa-2048:abcd", sign.KEY_ID_ENV: "q1"}
    with pytest.raises(sign.SignatureError, match="rsa-2048"):
        sign.signing_keys(env)


def test_a_hybrid_anchor_never_renders_its_material():
    anchor = sign.trust_anchor("q1", env=ENV)
    assert anchor.material.hex() not in repr(anchor)
