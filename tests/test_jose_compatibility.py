"""joserfc protects addresses and preserves existing compact JWE payloads."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from joserfc import jwk, jwt

from app.core.local_credentials import decrypt, encrypt
from app.modules.auth.oauth import _validated_google_id_token
from app.modules.support.address import protect_address, reveal_address


def test_address_jwe_round_trip_and_legacy_authlib_payload() -> None:
    secret = "legacy-support-address-key-secret-0123456789"
    config = SimpleNamespace(
        support_recipient_key=secret,
        app_env="production",
        use_test_adapters=False,
    )
    legacy_ciphertext = (
        "eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0.."
        "q6tAJLPeYiREMfJY.SPuzrY_HOTIE1PXFubQEyy1dqg."
        "dmqn93XBCOBWfJwi9v4o8w"
    )

    assert reveal_address(config, legacy_ciphertext) == "legacy@example.test"
    assert reveal_address(config, protect_address(config, "new@example.test")) == (
        "new@example.test"
    )


def test_local_credentials_jwe_round_trip() -> None:
    secret = "development-local-integration-key-0123456789"
    config = SimpleNamespace(app_env="development", local_integration_key=secret)
    credentials = {"access_token": "test-access", "refresh_token": "test-refresh"}

    assert decrypt(config, encrypt(config, credentials)) == credentials


def test_google_oidc_signature_and_required_claims_are_validated() -> None:
    key_set = jwk.KeySet.generate_key_set(
        "RSA",
        2048,
        parameters={"kid": "google-test-key", "use": "sig", "alg": "RS256"},
        count=1,
    )
    private_key = key_set.keys[0]
    public_keys = {"keys": [private_key.as_dict(private=False)]}
    client_id = "google-client.test"
    nonce = "expected-nonce"
    claims = {
        "iss": "accounts.google.com",
        "aud": client_id,
        "exp": int((datetime.now(UTC) + timedelta(minutes=1)).timestamp()),
        "nonce": nonce,
        "sub": "google-subject",
    }

    def signed_token(payload: dict) -> str:
        return jwt.encode(
            {"alg": "RS256", "kid": private_key.kid},
            payload,
            private_key,
            algorithms=["RS256"],
        )

    token = signed_token(claims)

    verified = _validated_google_id_token(token, public_keys, client_id, nonce)

    assert verified["sub"] == "google-subject"
    with pytest.raises(Exception):
        _validated_google_id_token(token, public_keys, "different-client", nonce)
    with pytest.raises(ValueError, match="nonce"):
        _validated_google_id_token(token, public_keys, client_id, "different-nonce")

    invalid_issuer = {**claims, "iss": "https://attacker.example"}
    with pytest.raises(Exception):
        _validated_google_id_token(
            signed_token(invalid_issuer), public_keys, client_id, nonce
        )
    expired = {**claims, "exp": int(datetime.now(UTC).timestamp()) - 1}
    with pytest.raises(Exception):
        _validated_google_id_token(signed_token(expired), public_keys, client_id, nonce)

    encoded_header, encoded_claims, encoded_signature = token.split(".")
    altered_signature = encoded_signature[:-1] + (
        "A" if encoded_signature[-1] != "A" else "B"
    )
    altered_token = ".".join((encoded_header, encoded_claims, altered_signature))
    with pytest.raises(Exception):
        _validated_google_id_token(altered_token, public_keys, client_id, nonce)
