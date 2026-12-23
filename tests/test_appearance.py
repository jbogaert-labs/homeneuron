import io

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 50


def look(client) -> dict:
    return client.get("/api/auth/status").json()["appearance"]


def send(admin, kind, data):
    return admin.post(f"/api/appearance/{kind}", files={"file": ("x.png", io.BytesIO(data), "image/png")})


def test_standard_look_without_a_choice(client):
    assert look(client) == {"accent": "", "background_on": True, "background_strength": 100, "logo": None, "background": None}
    assert client.get("/branding/logo").status_code == 404


def test_colour_and_pictures(admin):
    body = {"accent": "#ff8800", "background_on": False, "background_strength": 40}
    assert admin.put("/api/appearance", json=body).status_code == 200
    assert send(admin, "logo", PNG).status_code == 200
    s = look(admin)  # a picture leaves the other choices alone
    assert s["accent"] == "#ff8800" and s["background_on"] is False and s["background"] is None
    r = admin.get(s["logo"])
    assert r.content == PNG and r.headers["content-type"] == "image/png" and "immutable" in r.headers["cache-control"]
    assert admin.delete("/api/appearance/logo").status_code == 200
    assert look(admin)["logo"] is None and admin.get("/branding/logo").status_code == 404


def test_what_is_refused(admin):
    for accent in ("red", "#fff", "#12345g", "#123456;x", "#123456\n"):
        assert admin.put("/api/appearance", json={"accent": accent}).status_code == 422, accent
    assert admin.put("/api/appearance", json={"background_strength": 0}).status_code == 422
    assert send(admin, "logo", b"<svg xmlns='http://www.w3.org/2000/svg'/>").json()["detail"] == "bad_image"
    assert send(admin, "logo", PNG + b"x" * 600_000).json()["detail"] == "image_too_large"
    assert send(admin, "other", PNG).status_code == 422
    admin.post("/api/auth/logout")
    assert admin.put("/api/appearance", json={"accent": ""}).status_code == 401
    assert send(admin, "logo", PNG).status_code == 401
