import io
import json
import os
import re
import sqlite3


os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/paocards-test-import-0827.db")
os.environ.setdefault("SECRET_KEY", "test-import-secret")

from app import create_app  # noqa: E402


PASSWORD = "luminous otters remember 52 cards"


def make_app(tmp_path):
    return create_app(
        {
            "DATABASE_PATH": str(tmp_path / "test.db"),
            "SECRET_KEY": "test-secret",
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
        }
    )


def register(client, username="tester"):
    response = client.post(
        "/register",
        data={"username": username, "password": PASSWORD, "confirmation": PASSWORD},
    )
    assert response.status_code == 200
    match = re.search(rb'<code id="recovery-code">([^<]+)</code>', response.data)
    assert match
    return match.group(1).decode()


def complete_deck_form(prefix="Memory"):
    data = {}
    for card_id in range(1, 53):
        data[f"person_{card_id}"] = f"{prefix} person {card_id}"
        data[f"action_{card_id}"] = f"{prefix} action {card_id}"
        data[f"obj_{card_id}"] = f"{prefix} object {card_id}"
    return data


def database_rows(app, sql, parameters=()):
    connection = sqlite3.connect(app.config["DATABASE_PATH"])
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def test_public_pages_and_security_headers(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    response = client.get("/")
    assert response.status_code == 200
    assert b"Person\xe2\x80\x93Action\xe2\x80\x93Object" in response.data
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/health").json == {"status": "ok"}


def test_csrf_and_login_rate_limit(tmp_path):
    app = create_app(
        {
            "DATABASE_PATH": str(tmp_path / "csrf.db"),
            "SECRET_KEY": "test-secret",
            "TESTING": True,
            "WTF_CSRF_ENABLED": True,
        }
    )
    assert app.test_client().post("/register", data={}).status_code == 400

    csrf_client = app.test_client()
    page = csrf_client.get("/register")
    token_match = re.search(
        rb'name="csrf_token" value="([^"]+)"', page.data
    )
    assert token_match
    valid_registration = csrf_client.post(
        "/register",
        data={
            "csrf_token": token_match.group(1).decode(),
            "username": "csrf-user",
            "password": PASSWORD,
            "confirmation": PASSWORD,
        },
    )
    assert valid_registration.status_code == 200

    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()
    for _ in range(8):
        response = client.post("/login", data={"username": "ghost", "password": "wrong"})
        assert response.status_code == 403
    assert client.post(
        "/login", data={"username": "ghost", "password": "wrong"}
    ).status_code == 429


def test_registration_recovery_and_login(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    recovery_code = register(client)
    assert len(database_rows(app, "SELECT * FROM users")) == 1

    client.post("/logout")
    assert client.post("/login", data={"username": "tester", "password": "wrong"}).status_code == 403
    assert client.post(
        "/login", data={"username": "TESTER", "password": PASSWORD}
    ).status_code == 302
    client.post("/logout")

    new_password = "a longer replacement phrase for cards"
    response = client.post(
        "/forgot-password",
        data={
            "username": "tester",
            "recovery_code": recovery_code,
            "password": new_password,
            "confirmation": new_password,
        },
    )
    assert response.status_code == 200
    assert b"New recovery code" in response.data


def test_atomic_deck_save_search_export_and_import(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    register(client)

    response = client.post("/create", data=complete_deck_form(), follow_redirects=True)
    assert response.status_code == 200
    assert b"All 52 associations" in response.data
    assert database_rows(app, "SELECT COUNT(*) FROM custom_cards")[0][0] == 52

    invalid = complete_deck_form("Changed")
    invalid["person_20"] = "x" * 121
    assert client.post("/create", data=invalid).status_code == 400
    original = database_rows(
        app, "SELECT person FROM custom_cards WHERE std_card_id = 1"
    )[0][0]
    assert original == "Memory person 1"

    exported = client.get("/deck/export.json")
    assert exported.status_code == 200
    payload = json.loads(exported.data)
    assert len(payload["cards"]) == 52
    payload["cards"][0]["person"] = "Imported person"
    response = client.post(
        "/deck/import",
        data={
            "deck_file": (
                io.BytesIO(json.dumps(payload).encode()),
                "deck.json",
            )
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert b"Imported 52 card associations" in response.data
    assert database_rows(
        app, "SELECT person FROM custom_cards WHERE std_card_id = 1"
    )[0][0] == "Imported person"


def test_practice_scoring_resume_reverse_and_weak_cards(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    register(client)
    client.post("/create", data=complete_deck_form())

    response = client.post(
        "/practice/start",
        data={
            "order_mode": "shuffle",
            "direction": "pao-to-card",
            "suit_filter": "Hearts",
            "rank_filter": "Faces",
            "timed": "1",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Reverse" in response.data
    assert b"practice-timer" in response.data
    assert b"/ 3" in response.data

    response = client.post(
        "/practice/rate",
        data={"position": "1", "rating": "missed", "response_ms": "1700"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    stats = database_rows(app, "SELECT attempts, missed, total_response_ms FROM practice_stats")
    assert stats == [(1, 1, 1700)]

    assert client.get("/practice/current", follow_redirects=True).status_code == 200
    client.post(
        "/practice/start",
        data={"order_mode": "weak", "direction": "card-to-pao", "suit_filter": "All"},
    )
    session_row = database_rows(app, "SELECT card_ids, order_mode FROM practice_sessions")[0]
    assert len(json.loads(session_row[0])) == 1
    assert session_row[1] == "weak"


def test_change_password_invalidates_old_auth_version_and_delete(tmp_path):
    app = make_app(tmp_path)
    first = app.test_client()
    second = app.test_client()
    register(first)
    second.post("/login", data={"username": "tester", "password": PASSWORD})

    replacement = "another unusually memorable card phrase"
    response = first.post(
        "/account/password",
        data={
            "current_password": PASSWORD,
            "password": replacement,
            "confirmation": replacement,
        },
    )
    assert response.status_code == 302
    assert second.get("/account").status_code == 302

    response = first.post(
        "/account/delete",
        data={"password": replacement, "confirmation": "DELETE"},
        follow_redirects=True,
    )
    assert b"permanently deleted" in response.data
    assert database_rows(app, "SELECT COUNT(*) FROM users")[0][0] == 0


def test_full_deck_challenge_perfect_result_resume_and_personal_best(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    register(client)

    response = client.post("/challenge/start")
    assert response.status_code == 302
    challenge_id = response.headers["Location"].split("/")[2]
    memorize = client.get(response.headers["Location"])
    assert b"The clock is running" in memorize.data
    assert b"Scene 1" in memorize.data
    grid = client.get(f"/challenge/{challenge_id}/memorize/1?view=grid")
    assert grid.data.count(b"memorize-grid-card") == 52

    assert client.post(f"/challenge/{challenge_id}/recall/start").status_code == 302
    partial = client.post(
        f"/challenge/{challenge_id}/recall/save",
        json={"recall_order": [1, 2, 3]},
    )
    assert partial.json == {"saved": True, "selected": 3}
    resumed = client.get(f"/challenge/{challenge_id}/recall")
    assert b"let selected = [1, 2, 3]" in resumed.data

    deck_order = json.loads(
        database_rows(
            app, "SELECT deck_order FROM deck_challenges WHERE challenge_id = ?", (challenge_id,)
        )[0][0]
    )
    result = client.post(
        f"/challenge/{challenge_id}/recall/submit",
        data={"recall_order": json.dumps(deck_order)},
        follow_redirects=True,
    )
    assert b"52 of 52 positions correct" in result.data
    assert b"new personal best" in result.data
    row = database_rows(
        app,
        "SELECT phase, correct_count, memorize_ms, recall_ms FROM deck_challenges WHERE challenge_id = ?",
        (challenge_id,),
    )[0]
    assert row[0:2] == ("complete", 52)
    assert row[2] is not None and row[3] is not None
    dashboard = client.get("/challenge")
    assert b"Fastest memorization with all 52 positions correct" in dashboard.data


def test_challenge_wrong_order_and_user_authorization(tmp_path):
    app = make_app(tmp_path)
    owner = app.test_client()
    other = app.test_client()
    register(owner, "owner")
    start = owner.post("/challenge/start")
    challenge_id = start.headers["Location"].split("/")[2]
    owner.post(f"/challenge/{challenge_id}/recall/start")
    deck_order = json.loads(
        database_rows(
            app, "SELECT deck_order FROM deck_challenges WHERE challenge_id = ?", (challenge_id,)
        )[0][0]
    )
    result = owner.post(
        f"/challenge/{challenge_id}/recall/submit",
        data={"recall_order": json.dumps(list(reversed(deck_order)))},
        follow_redirects=True,
    )
    assert b"0 of 52 positions correct" in result.data
    assert result.data.count(b"is-wrong") == 52

    register(other, "other")
    assert other.get(f"/challenge/{challenge_id}/result").status_code == 404
