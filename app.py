"""PAO Cards Flask application."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import random
import secrets
import uuid
from datetime import datetime, timedelta

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    SUITS,
    execute,
    get_db,
    init_app as init_database,
    query_all,
    query_one,
    resolve_database_path,
    save_practice_session,
    transaction,
    utc_now,
)
from helpers import apology, login_required
from security import (
    clear_rate_limit,
    client_address,
    generate_recovery_code,
    normalize_recovery_code,
    rate_limit_exceeded,
    validate_password,
    validate_username,
)


MAX_ASSOCIATION_LENGTH = 120
ALLOWED_DIRECTIONS = {"card-to-pao", "pao-to-card"}
ALLOWED_ORDER_MODES = {"sequential", "shuffle", "weak"}
ALLOWED_RANK_FILTERS = {"All", "Aces", "Numbers", "Faces"}
csrf = CSRFProtect()


def format_duration(milliseconds: int | None) -> str:
    if milliseconds is None:
        return "—"
    seconds = max(0, milliseconds) / 1000
    if seconds >= 60:
        minutes = int(seconds // 60)
        return f"{minutes}:{seconds % 60:05.2f}"
    return f"{seconds:.2f}s"


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    environment = os.environ.get("APP_ENV", "development").casefold()
    is_production = environment == "production"
    secret_key = os.environ.get("SECRET_KEY")
    if is_production and not secret_key:
        raise RuntimeError("SECRET_KEY must be set when APP_ENV=production")

    database_url = os.environ.get("DATABASE_URL", "sqlite:///paocards.db")
    trusted_hosts = [
        host.strip()
        for host in os.environ.get("TRUSTED_HOSTS", "").split(",")
        if host.strip()
    ]
    app.config.from_mapping(
        APP_ENV=environment,
        ASSET_VERSION=os.environ.get("ASSET_VERSION", "20260827-7"),
        DATABASE_PATH=str(resolve_database_path(database_url)),
        MAX_CONTENT_LENGTH=1 * 1024 * 1024,
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        PREFERRED_URL_SCHEME="https" if is_production else "http",
        SECRET_KEY=secret_key or "local-development-key-change-before-deploying",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=is_production,
        TEMPLATES_AUTO_RELOAD=not is_production,
        TRUSTED_HOSTS=trusted_hosts or None,
        WTF_CSRF_TIME_LIMIT=4 * 60 * 60,
    )
    if test_config:
        app.config.update(test_config)

    if int(os.environ.get("TRUST_PROXY_COUNT", "0")):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    logging.basicConfig(level=logging.INFO)
    csrf.init_app(app)
    init_database(app)
    app.add_template_filter(format_duration, "duration")

    register_request_handlers(app)
    register_routes(app)
    return app


def register_request_handlers(app: Flask) -> None:
    @app.before_request
    def load_current_user():
        g.csp_nonce = secrets.token_urlsafe(18)
        g.user = None
        user_id = session.get("user_id")
        if user_id is None:
            return
        user = query_one(
            "SELECT user_id, username, auth_version FROM users WHERE user_id = ?", (user_id,)
        )
        if user is None or user["auth_version"] != session.get("auth_version"):
            session.clear()
            return
        g.user = user

    @app.context_processor
    def inject_layout_values():
        return {
            "current_user": g.get("user"),
            "current_year": datetime.now().year,
            "csp_nonce": g.get("csp_nonce", ""),
            "asset_version": app.config["ASSET_VERSION"],
        }

    @app.after_request
    def add_security_headers(response):
        nonce = g.get("csp_nonce", "")
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        )
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if app.config["APP_ENV"] == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.endpoint == "static":
            response.headers["Cache-Control"] = "public, max-age=604800"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(CSRFError)
    def handle_csrf_error(_error):
        return apology("This form expired. Please refresh the page and try again.", 400)

    @app.errorhandler(413)
    def file_too_large(_error):
        return apology("That file is too large. Deck imports must be under 1 MB.", 413)

    @app.errorhandler(500)
    def internal_error(error):
        app.logger.exception("Unhandled request error", exc_info=error)
        return apology("Something unexpected happened. Your changes were not saved.", 500)


def register_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        deck_stats = None
        active_practice = None
        if g.user:
            deck_stats = query_one(
                """
                SELECT COUNT(*) AS saved,
                       SUM(CASE WHEN TRIM(COALESCE(person, '')) != ''
                                     AND TRIM(COALESCE(action, '')) != ''
                                     AND TRIM(COALESCE(obj, '')) != ''
                                THEN 1 ELSE 0 END) AS complete
                FROM custom_cards WHERE user_id = ?
                """,
                (g.user["user_id"],),
            )
            active_practice = query_one(
                """
                SELECT position, card_ids, order_mode, completed_at
                FROM practice_sessions WHERE user_id = ?
                """,
                (g.user["user_id"],),
            )
            if active_practice:
                active_practice["total"] = len(json.loads(active_practice["card_ids"]))
        return render_template(
            "index.html", deck_stats=deck_stats, active_practice=active_practice
        )

    @app.route("/create", methods=["GET", "POST"])
    @login_required
    def create():
        user_id = g.user["user_id"]
        if request.method == "POST":
            rows = []
            for card_id in range(1, 53):
                values = tuple(
                    request.form.get(f"{field}_{card_id}", "").strip()
                    for field in ("person", "action", "obj")
                )
                if any(len(value) > MAX_ASSOCIATION_LENGTH for value in values):
                    return apology(
                        f"Keep each association under {MAX_ASSOCIATION_LENGTH} characters.", 400
                    )
                rows.append((user_id, card_id, *values, utc_now()))

            with transaction() as connection:
                connection.executemany(
                    """
                    INSERT INTO custom_cards
                        (user_id, std_card_id, person, action, obj, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, std_card_id) DO UPDATE SET
                        person = excluded.person,
                        action = excluded.action,
                        obj = excluded.obj,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
            flash("Your complete PAO deck was saved safely.", "success")
            return redirect(url_for("savedcards"))

        return render_template("create.html", cards=deck_cards(user_id))

    @app.get("/savedcards")
    @login_required
    def savedcards():
        cards = query_all(
            """
            SELECT standard_cards.std_card_id, standard_cards.rank, standard_cards.suit,
                   standard_cards.img_path, custom_cards.person, custom_cards.action,
                   custom_cards.obj, COALESCE(practice_stats.attempts, 0) AS attempts,
                   COALESCE(practice_stats.remembered, 0) AS remembered
            FROM standard_cards
            LEFT JOIN custom_cards
              ON custom_cards.std_card_id = standard_cards.std_card_id
             AND custom_cards.user_id = ?
            LEFT JOIN practice_stats
              ON practice_stats.std_card_id = standard_cards.std_card_id
             AND practice_stats.user_id = ?
            ORDER BY standard_cards.std_card_id
            """,
            (g.user["user_id"], g.user["user_id"]),
        )
        return render_template("savedcards.html", custom_cards=cards)

    @app.get("/practice")
    @app.get("/play/")
    @login_required
    def practice_setup():
        if not user_has_deck(g.user["user_id"]):
            flash("Build at least part of your PAO deck before practising.", "info")
            return redirect(url_for("create"))
        active = get_active_practice(g.user["user_id"])
        totals = query_one(
            """
            SELECT COALESCE(SUM(attempts), 0) AS attempts,
                   COALESCE(SUM(remembered), 0) AS remembered,
                   COALESCE(SUM(missed), 0) AS missed
            FROM practice_stats WHERE user_id = ?
            """,
            (g.user["user_id"],),
        )
        return render_template("practice_setup.html", active=active, totals=totals, suits=SUITS)

    @app.post("/practice/start")
    @login_required
    def practice_start():
        order_mode = request.form.get("order_mode", "shuffle")
        direction = request.form.get("direction", "card-to-pao")
        suit_filter = request.form.get("suit_filter", "All")
        rank_filter = request.form.get("rank_filter", "All")
        timed = request.form.get("timed") == "1"
        if order_mode not in ALLOWED_ORDER_MODES or direction not in ALLOWED_DIRECTIONS:
            return apology("That practice option is not available.", 400)
        if suit_filter != "All" and suit_filter not in SUITS:
            return apology("That suit filter is not available.", 400)
        if rank_filter not in ALLOWED_RANK_FILTERS:
            return apology("That rank filter is not available.", 400)

        card_ids = practice_card_ids(
            g.user["user_id"], suit_filter, rank_filter, order_mode
        )
        if not card_ids:
            flash("No missed cards yet, so we started a shuffled review instead.", "info")
            order_mode = "shuffle"
            card_ids = practice_card_ids(
                g.user["user_id"], suit_filter, rank_filter, order_mode
            )
        if order_mode == "shuffle":
            random.SystemRandom().shuffle(card_ids)

        save_practice_session(
            g.user["user_id"],
            str(uuid.uuid4()),
            card_ids,
            order_mode,
            direction,
            suit_filter,
            rank_filter,
            timed,
        )
        return redirect(url_for("practice_current"))

    @app.get("/practice/current")
    @login_required
    def practice_current():
        active = get_active_practice(g.user["user_id"])
        if not active:
            return redirect(url_for("practice_setup"))
        if active["completed_at"]:
            return redirect(url_for("practice_summary"))
        return redirect(url_for("practice_card", position=active["position"]))

    @app.get("/practice/card/<int:position>")
    @login_required
    def practice_card(position):
        active = get_active_practice(g.user["user_id"])
        if not active:
            return redirect(url_for("practice_setup"))
        card_ids = active["card_ids_list"]
        if position < 1:
            return redirect(url_for("practice_card", position=1))
        if position > len(card_ids):
            execute(
                """
                UPDATE practice_sessions SET completed_at = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (utc_now(), utc_now(), g.user["user_id"]),
            )
            return redirect(url_for("practice_summary"))

        execute(
            "UPDATE practice_sessions SET position = ?, updated_at = ? WHERE user_id = ?",
            (position, utc_now(), g.user["user_id"]),
        )
        card = get_practice_card(g.user["user_id"], card_ids[position - 1])
        already_rated = position in active["rated_positions_list"]
        return render_template(
            "play.html",
            active=active,
            already_rated=already_rated,
            card=card,
            position=position,
            total=len(card_ids),
            previous_url=url_for("practice_card", position=position - 1)
            if position > 1
            else None,
            next_url=url_for("practice_card", position=position + 1),
        )

    @app.post("/practice/rate")
    @login_required
    def practice_rate():
        active = get_active_practice(g.user["user_id"])
        if not active or active["completed_at"]:
            return redirect(url_for("practice_setup"))
        try:
            position = int(request.form.get("position", "0"))
            response_ms = max(0, min(int(request.form.get("response_ms", "0")), 3_600_000))
        except ValueError:
            return apology("That practice response was not valid.", 400)
        rating = request.form.get("rating")
        if rating not in {"remembered", "missed"}:
            return apology("Choose whether you remembered or missed the card.", 400)
        if position != active["position"] or not (1 <= position <= len(active["card_ids_list"])):
            return apology("That practice card is no longer active.", 409)

        next_position = position + 1
        if position not in active["rated_positions_list"]:
            card_id = active["card_ids_list"][position - 1]
            rated_positions = active["rated_positions_list"] + [position]
            remembered_increment = int(rating == "remembered")
            missed_increment = int(rating == "missed")
            now = utc_now()
            with transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO practice_stats (
                        user_id, std_card_id, attempts, remembered, missed,
                        total_response_ms, last_practiced_at
                    ) VALUES (?, ?, 1, ?, ?, ?, ?)
                    ON CONFLICT(user_id, std_card_id) DO UPDATE SET
                        attempts = attempts + 1,
                        remembered = remembered + excluded.remembered,
                        missed = missed + excluded.missed,
                        total_response_ms = total_response_ms + excluded.total_response_ms,
                        last_practiced_at = excluded.last_practiced_at
                    """,
                    (
                        g.user["user_id"],
                        card_id,
                        remembered_increment,
                        missed_increment,
                        response_ms,
                        now,
                    ),
                )
                connection.execute(
                    """
                    UPDATE practice_sessions
                    SET position = ?, remembered = remembered + ?, missed = missed + ?,
                        rated_positions = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        next_position,
                        remembered_increment,
                        missed_increment,
                        json.dumps(rated_positions),
                        now,
                        g.user["user_id"],
                    ),
                )
        return redirect(url_for("practice_card", position=next_position))

    @app.get("/practice/summary")
    @login_required
    def practice_summary():
        active = get_active_practice(g.user["user_id"])
        if not active:
            return redirect(url_for("practice_setup"))
        total_rated = active["remembered"] + active["missed"]
        accuracy = round(active["remembered"] / total_rated * 100) if total_rated else 0
        return render_template(
            "practice_summary.html", active=active, total_rated=total_rated, accuracy=accuracy
        )

    @app.get("/play/<int:card_index>")
    @login_required
    def legacy_play(card_index):
        start_legacy_practice(g.user["user_id"], "sequential")
        return redirect(url_for("practice_card", position=max(1, min(card_index, 52))))

    @app.get("/play/shuffle")
    @login_required
    def legacy_shuffle_start():
        start_legacy_practice(g.user["user_id"], "shuffle")
        return redirect(url_for("practice_current"))

    @app.get("/play/shuffle/<int:position>")
    @login_required
    def legacy_shuffle_play(position):
        active = get_active_practice(g.user["user_id"])
        if not active or active["order_mode"] != "shuffle":
            start_legacy_practice(g.user["user_id"], "shuffle")
        return redirect(url_for("practice_card", position=max(1, min(position, 52))))

    @app.get("/challenge")
    @login_required
    def challenge_dashboard():
        active = query_one(
            """
            SELECT * FROM deck_challenges
            WHERE user_id = ? AND phase IN ('memorize', 'recall')
            ORDER BY memorize_started_at DESC LIMIT 1
            """,
            (g.user["user_id"],),
        )
        best = query_one(
            """
            SELECT MIN(memorize_ms) AS best_ms
            FROM deck_challenges
            WHERE user_id = ? AND correct_count = 52
            """,
            (g.user["user_id"],),
        )
        recent = query_all(
            """
            SELECT challenge_id, memorize_ms, recall_ms, correct_count, completed_at
            FROM deck_challenges
            WHERE user_id = ? AND phase = 'complete'
            ORDER BY completed_at DESC LIMIT 8
            """,
            (g.user["user_id"],),
        )
        return render_template(
            "challenge_dashboard.html",
            active=active,
            best_ms=best["best_ms"] if best else None,
            recent=recent,
        )

    @app.post("/challenge/start")
    @login_required
    def challenge_start():
        deck_order = list(range(1, 53))
        random.SystemRandom().shuffle(deck_order)
        challenge_id = str(uuid.uuid4())
        started_at = utc_now()
        with transaction() as connection:
            connection.execute(
                """
                UPDATE deck_challenges SET phase = 'abandoned'
                WHERE user_id = ? AND phase IN ('memorize', 'recall')
                """,
                (g.user["user_id"],),
            )
            connection.execute(
                """
                INSERT INTO deck_challenges (
                    challenge_id, user_id, deck_order, memorize_started_at
                ) VALUES (?, ?, ?, ?)
                """,
                (challenge_id, g.user["user_id"], json.dumps(deck_order), started_at),
            )
        return redirect(
            url_for("challenge_memorize", challenge_id=challenge_id, position=1)
        )

    @app.get("/challenge/<challenge_id>/memorize/<int:position>")
    @login_required
    def challenge_memorize(challenge_id, position):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge:
            return apology("That deck challenge was not found.", 404)
        if challenge["phase"] == "recall":
            return redirect(url_for("challenge_recall", challenge_id=challenge_id))
        if challenge["phase"] == "complete":
            return redirect(url_for("challenge_result", challenge_id=challenge_id))
        if challenge["phase"] != "memorize":
            return redirect(url_for("challenge_dashboard"))

        position = max(1, min(position, 52))
        card_map = standard_card_map()
        ordered_cards = [card_map[card_id] for card_id in challenge["deck_order_list"]]
        card = ordered_cards[position - 1]
        return render_template(
            "challenge_memorize.html",
            challenge=challenge,
            card=card,
            ordered_cards=ordered_cards,
            position=position,
            elapsed_ms=elapsed_ms_since(challenge["memorize_started_at"]),
            scene_number=((position - 1) // 3) + 1,
            scene_role=("Person", "Action", "Object")[(position - 1) % 3],
            grid_view=request.args.get("view") == "grid",
        )

    @app.post("/challenge/<challenge_id>/recall/start")
    @login_required
    def challenge_recall_start(challenge_id):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge:
            return apology("That deck challenge was not found.", 404)
        if challenge["phase"] == "complete":
            return redirect(url_for("challenge_result", challenge_id=challenge_id))
        if challenge["phase"] == "memorize":
            now = utc_now()
            execute(
                """
                UPDATE deck_challenges
                SET phase = 'recall', memorize_ms = ?, recall_started_at = ?
                WHERE challenge_id = ? AND user_id = ? AND phase = 'memorize'
                """,
                (
                    elapsed_ms_since(challenge["memorize_started_at"]),
                    now,
                    challenge_id,
                    g.user["user_id"],
                ),
            )
        return redirect(url_for("challenge_recall", challenge_id=challenge_id))

    @app.get("/challenge/<challenge_id>/recall")
    @login_required
    def challenge_recall(challenge_id):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge:
            return apology("That deck challenge was not found.", 404)
        if challenge["phase"] == "memorize":
            return redirect(
                url_for("challenge_memorize", challenge_id=challenge_id, position=1)
            )
        if challenge["phase"] == "complete":
            return redirect(url_for("challenge_result", challenge_id=challenge_id))
        if challenge["phase"] != "recall":
            return redirect(url_for("challenge_dashboard"))

        cards = query_all(
            "SELECT std_card_id, rank, suit, img_path FROM standard_cards ORDER BY std_card_id"
        )
        for card in cards:
            card["image_url"] = url_for(
                "static", filename=f"playing-cards/{card['img_path']}"
            )
        return render_template(
            "challenge_recall.html",
            challenge=challenge,
            cards=cards,
            elapsed_ms=elapsed_ms_since(challenge["recall_started_at"]),
        )

    @app.post("/challenge/<challenge_id>/recall/save")
    @login_required
    def challenge_recall_save(challenge_id):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge or challenge["phase"] != "recall":
            return jsonify(saved=False), 404
        selection = (request.get_json(silent=True) or {}).get("recall_order")
        if not valid_card_order(selection, complete=False):
            return jsonify(saved=False), 400
        execute(
            """
            UPDATE deck_challenges SET recall_order = ?
            WHERE challenge_id = ? AND user_id = ? AND phase = 'recall'
            """,
            (json.dumps(selection), challenge_id, g.user["user_id"]),
        )
        return jsonify(saved=True, selected=len(selection))

    @app.post("/challenge/<challenge_id>/recall/submit")
    @login_required
    def challenge_recall_submit(challenge_id):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge:
            return apology("That deck challenge was not found.", 404)
        if challenge["phase"] == "complete":
            return redirect(url_for("challenge_result", challenge_id=challenge_id))
        if challenge["phase"] != "recall":
            return apology("Start the recall phase before submitting an order.", 409)
        try:
            recall_order = json.loads(request.form.get("recall_order", "[]"))
        except json.JSONDecodeError:
            return apology("That recalled deck order was not valid.", 400)
        if not valid_card_order(recall_order, complete=True):
            return apology("Place all 52 cards exactly once before checking the deck.", 400)

        correct_count = sum(
            expected == actual
            for expected, actual in zip(challenge["deck_order_list"], recall_order)
        )
        now = utc_now()
        recall_ms = elapsed_ms_since(challenge["recall_started_at"])
        execute(
            """
            UPDATE deck_challenges
            SET recall_order = ?, recall_ms = ?, correct_count = ?,
                completed_at = ?, phase = 'complete'
            WHERE challenge_id = ? AND user_id = ? AND phase = 'recall'
            """,
            (
                json.dumps(recall_order),
                recall_ms,
                correct_count,
                now,
                challenge_id,
                g.user["user_id"],
            ),
        )
        return redirect(url_for("challenge_result", challenge_id=challenge_id))

    @app.get("/challenge/<challenge_id>/result")
    @login_required
    def challenge_result(challenge_id):
        challenge = challenge_for_user(challenge_id, g.user["user_id"])
        if not challenge:
            return apology("That deck challenge was not found.", 404)
        if challenge["phase"] != "complete":
            return redirect(url_for("challenge_dashboard"))

        card_map = standard_card_map()
        result_rows = []
        for position, (expected_id, actual_id) in enumerate(
            zip(challenge["deck_order_list"], challenge["recall_order_list"]), start=1
        ):
            result_rows.append(
                {
                    "position": position,
                    "expected": card_map[expected_id],
                    "actual": card_map[actual_id],
                    "correct": expected_id == actual_id,
                }
            )
        best = query_one(
            """
            SELECT MIN(memorize_ms) AS best_ms
            FROM deck_challenges
            WHERE user_id = ? AND correct_count = 52
            """,
            (g.user["user_id"],),
        )
        best_ms = best["best_ms"] if best else None
        return render_template(
            "challenge_result.html",
            challenge=challenge,
            result_rows=result_rows,
            best_ms=best_ms,
            is_personal_best=(
                challenge["correct_count"] == 52
                and challenge["memorize_ms"] == best_ms
            ),
        )

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            address = client_address()
            limited = rate_limit_exceeded("login-ip", address, 12, 900)
            if username:
                limited = rate_limit_exceeded("login-name", username, 8, 900) or limited
            if limited:
                return apology("Too many login attempts. Please wait 15 minutes and try again.", 429)
            if not username or not password:
                return apology("That username or password was not recognized.", 403)
            user = query_one(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
            )
            if user is None or not check_password_hash(user["password_hash"], password):
                app.logger.warning("Rejected login attempt")
                return apology("That username or password was not recognized.", 403)

            clear_rate_limit("login-ip", address)
            clear_rate_limit("login-name", username)
            session.clear()
            session.permanent = True
            session["user_id"] = user["user_id"]
            session["auth_version"] = user["auth_version"]
            flash("Welcome back.", "success")
            return redirect(url_for("index"))
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            if rate_limit_exceeded("register-ip", client_address(), 5, 3600):
                return apology("Too many accounts were created from this address. Try later.", 429)
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirmation = request.form.get("confirmation", "")
            username_error = validate_username(username)
            password_error = validate_password(password, username)
            if username_error:
                return apology(username_error, 400)
            if password_error:
                return apology(password_error, 400)
            if password != confirmation:
                return apology("The passwords do not match.", 400)
            if query_one("SELECT user_id FROM users WHERE username = ? COLLATE NOCASE", (username,)):
                return apology("We could not create that account. Try a different username.", 400)

            recovery_code = generate_recovery_code()
            with transaction() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO users (username, password_hash, recovery_hash, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        username,
                        generate_password_hash(password),
                        generate_password_hash(normalize_recovery_code(recovery_code)),
                        utc_now(),
                    ),
                )
                user_id = cursor.lastrowid
            session.clear()
            session.permanent = True
            session["user_id"] = user_id
            session["auth_version"] = 1
            return render_template("recovery_code.html", recovery_code=recovery_code, new_account=True)
        return render_template("register.html")

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            recovery_code = normalize_recovery_code(request.form.get("recovery_code", ""))
            password = request.form.get("password", "")
            confirmation = request.form.get("confirmation", "")
            limited = rate_limit_exceeded("recovery-ip", client_address(), 6, 3600)
            if username:
                limited = rate_limit_exceeded("recovery-name", username, 6, 3600) or limited
            if limited:
                return apology("Too many recovery attempts. Please try again later.", 429)
            password_error = validate_password(password, username)
            if password_error:
                return apology(password_error, 400)
            if password != confirmation:
                return apology("The passwords do not match.", 400)
            user = query_one(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
            )
            if (
                not user
                or not user["recovery_hash"]
                or not check_password_hash(user["recovery_hash"], recovery_code)
            ):
                return apology("The account or recovery code was not recognized.", 403)
            new_recovery_code = generate_recovery_code()
            new_version = user["auth_version"] + 1
            execute(
                """
                UPDATE users SET password_hash = ?, recovery_hash = ?,
                    password_changed_at = ?, auth_version = ? WHERE user_id = ?
                """,
                (
                    generate_password_hash(password),
                    generate_password_hash(normalize_recovery_code(new_recovery_code)),
                    utc_now(),
                    new_version,
                    user["user_id"],
                ),
            )
            session.clear()
            session.permanent = True
            session["user_id"] = user["user_id"]
            session["auth_version"] = new_version
            return render_template(
                "recovery_code.html", recovery_code=new_recovery_code, new_account=False
            )
        return render_template("forgot_password.html")

    @app.get("/account")
    @login_required
    def account():
        return render_template("account.html")

    @app.post("/account/password")
    @login_required
    def change_password():
        current_password = request.form.get("current_password", "")
        password = request.form.get("password", "")
        confirmation = request.form.get("confirmation", "")
        user = query_one("SELECT * FROM users WHERE user_id = ?", (g.user["user_id"],))
        if not check_password_hash(user["password_hash"], current_password):
            return apology("Your current password was not recognized.", 403)
        password_error = validate_password(password, user["username"])
        if password_error:
            return apology(password_error, 400)
        if password != confirmation:
            return apology("The passwords do not match.", 400)
        new_version = user["auth_version"] + 1
        execute(
            """
            UPDATE users SET password_hash = ?, password_changed_at = ?, auth_version = ?
            WHERE user_id = ?
            """,
            (generate_password_hash(password), utc_now(), new_version, user["user_id"]),
        )
        session["auth_version"] = new_version
        flash("Password changed. Other signed-in browsers have been logged out.", "success")
        return redirect(url_for("account"))

    @app.post("/account/recovery-code")
    @login_required
    def replace_recovery_code():
        password = request.form.get("password", "")
        user = query_one("SELECT * FROM users WHERE user_id = ?", (g.user["user_id"],))
        if not check_password_hash(user["password_hash"], password):
            return apology("Your password was not recognized.", 403)
        recovery_code = generate_recovery_code()
        execute(
            "UPDATE users SET recovery_hash = ? WHERE user_id = ?",
            (
                generate_password_hash(normalize_recovery_code(recovery_code)),
                user["user_id"],
            ),
        )
        return render_template("recovery_code.html", recovery_code=recovery_code, new_account=False)

    @app.post("/account/delete")
    @login_required
    def delete_account():
        password = request.form.get("password", "")
        confirmation = request.form.get("confirmation", "")
        user = query_one("SELECT * FROM users WHERE user_id = ?", (g.user["user_id"],))
        if confirmation != "DELETE" or not check_password_hash(user["password_hash"], password):
            return apology("Account deletion was not confirmed.", 400)
        with transaction() as connection:
            connection.execute("DELETE FROM deck_challenges WHERE user_id = ?", (user["user_id"],))
            connection.execute("DELETE FROM practice_sessions WHERE user_id = ?", (user["user_id"],))
            connection.execute("DELETE FROM practice_stats WHERE user_id = ?", (user["user_id"],))
            connection.execute("DELETE FROM custom_cards WHERE user_id = ?", (user["user_id"],))
            connection.execute("DELETE FROM users WHERE user_id = ?", (user["user_id"],))
        session.clear()
        flash("Your account and PAO data were permanently deleted.", "success")
        return redirect(url_for("index"))

    @app.get("/deck/export.json")
    @login_required
    def export_json():
        cards = exportable_cards(g.user["user_id"])
        payload = json.dumps({"format": "pao-cards-v1", "cards": cards}, indent=2).encode()
        return send_file(
            io.BytesIO(payload),
            mimetype="application/json",
            as_attachment=True,
            download_name="pao-deck.json",
        )

    @app.get("/deck/export.csv")
    @login_required
    def export_csv():
        output = io.StringIO(newline="")
        writer = csv.DictWriter(
            output, fieldnames=("std_card_id", "rank", "suit", "person", "action", "object")
        )
        writer.writeheader()
        writer.writerows(exportable_cards(g.user["user_id"]))
        return send_file(
            io.BytesIO(output.getvalue().encode("utf-8")),
            mimetype="text/csv",
            as_attachment=True,
            download_name="pao-deck.csv",
        )

    @app.route("/deck/import", methods=["GET", "POST"])
    @login_required
    def import_deck():
        if request.method == "POST":
            upload = request.files.get("deck_file")
            if not upload or not upload.filename:
                return apology("Choose a PAO Cards JSON or CSV file.", 400)
            try:
                imported_rows = parse_deck_upload(upload.filename, upload.read())
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError):
                return apology("That file is not a valid PAO Cards JSON or CSV deck.", 400)
            now = utc_now()
            with transaction() as connection:
                connection.executemany(
                    """
                    INSERT INTO custom_cards
                        (user_id, std_card_id, person, action, obj, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, std_card_id) DO UPDATE SET
                        person = excluded.person, action = excluded.action,
                        obj = excluded.obj, updated_at = excluded.updated_at
                    """,
                    [
                        (
                            g.user["user_id"],
                            row["std_card_id"],
                            row["person"],
                            row["action"],
                            row["object"],
                            now,
                        )
                        for row in imported_rows
                    ],
                )
            flash(f"Imported {len(imported_rows)} card associations.", "success")
            return redirect(url_for("savedcards"))
        return render_template("import_deck.html")

    @app.get("/privacy")
    def privacy():
        return render_template("privacy.html")

    @app.get("/health")
    @csrf.exempt
    def health():
        get_db().execute("SELECT 1").fetchone()
        return jsonify(status="ok")


def deck_cards(user_id: int) -> list[dict]:
    return query_all(
        """
        SELECT standard_cards.std_card_id, standard_cards.rank, standard_cards.suit,
               standard_cards.img_path, custom_cards.person, custom_cards.action,
               custom_cards.obj
        FROM standard_cards
        LEFT JOIN custom_cards
          ON standard_cards.std_card_id = custom_cards.std_card_id
         AND custom_cards.user_id = ?
        ORDER BY standard_cards.std_card_id
        """,
        (user_id,),
    )


def user_has_deck(user_id: int) -> bool:
    row = query_one(
        "SELECT EXISTS(SELECT 1 FROM custom_cards WHERE user_id = ?) AS found", (user_id,)
    )
    return bool(row["found"])


def get_practice_card(user_id: int, card_id: int) -> dict:
    return query_one(
        """
        SELECT standard_cards.std_card_id, standard_cards.rank, standard_cards.suit,
               standard_cards.img_path, custom_cards.person, custom_cards.action,
               custom_cards.obj, COALESCE(practice_stats.attempts, 0) AS attempts,
               COALESCE(practice_stats.remembered, 0) AS remembered,
               COALESCE(practice_stats.missed, 0) AS missed
        FROM standard_cards
        LEFT JOIN custom_cards
          ON standard_cards.std_card_id = custom_cards.std_card_id
         AND custom_cards.user_id = ?
        LEFT JOIN practice_stats
          ON standard_cards.std_card_id = practice_stats.std_card_id
         AND practice_stats.user_id = ?
        WHERE standard_cards.std_card_id = ?
        """,
        (user_id, user_id, card_id),
    )


def practice_card_ids(
    user_id: int, suit_filter: str, rank_filter: str, order_mode: str
) -> list[int]:
    parameters: list = [user_id]
    suit_clause = ""
    if suit_filter != "All":
        suit_clause = "AND standard_cards.suit = ?"
        parameters.append(suit_filter)
    rank_clauses = {
        "All": "",
        "Aces": "AND standard_cards.rank = 'Ace'",
        "Numbers": "AND standard_cards.rank IN ('2', '3', '4', '5', '6', '7', '8', '9', '10')",
        "Faces": "AND standard_cards.rank IN ('Jack', 'Queen', 'King')",
    }
    rank_clause = rank_clauses[rank_filter]
    weak_clause = "AND COALESCE(practice_stats.missed, 0) > 0" if order_mode == "weak" else ""
    order_clause = (
        "ORDER BY (1.0 * practice_stats.remembered / practice_stats.attempts) ASC, "
        "practice_stats.missed DESC, standard_cards.std_card_id"
        if order_mode == "weak"
        else "ORDER BY standard_cards.std_card_id"
    )
    rows = query_all(
        f"""
        SELECT standard_cards.std_card_id
        FROM standard_cards
        LEFT JOIN practice_stats
          ON practice_stats.std_card_id = standard_cards.std_card_id
         AND practice_stats.user_id = ?
        WHERE 1 = 1 {suit_clause} {rank_clause} {weak_clause}
        {order_clause}
        """,
        tuple(parameters),
    )
    return [row["std_card_id"] for row in rows]


def get_active_practice(user_id: int) -> dict | None:
    active = query_one("SELECT * FROM practice_sessions WHERE user_id = ?", (user_id,))
    if active:
        active["card_ids_list"] = json.loads(active["card_ids"])
        active["rated_positions_list"] = json.loads(active["rated_positions"])
        active["total"] = len(active["card_ids_list"])
    return active


def start_legacy_practice(user_id: int, order_mode: str) -> None:
    card_ids = practice_card_ids(user_id, "All", "All", order_mode)
    if order_mode == "shuffle":
        random.SystemRandom().shuffle(card_ids)
    save_practice_session(
        user_id,
        str(uuid.uuid4()),
        card_ids,
        order_mode,
        "card-to-pao",
        "All",
        "All",
        False,
    )


def exportable_cards(user_id: int) -> list[dict]:
    cards = deck_cards(user_id)
    return [
        {
            "std_card_id": card["std_card_id"],
            "rank": card["rank"],
            "suit": card["suit"],
            "person": card["person"] or "",
            "action": card["action"] or "",
            "object": card["obj"] or "",
        }
        for card in cards
    ]


def parse_deck_upload(filename: str, payload: bytes) -> list[dict]:
    text = payload.decode("utf-8-sig")
    if filename.casefold().endswith(".json"):
        decoded = json.loads(text)
        raw_rows = decoded.get("cards") if isinstance(decoded, dict) else decoded
    elif filename.casefold().endswith(".csv"):
        raw_rows = list(csv.DictReader(io.StringIO(text)))
    else:
        raise ValueError("unsupported file")
    if not isinstance(raw_rows, list) or not raw_rows or len(raw_rows) > 52:
        raise ValueError("invalid card collection")

    standard = query_all("SELECT std_card_id, rank, suit FROM standard_cards")
    by_name = {
        (row["rank"].casefold(), row["suit"].casefold()): row["std_card_id"]
        for row in standard
    }
    valid_ids = {row["std_card_id"] for row in standard}
    parsed: dict[int, dict] = {}
    for row in raw_rows:
        if not isinstance(row, dict):
            raise ValueError("invalid row")
        try:
            card_id = int(row.get("std_card_id") or 0)
        except (TypeError, ValueError):
            card_id = 0
        if card_id not in valid_ids:
            card_id = by_name.get(
                (str(row.get("rank", "")).casefold(), str(row.get("suit", "")).casefold()),
                0,
            )
        if card_id not in valid_ids:
            raise ValueError("unknown card")
        values = {
            "std_card_id": card_id,
            "person": str(row.get("person", "")).strip(),
            "action": str(row.get("action", "")).strip(),
            "object": str(row.get("object", row.get("obj", ""))).strip(),
        }
        if any(
            len(values[field]) > MAX_ASSOCIATION_LENGTH
            for field in ("person", "action", "object")
        ):
            raise ValueError("association too long")
        parsed[card_id] = values
    return list(parsed.values())


def elapsed_ms_since(started_at: str | None) -> int:
    if not started_at:
        return 0
    started = datetime.fromisoformat(started_at)
    current = datetime.fromisoformat(utc_now())
    return max(0, int((current - started).total_seconds() * 1000))


def challenge_for_user(challenge_id: str, user_id: int) -> dict | None:
    challenge = query_one(
        "SELECT * FROM deck_challenges WHERE challenge_id = ? AND user_id = ?",
        (challenge_id, user_id),
    )
    if challenge:
        challenge["deck_order_list"] = json.loads(challenge["deck_order"])
        challenge["recall_order_list"] = json.loads(challenge["recall_order"])
    return challenge


def standard_card_map() -> dict[int, dict]:
    return {
        card["std_card_id"]: card
        for card in query_all(
            "SELECT std_card_id, rank, suit, img_path FROM standard_cards ORDER BY std_card_id"
        )
    }


def valid_card_order(value, complete: bool) -> bool:
    if not isinstance(value, list):
        return False
    expected_length = 52 if complete else len(value)
    if len(value) != expected_length or len(value) > 52:
        return False
    if any(type(card_id) is not int or not 1 <= card_id <= 52 for card_id in value):
        return False
    return len(set(value)) == len(value)


app = create_app()
