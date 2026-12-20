"""A signature over the manifest, checked against an anchor the verifier holds.

The manifest carries the facts blob's digest, so one signature over one small
object covers the whole bundle. What this module is careful about is not the
cryptography - it is where the trust comes from.

## verify takes its anchors as an argument, and that is the whole design

`verify` cannot read a trusted key set from the environment, from the database,
or from the bundle. It takes one, explicitly, from the caller.

A verifier that reads its trust anchors from the same place the bundle came
from is not verifying anything. It is confirming that a file is internally
consistent, which anybody who wrote the file can arrange. The signature is
only worth something if the key was obtained over a channel the sender of the
bundle does not control - published on the partner's own domain, read out on a
call, pasted into a signed contract - and that channel is the operator's
problem, which is exactly why this module refuses to guess at it.

So there is no default. An empty trusted set refuses every bundle, including a
correctly signed one, because a verifier that trusts nothing has verified
nothing.

## The algorithm comes from the anchor, never from the bundle

Each `TrustedKey` declares its own algorithm, and a signature whose `alg`
disagrees with the anchor's is refused before any comparison.

That check is the one that stops a real attack rather than a theoretical one.
An ed25519 trust anchor is a PUBLIC key - published, by design, to anybody who
asks. If a verifier let the bundle choose the algorithm, an attacker could
take that public key, use it as an HMAC shared secret, sign a bundle of their
own claims with `alg: hmac-sha256`, and the verifier would compute the same
HMAC and pass it. Trusting the anchor's declared algorithm and not the file's
is what makes a published key safe to publish.

## What a signature here proves, and what it does not

**It proves the holder of a key produced these bytes.** Change one character of
a claim and the digest changes, the manifest changes, and the signature fails.

**It does not prove the claims are true, or extracted honestly.** A partner can
sign a bundle of inventions. The signature binds the bundle to a sender; it
says nothing about how the sender came by what is in it. That is why imported
facts land in quarantine at `confidence="inferred"` whatever their signature
says, and why promotion needs a human verifier rather than a passing check.

**With HMAC it does not prove WHO.** An HMAC key is shared, so the verifier can
produce any signature the signer could. It establishes that somebody holding
the shared secret produced the bundle, which between two parties who each
already trust the other is often enough, and which is worth nothing as evidence
to a third party. ed25519 does not have that property and is preferred wherever
it is available. `describe` says which one a given anchor gives you rather than
letting a report imply the stronger claim.

## Post-quantum: ed25519 + ML-DSA-65, both or nothing

ed25519, like every elliptic-curve and RSA signature, falls to a large enough
quantum computer: Shor's algorithm recovers the private key from the public
one, and the public key is published by design. A bundle verified years after
it was signed is exactly the case where that matters.

`ed25519+ml-dsa-65` signs the same bytes with both ed25519 and ML-DSA-65
(FIPS 204, NIST category 3) and accepts only if BOTH verify. It is a hybrid
rather than ML-DSA alone because ML-DSA is new and ed25519 is not: a break in
either one leaves the other standing. The anchor declares the hybrid, so a
bundle that strips the ML-DSA half and calls itself plain ed25519 is refused
by the same algorithm-from-the-anchor rule that stops HMAC confusion. Both
halves sign under a domain prefix, so the ed25519 half of a hybrid signature
is not a valid plain ed25519 signature over the same manifest.

A hybrid key is 64 bytes: the ed25519 seed then the ML-DSA seed. Its public
anchor is 1,984 bytes (32 + 1,952) and a signature 3,373 (64 + 3,309).
Declare it in `ECHO_MEMORY_EXCHANGE_KEYS` as `key_id:ed25519+ml-dsa-65:hex`;
a two-part `key_id:hex` entry keeps its old meaning, so no existing key
changes algorithm underneath its partners.

HMAC-SHA256 needs no replacement. Grover's algorithm at most halves a
symmetric key's strength, and a 128-bit floor is what `MIN_HMAC_KEY_BYTES`
already enforces.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass

from echo_memory.exchange.bundle import Manifest, canonical

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    HAVE_ED25519 = True
except ImportError:  # pragma: no cover - exercised by a deployment without it
    HAVE_ED25519 = False


def _mldsa_available() -> bool:
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
    except ImportError:  # pragma: no cover - cryptography older than ML-DSA
        return False
    # The module imports on a build whose OpenSSL lacks ML-DSA; using it is
    # the only real check.
    try:
        MLDSA65PrivateKey.from_seed_bytes(bytes(32))
    except UnsupportedAlgorithm:  # pragma: no cover - OpenSSL < 3.5
        return False
    return True


HAVE_MLDSA = _mldsa_available()
if HAVE_MLDSA:
    from cryptography.hazmat.primitives.asymmetric.mldsa import (
        MLDSA65PrivateKey,
        MLDSA65PublicKey,
    )

#: Signing keys, as `key_id:hexkey,key_id:hexkey`. For ed25519 the hex is a 32
#: byte private seed; for HMAC it is the shared secret. Read from the
#: environment and never from the database, for the reason
#: `attestation.KEY_ENV` gives: a key stored next to what it protects protects
#: nothing.
KEYS_ENV = "ECHO_MEMORY_EXCHANGE_KEYS"

#: Which of them signs. Explicit rather than "the only one", so that rotating
#: a key is adding the new one and then moving this, with both verifiable
#: throughout.
KEY_ID_ENV = "ECHO_MEMORY_EXCHANGE_KEY_ID"

ALG_ED25519 = "ed25519"
ALG_HMAC = "hmac-sha256"
ALG_HYBRID = "ed25519+ml-dsa-65"
ALGORITHMS = (ALG_ED25519, ALG_HMAC, ALG_HYBRID)

#: Byte lengths of the hybrid's parts. Private: ed25519 seed + ML-DSA seed.
MLDSA_SEED_BYTES = 32
MLDSA65_PUBLIC_BYTES = 1952
MLDSA65_SIGNATURE_BYTES = 3309
ED25519_SIGNATURE_BYTES = 64
HYBRID_PRIVATE_BYTES = 32 + MLDSA_SEED_BYTES
HYBRID_PUBLIC_BYTES = 32 + MLDSA65_PUBLIC_BYTES
#: Prefixed to the manifest before either half signs it, so neither half is a
#: valid signature in any other scheme over the same manifest.
HYBRID_DOMAIN = b"echo-mem/exchange-manifest/ed25519+ml-dsa-65\x00"

#: An ed25519 private seed and public key are both exactly this long.
ED25519_KEY_BYTES = 32

#: The shortest HMAC secret this will use. Not a cryptographic threshold - it
#: is the line below which a key is obviously a placeholder somebody meant to
#: replace, and signing with one of those is worse than not signing.
MIN_HMAC_KEY_BYTES = 16


class SignatureError(Exception):
    """A key or a signature is unusable, and the message says which."""


@dataclass(frozen=True, repr=False)
class TrustedKey:
    """One anchor: a key id, the algorithm it may be used with, and the key.

    The algorithm belongs here rather than on the signature because this is the
    side the verifier controls. See the module note on algorithm confusion.
    """

    key_id: str
    alg: str
    #: An ed25519 public key, or an HMAC shared secret.
    material: bytes

    def __repr__(self) -> str:
        """The id, the algorithm and a length. Never the material.

        For an HMAC anchor `material` IS the shared secret, and a frozen
        dataclass's generated repr prints it in full - including from inside a
        dict, which is the exact shape the logging helpers pass as
        `extra={"fields": ...}`. Anchors are handed to `check`, whose whole
        job is composing operator-facing refusal text, so the distance between
        this object and a log line is one accidental interpolation. That is a
        leak no reviewer would catch, because `f"{anchor}"` looks harmless.

        Redacting here rather than at each call site means the safe thing is
        what happens by default and there is no site to forget. `describe`
        and `alg` already carry everything a report legitimately needs.
        """
        return (
            f"TrustedKey(key_id={self.key_id!r}, alg={self.alg!r}, "
            f"material=<{len(self.material)} bytes redacted>)"
        )

    def describe(self) -> str:
        """What this anchor's signatures are worth, in one phrase, so a report
        cannot imply the stronger claim."""
        if self.alg == ALG_HYBRID:
            return (
                f"{self.key_id}: ed25519 + ML-DSA-65, so a signature could only "
                f"have been made by the holder of the private key, and forging "
                f"one needs both schemes broken, one of them post-quantum"
            )
        if self.alg == ALG_ED25519:
            return (
                f"{self.key_id}: ed25519, so a signature could only have been "
                f"made by the holder of the private key"
            )
        return (
            f"{self.key_id}: hmac-sha256 over a shared secret, so a signature "
            f"proves somebody holding that secret made this bundle - which "
            f"includes you, and is therefore not evidence to a third party"
        )


def preferred_alg() -> str:
    """ed25519 when `cryptography` is installed, HMAC otherwise.

    HMAC is a fallback rather than a choice: it cannot identify a sender to
    anybody but the two parties sharing the key. A deployment that falls back
    should know it did, which is what `describe` is for.
    """
    return ALG_ED25519 if HAVE_ED25519 else ALG_HMAC


def _parse_key_specs(spec: str) -> dict[str, tuple[str | None, bytes]]:
    """`key_id:hexkey` (algorithm inferred, as before) or `key_id:alg:hexkey`."""
    keys: dict[str, tuple[str | None, bytes]] = {}
    for entry in spec.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) == 2:
            key_id, alg, hexkey = parts[0], None, parts[1]
        elif len(parts) == 3:
            key_id, alg, hexkey = parts
            if alg not in ALGORITHMS:
                raise SignatureError(
                    f"{KEYS_ENV} entry for {key_id!r} names algorithm {alg!r}, "
                    f"expected one of {ALGORITHMS}"
                )
        else:
            key_id, alg, hexkey = "", None, ""
        if not key_id or not hexkey:
            raise SignatureError(
                f"{KEYS_ENV} entry {entry!r} is not key_id:hexkey or key_id:alg:hexkey"
            )
        try:
            keys[key_id] = (alg, bytes.fromhex(hexkey))
        except ValueError:
            raise SignatureError(f"{KEYS_ENV} entry for {key_id!r} is not hex") from None
    return keys


def _parse_keys(spec: str) -> dict[str, bytes]:
    return {k: material for k, (_alg, material) in _parse_key_specs(spec).items()}


def signing_keys(env: Mapping[str, str] | None = None) -> dict[str, bytes]:
    """Every key this deployment can sign with, by id."""
    env = env if env is not None else os.environ
    return _parse_keys(env.get(KEYS_ENV, ""))


def declared_alg(key_id: str, env: Mapping[str, str] | None = None) -> str | None:
    """The algorithm a key's entry names, or None for a two-part legacy entry."""
    env = env if env is not None else os.environ
    entry = _parse_key_specs(env.get(KEYS_ENV, "")).get(key_id)
    return entry[0] if entry else None


def current_key_id(env: Mapping[str, str] | None = None) -> str | None:
    env = env if env is not None else os.environ
    return env.get(KEY_ID_ENV) or None


def _signing_key(env: Mapping[str, str] | None, alg: str) -> tuple[str, bytes]:
    keys = signing_keys(env)
    if not keys:
        raise SignatureError(
            f"no signing key: set {KEYS_ENV} to key_id:hexkey[,...]. An "
            f"unsigned bundle can be built, but no importer will accept one."
        )
    key_id = current_key_id(env)
    if key_id is None:
        raise SignatureError(
            f"set {KEY_ID_ENV} to which of {', '.join(sorted(keys))} signs. "
            f"Picking one implicitly makes a key rotation invisible."
        )
    if key_id not in keys:
        raise SignatureError(
            f"{KEY_ID_ENV} is {key_id!r}, which is not in {KEYS_ENV} "
            f"({', '.join(sorted(keys)) or 'empty'})"
        )
    material = keys[key_id]
    if alg == ALG_ED25519 and len(material) != ED25519_KEY_BYTES:
        raise SignatureError(
            f"key {key_id!r} is {len(material)} bytes; an ed25519 private "
            f"seed is {ED25519_KEY_BYTES}"
        )
    if alg == ALG_HYBRID and len(material) != HYBRID_PRIVATE_BYTES:
        raise SignatureError(
            f"key {key_id!r} is {len(material)} bytes; an {ALG_HYBRID} key is "
            f"{HYBRID_PRIVATE_BYTES}: the ed25519 seed, then the ML-DSA seed"
        )
    if alg == ALG_HMAC and len(material) < MIN_HMAC_KEY_BYTES:
        raise SignatureError(
            f"key {key_id!r} is {len(material)} bytes; refusing to sign with "
            f"fewer than {MIN_HMAC_KEY_BYTES}"
        )
    return key_id, material


def sign(
    manifest_without_sig: dict,
    *,
    alg: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Sign a manifest body, returning {"alg", "key_id", "value"}.

    The body must be the manifest WITHOUT its signature field, which is what
    `Manifest.unsigned` returns. A signature cannot cover itself, and the
    bytes signed are `canonical(body)` so that the verifier reconstructs
    exactly what was signed from the manifest it received.
    """
    if alg is None:
        key_id = current_key_id(env)
        alg = (declared_alg(key_id, env) if key_id else None) or preferred_alg()
    if alg not in ALGORITHMS:
        raise SignatureError(f"unknown algorithm {alg!r}, expected one of {ALGORITHMS}")
    if alg == ALG_ED25519 and not HAVE_ED25519:
        raise SignatureError(
            "ed25519 needs the `cryptography` package, which is not installed "
            f"here. Pass alg={ALG_HMAC!r} to sign with a shared secret instead."
        )
    if alg == ALG_HYBRID and not HAVE_MLDSA:
        raise SignatureError(
            f"{ALG_HYBRID} needs ML-DSA, which this `cryptography` build lacks "
            f"(it needs cryptography 47+ on OpenSSL 3.5+). Refusing to fall back "
            f"to a signature that is not post-quantum."
        )

    key_id, material = _signing_key(env, alg)
    body = canonical(manifest_without_sig)

    if alg == ALG_HYBRID:
        value = _hybrid_sign(material, body).hex()
    elif alg == ALG_ED25519:
        value = Ed25519PrivateKey.from_private_bytes(material).sign(body).hex()
    else:
        value = hmac.new(material, body, hashlib.sha256).hexdigest()
    return {"alg": alg, "key_id": key_id, "value": value}


def trust_anchor(key_id: str, *, env: Mapping[str, str] | None = None) -> TrustedKey:
    """The anchor an exporter publishes so a partner can verify its bundles.

    For ed25519 this derives the PUBLIC key, which is safe to publish anywhere.
    For HMAC there is nothing to derive - the anchor is the shared secret - so
    this returns it and the caller must deliver it over a channel the bundle
    does not travel on. Publishing an HMAC anchor lets anybody sign as you.
    """
    keys = signing_keys(env)
    if key_id not in keys:
        raise SignatureError(f"no signing key {key_id!r} in {KEYS_ENV}")
    material = keys[key_id]
    declared = declared_alg(key_id, env)
    if declared == ALG_HYBRID:
        if not (HAVE_ED25519 and HAVE_MLDSA):
            raise SignatureError(f"{ALG_HYBRID} needs `cryptography` with ML-DSA")
        if len(material) != HYBRID_PRIVATE_BYTES:
            raise SignatureError(
                f"key {key_id!r} is {len(material)} bytes; an {ALG_HYBRID} key "
                f"is {HYBRID_PRIVATE_BYTES}"
            )
        return TrustedKey(key_id=key_id, alg=ALG_HYBRID, material=_hybrid_public(material))
    if declared == ALG_HMAC:
        return TrustedKey(key_id=key_id, alg=ALG_HMAC, material=material)
    if HAVE_ED25519 and len(material) == ED25519_KEY_BYTES:
        public = Ed25519PrivateKey.from_private_bytes(material).public_key()
        return TrustedKey(
            key_id=key_id,
            alg=ALG_ED25519,
            material=public.public_bytes_raw(),
        )
    return TrustedKey(key_id=key_id, alg=ALG_HMAC, material=material)


def parse_anchors(spec: str) -> dict[str, TrustedKey]:
    """Trust anchors from `key_id:alg:hexkey[,...]`, for the CLI.

    The algorithm is in the spec because the operator supplying the anchor is
    the one who knows what it is. A format that left it out would have to infer
    it from the key's length, and a 32 byte HMAC secret and an ed25519 public
    key are both 32 bytes - which is precisely the confusion the verifier
    refuses to be exposed to.
    """
    anchors: dict[str, TrustedKey] = {}
    for entry in spec.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            raise SignatureError(f"trusted key {entry!r} is not key_id:alg:hexkey")
        key_id, alg, hexkey = (p.strip() for p in parts)
        if alg not in ALGORITHMS:
            raise SignatureError(
                f"trusted key {key_id!r} names algorithm {alg!r}, expected one of {ALGORITHMS}"
            )
        try:
            material = bytes.fromhex(hexkey)
        except ValueError:
            raise SignatureError(f"trusted key {key_id!r} is not hex") from None
        anchors[key_id] = TrustedKey(key_id=key_id, alg=alg, material=material)
    return anchors


def check(
    manifest: Manifest,
    *,
    anchors: Mapping[str, TrustedKey],
) -> tuple[bool, str]:
    """Whether this manifest's signature holds, and why.

    Returns a reason either way, because every caller has to report one. An
    importer that can only say "rejected" leaves an operator unable to tell a
    bundle signed with a key they have not been given from a bundle somebody
    has altered, and those have opposite responses.
    """
    signature = manifest.signature
    if not signature:
        return False, (
            "the bundle is unsigned. An unsigned bundle has no sender, so "
            "there is nothing to trust and nothing to hold responsible."
        )
    if not anchors:
        return False, (
            "no trusted keys were supplied, so no signature can be accepted. "
            "A verifier with an empty anchor set has verified nothing, and "
            "this refuses rather than treating that as a pass."
        )

    key_id = signature.get("key_id")
    alg = signature.get("alg")
    value = signature.get("value")
    if not (key_id and alg and value):
        return False, (
            f"the signature is incomplete: alg={alg!r}, key_id={key_id!r}, "
            f"value present={bool(value)}"
        )

    anchor = anchors.get(str(key_id))
    if anchor is None:
        return False, (
            f"signed with key {key_id!r}, which is not a trusted key here "
            f"(trusted: {', '.join(sorted(anchors)) or 'none'}). An "
            f"unknown key is a refusal, never a pass: accepting one would "
            f"make the anchor set decorative."
        )

    # Before any comparison. See the module note: an ed25519 anchor is public,
    # so letting the bundle choose HMAC would let anyone holding that public
    # key sign as its owner.
    if anchor.alg != alg:
        return False, (
            f"key {key_id!r} is trusted for {anchor.alg} and this bundle is "
            f"signed with {alg}. The algorithm comes from the trust anchor, "
            f"not from the bundle."
        )

    body = canonical(manifest.unsigned())
    try:
        raw = bytes.fromhex(str(value))
    except ValueError:
        return False, f"the signature value for key {key_id!r} is not hex"

    if alg == ALG_HYBRID:
        if not (HAVE_ED25519 and HAVE_MLDSA):
            return False, (
                f"this bundle is signed with {ALG_HYBRID} and ML-DSA is not "
                f"available here, so the signature cannot be checked. Not "
                f"accepted: an unverifiable signature is not a verified one."
            )
        if len(anchor.material) != HYBRID_PUBLIC_BYTES:
            return False, (
                f"trusted key {key_id!r} is {len(anchor.material)} bytes; an "
                f"{ALG_HYBRID} public key is {HYBRID_PUBLIC_BYTES}"
            )
        if len(raw) != ED25519_SIGNATURE_BYTES + MLDSA65_SIGNATURE_BYTES:
            return False, _altered(key_id)
        if not _hybrid_verify(anchor.material, raw, body):
            return False, _altered(key_id)
        return True, f"{ALG_HYBRID} signature by {key_id!r} is valid, both halves"

    if alg == ALG_ED25519:
        if not HAVE_ED25519:
            return False, (
                "this bundle is signed with ed25519 and `cryptography` is not "
                "installed here, so the signature cannot be checked. Not "
                "accepted: an unverifiable signature is not a verified one."
            )
        try:
            Ed25519PublicKey.from_public_bytes(anchor.material).verify(raw, body)
        except InvalidSignature:
            return False, _altered(key_id)
        except ValueError as e:
            return False, f"trusted key {key_id!r} is not a usable ed25519 public key: {e}"
        return True, f"ed25519 signature by {key_id!r} is valid"

    expected = hmac.new(anchor.material, body, hashlib.sha256).digest()
    # Constant time, so that a verifier cannot be used as an oracle to
    # discover a valid signature byte by byte.
    if not hmac.compare_digest(expected, raw):
        return False, _altered(key_id)
    return True, (
        f"hmac-sha256 signature by {key_id!r} is valid, which proves a holder "
        f"of that shared secret built this bundle and no more"
    )


def _hybrid_sign(material: bytes, body: bytes) -> bytes:
    message = HYBRID_DOMAIN + body
    ed = Ed25519PrivateKey.from_private_bytes(material[:32]).sign(message)
    pq = MLDSA65PrivateKey.from_seed_bytes(material[32:]).sign(message)
    return ed + pq


def _hybrid_public(material: bytes) -> bytes:
    ed = Ed25519PrivateKey.from_private_bytes(material[:32]).public_key()
    pq = MLDSA65PrivateKey.from_seed_bytes(material[32:]).public_key()
    return ed.public_bytes_raw() + pq.public_bytes_raw()


def _hybrid_verify(public: bytes, raw: bytes, body: bytes) -> bool:
    """True only if BOTH halves verify. Both are always checked."""
    message = HYBRID_DOMAIN + body
    ed_sig, pq_sig = raw[:ED25519_SIGNATURE_BYTES], raw[ED25519_SIGNATURE_BYTES:]
    ok = True
    try:
        Ed25519PublicKey.from_public_bytes(public[:32]).verify(ed_sig, message)
    except (InvalidSignature, ValueError):
        ok = False
    try:
        MLDSA65PublicKey.from_public_bytes(public[32:]).verify(pq_sig, message)
    except (InvalidSignature, ValueError):
        ok = False
    return ok


def _altered(key_id) -> str:
    return (
        f"the signature does not match the manifest. Something changed after "
        f"{key_id!r} signed it, or it was signed for a different manifest. "
        f"Nothing from this bundle is written."
    )


def verify(manifest: Manifest, *, anchors: Mapping[str, TrustedKey]) -> bool:
    """Whether this manifest's signature holds, against anchors the caller
    supplies.

    `anchors` is a required keyword argument and there is no default. A
    verifier that read its trust anchors from the same place the bundle came
    from would not be verifying anything; see the module note.

    `check` returns the same answer with the reason attached, and every caller
    that reports to a person should use that instead.
    """
    ok, _reason = check(manifest, anchors=anchors)
    return ok
