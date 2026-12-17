"""Face ID lock for Engine-1 (17 Dec 2026).

Uses passkeys (WebAuthn): the iPhone keeps the private key and unlocks it with Face ID; the server only stores
the public key. Signing in with Face ID gives the same session as the password, and after LOCK_MIN minutes away
(the app in the background or closed) the next request needs Face ID (or the password) again.
"""
import json
import os
import secrets
import threading
import time

from webauthn import (generate_authentication_options, generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)


class Passkeys:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.challenges = {}            # sid -> (kind, challenge bytes, time)
        self.seen = {}                  # sid -> last request time (unlocked)
        self.d = {"keys": [], "lock_min": 5, "on": True}
        if os.path.exists(path):
            try:
                self.d.update(json.load(open(path)))
            except Exception:
                pass

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # ---- state
    def enabled(self):
        return bool(self.d["keys"]) and self.d.get("on", True)

    def status(self):
        return {"has": bool(self.d["keys"]), "on": self.d.get("on", True), "lock_min": self.d.get("lock_min", 5),
                "devices": [{"id": k["id"][:10], "name": k.get("name", "iPhone"), "added": k.get("added", "")}
                            for k in self.d["keys"]]}

    def settings(self, on=None, lock_min=None):
        with self.lock:
            if on is not None:
                self.d["on"] = bool(on)
            if lock_min is not None:
                self.d["lock_min"] = max(1, min(240, int(lock_min)))
            self._save()

    def remove_all(self):
        with self.lock:
            self.d["keys"] = []
            self._save()

    # ---- session lock: a valid cookie is not enough once the app has been away for lock_min minutes
    def new_sid(self):
        sid = secrets.token_urlsafe(24)
        self.seen[sid] = time.time()
        return sid

    def touch(self, sid):
        """True if this session may continue (and refreshes it)."""
        if not self.enabled():
            return True
        t = self.seen.get(sid or "")
        if not t or time.time() - t > self.d.get("lock_min", 5) * 60:
            self.seen.pop(sid or "", None)
            return False
        self.seen[sid] = time.time()
        return True

    # ---- registration (signed-in only)
    def reg_options(self, sid, rp_id):
        opts = generate_registration_options(
            rp_id=rp_id, rp_name="Engine-1", user_id=b"engine1-owner", user_name="Engine-1",
            user_display_name="Engine-1",
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in self.d["keys"]],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED))
        self.challenges[sid] = ("reg", opts.challenge, time.time())
        return json.loads(options_to_json(opts))

    def reg_verify(self, sid, cred, rp_id, origin, name="iPhone"):
        kind, ch, t = self.challenges.pop(sid, (None, None, 0))
        if kind != "reg" or time.time() - t > 300:
            raise ValueError("setup timed out, try again")
        v = verify_registration_response(credential=cred, expected_challenge=ch, expected_rp_id=rp_id,
                                         expected_origin=origin, require_user_verification=True)
        with self.lock:
            self.d["keys"].append({"id": bytes_to_base64url(v.credential_id),
                                   "pub": bytes_to_base64url(v.credential_public_key),
                                   "count": v.sign_count, "name": name[:30],
                                   "added": time.strftime("%Y-%m-%d %H:%M")})
            self.d["on"] = True
            self._save()

    # ---- sign in / unlock (public)
    def auth_options(self, rp_id):
        tok = secrets.token_urlsafe(16)
        opts = generate_authentication_options(
            rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in self.d["keys"]])
        now = time.time()
        for k in [k for k, v in self.challenges.items() if now - v[2] > 300]:
            self.challenges.pop(k, None)
        self.challenges["auth:" + tok] = ("auth", opts.challenge, now)
        return tok, json.loads(options_to_json(opts))

    def auth_verify(self, tok, cred, rp_id, origin):
        kind, ch, t = self.challenges.pop("auth:" + (tok or ""), (None, None, 0))
        if kind != "auth" or time.time() - t > 300:
            raise ValueError("Face ID timed out, try again")
        cid = cred.get("id") or cred.get("rawId")
        key = next((k for k in self.d["keys"] if k["id"] == cid), None)
        if not key:
            raise ValueError("this passkey isn't registered on Engine-1")
        v = verify_authentication_response(credential=cred, expected_challenge=ch, expected_rp_id=rp_id,
                                           expected_origin=origin, credential_public_key=base64url_to_bytes(key["pub"]),
                                           credential_current_sign_count=key.get("count", 0),
                                           require_user_verification=True)
        with self.lock:
            key["count"] = v.new_sign_count
            key["used"] = time.strftime("%Y-%m-%d %H:%M")
            self._save()
        return True
