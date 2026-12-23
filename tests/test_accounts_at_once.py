"""Account changes that happen at the same moment."""

import threading

import pytest

from lokaleai import auth
from lokaleai.security import hash_password, totp_now, verify_password

PW = "correct horse battery"


def add(admin, name, role="viewer"):
    assert admin.post("/api/users", json={"username": name, "password": "long enough pw", "role": role}).status_code == 200
    return admin.ctx.db.one("SELECT id FROM users WHERE username=?", (name,))["id"]


def during_check(monkeypatch, change):
    """Run a change right after a password was checked, before the answer is used."""
    real = auth.verify_password

    def check(password, stored):
        ok = real(password, stored)
        monkeypatch.setattr(auth, "verify_password", real)
        change()
        return ok

    monkeypatch.setattr(auth, "verify_password", check)


def together(*calls):
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def go(i, call):
        gate.wait()
        out[i] = call().status_code

    threads = [threading.Thread(target=go, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return sorted(out)


@pytest.mark.parametrize("rehash", (False, True))
def test_login_and_password_change(admin, monkeypatch, rehash):
    db, new = admin.ctx.db, hash_password("another long password")
    uid = add(admin, "jan")
    before = db.one("SELECT COUNT(*) FROM sessions")[0]
    monkeypatch.setattr(auth, "needs_rehash", lambda _: rehash)
    during_check(monkeypatch, lambda: db.execute("UPDATE users SET pw_hash=? WHERE id=?", (new, uid)))
    assert admin.post("/api/auth/login", json={"username": "jan", "password": "long enough pw"}).status_code == 401
    assert db.one("SELECT COUNT(*) FROM sessions")[0] == before
    assert db.one("SELECT pw_hash FROM users WHERE id=?", (uid,))[0] == new


def test_login_with_an_older_hash_still_works(admin, monkeypatch):
    uid = add(admin, "jan")
    old = admin.ctx.db.one("SELECT pw_hash FROM users WHERE id=?", (uid,))[0]
    monkeypatch.setattr(auth, "needs_rehash", lambda _: True)
    assert admin.post("/api/auth/login", json={"username": "jan", "password": "long enough pw"}).status_code == 200
    now = admin.ctx.db.one("SELECT pw_hash FROM users WHERE id=?", (uid,))[0]
    assert now != old and verify_password("long enough pw", now)
    assert admin.get("/api/auth/status").json()["user"]["username"] == "jan"


def test_two_password_changes(admin, monkeypatch):
    db, new = admin.ctx.db, hash_password("set by someone else")
    during_check(monkeypatch, lambda: db.execute("UPDATE users SET pw_hash=? WHERE username='admin'", (new,)))
    assert admin.post("/api/auth/password", json={"current": PW, "new": "my own new password"}).status_code == 400
    assert db.one("SELECT pw_hash FROM users WHERE username='admin'")[0] == new


def test_login_and_removal(admin, monkeypatch):
    uid = add(admin, "jan")
    cookies = dict(admin.cookies)
    during_check(monkeypatch, lambda: admin.delete(f"/api/users/{uid}", headers={"X-LAI": "1"}))
    assert admin.post("/api/auth/login", json={"username": "jan", "password": "long enough pw"}).status_code == 401
    assert dict(admin.cookies) == cookies
    assert admin.ctx.db.one("SELECT COUNT(*) FROM sessions WHERE user_id=?", (uid,))[0] == 0


def test_one_code_counts_once(admin):
    code = totp_now(admin.totp_secret)
    assert together(*[lambda: admin.post("/api/auth/mfa", json={"code": code})] * 4) == [200, 401, 401, 401]


def test_a_code_that_was_stored_in_the_meantime(admin, monkeypatch):
    real = auth.totp_counter

    def counter(*a, **k):
        step = real(*a, **k)
        admin.ctx.db.execute("UPDATE users SET totp_last=?", (step,))
        return step

    monkeypatch.setattr(auth, "totp_counter", counter)
    assert admin.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)}).status_code == 401


@pytest.mark.parametrize("change", ("role", "remove"))
def test_an_administrator_is_always_left(admin, monkeypatch, change):
    db, uid = admin.ctx.db, add(admin, "second", "admin")
    real = db.execute

    def execute(sql, params=()):  # the other administrator loses the role right before the change
        if sql.startswith(("UPDATE users SET role", "DELETE FROM users")):
            real("UPDATE users SET role='viewer' WHERE id<>?", (uid,))
        return real(sql, params)

    monkeypatch.setattr(db, "execute", execute)
    if change == "role":
        r = admin.post(f"/api/users/{uid}/role", json={"role": "viewer"})
    else:
        r = admin.delete(f"/api/users/{uid}")
    assert r.status_code == 400 and r.json()["detail"] == "last_admin"
    assert db.one("SELECT COUNT(*) FROM users WHERE role='admin'")[0] == 1
