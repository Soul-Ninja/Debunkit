import pytest
import json
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from debunkit_app import app
from Core.database import db
from Core.user_model import User


@pytest.fixture
def client():
    from debunkit_app import limiter
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    orig_limiter_state = limiter.enabled
    limiter.enabled = False

    orig_engines = db._app_engines.get(app)
    test_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool
    )
    db._app_engines[app] = {None: test_engine}

    with app.test_client() as client:
        with app.app_context():
            db.create_all()
            yield client
            db.session.remove()
            db.drop_all()

    if orig_engines:
        db._app_engines[app] = orig_engines
    limiter.enabled = orig_limiter_state


class TestHealthAndPages:
    def test_health_check(self, client):
        response = client.get("/api/health")
        assert response.status_code == 200
        data = response.get_json()
        assert data["status"] == "healthy"

    def test_readiness_check(self, client):
        response = client.get("/api/ready")
        assert response.status_code == 200
        data = response.get_json()
        assert data["status"] == "ready"
        assert data["database"] == "connected"

    def test_readiness_check_db_failure(self, client):
        with patch("debunkit_app.db.session.execute", side_effect=Exception("DB connection dropped")):
            response = client.get("/api/ready")
            assert response.status_code == 503
            data = response.get_json()
            assert data["status"] == "not_ready"

    def test_landing_page(self, client):
        response = client.get("/")
        assert response.status_code == 200
        assert b"DEBUNK.IT" in response.data
        assert b"BULLSHIT" in response.data or b"BS-O-METER" in response.data

    def test_scanner_page(self, client):
        response = client.get("/scanner")
        assert response.status_code == 200

    def test_spa_routes(self, client):
        res_h = client.get("/history")
        assert res_h.status_code == 200
        res_a = client.get("/analytics")
        assert res_a.status_code == 200

    def test_robots_txt(self, client):
        res = client.get("/robots.txt")
        assert res.status_code == 200
        assert res.mimetype == "text/plain"
        assert b"User-agent: *" in res.data
        assert b"Disallow: /api/" in res.data
        assert b"Disallow: /dashboard" in res.data

    def test_content_security_policy_header(self, client):
        response = client.get("/")
        assert response.status_code == 200
        csp = response.headers.get("Content-Security-Policy", "")
        assert "script-src" in csp
        assert "style-src" in csp


class TestAnalyzeValidation:
    def test_analyze_empty_body(self, client):
        response = client.post("/analyze", json={})
        assert response.status_code == 400
        assert "error" in response.get_json()

    def test_analyze_too_short_text(self, client):
        response = client.post("/analyze", json={"text": "ab", "type": "text"})
        assert response.status_code == 400
        assert "error" in response.get_json()

    def test_analyze_invalid_url(self, client):
        response = client.post("/analyze", json={"text": "ftp://bad-url", "type": "url"})
        assert response.status_code == 400
        assert "error" in response.get_json()


class TestAuthEndpoints:
    def test_registration_and_login_flow(self, client):
        # 1. Register a valid user
        reg_payload = {
            "username": "factchecker",
            "email": "tester@example.com",
            "password": "StrongPassword123!"
        }
        reg_res = client.post("/register", json=reg_payload)
        assert reg_res.status_code == 201

        # 2. Duplicate registration should be blocked
        dup_res = client.post("/register", json=reg_payload)
        assert dup_res.status_code == 400

        # 3. Successful login
        login_payload = {
            "email": "tester@example.com",
            "password": "StrongPassword123!"
        }
        login_res = client.post("/login", json=login_payload)
        assert login_res.status_code == 200
        assert login_res.get_json()["status"] == "success"

        # 4. Failed login with wrong password
        bad_login = client.post("/login", json={
            "email": "tester@example.com",
            "password": "WrongPassword999!"
        })
        assert bad_login.status_code == 401

    def test_password_complexity_enforcement(self, client):
        weak_payload = {
            "username": "weakuser",
            "email": "weak@example.com",
            "password": "simplepassword"  # Missing uppercase, number, special char
        }
        res = client.post("/register", json=weak_payload)
        assert res.status_code == 400
        assert "Password must contain" in res.get_json()["error"]

    def test_delete_account_requires_password_confirmation(self, client):
        client.post("/register", json={
            "username": "deleteuser",
            "email": "delete@example.com",
            "password": "StrongPassword123!"
        })
        client.post("/login", json={
            "email": "delete@example.com",
            "password": "StrongPassword123!"
        })
        # Wrong password -> 403 and user is kept
        res_wrong = client.delete("/api/user/delete", json={"password": "WrongPassword123!"})
        assert res_wrong.status_code == 403
        assert User.query.filter_by(username="deleteuser").first() is not None

        # Right password -> deleted
        res_right = client.delete("/api/user/delete", json={"password": "StrongPassword123!"})
        assert res_right.status_code == 200
        assert User.query.filter_by(username="deleteuser").first() is None


class TestAnalyticsEndpoints:
    def test_guest_can_access_api_stats_as_json(self, client):
        response = client.get("/api/stats")
        assert response.status_code == 200
        assert response.is_json
        data = response.get_json()
        assert "total_analyses" in data
        assert "verdict_breakdown" in data
        assert "mode_breakdown" in data
        assert "average_confidence" in data


class TestHistoryEndpoints:
    def test_guest_history_returns_401_json_not_redirect(self, client):
        response = client.get("/api/history")
        assert response.status_code == 401
        assert response.is_json
        data = response.get_json()
        assert data.get("authenticated") is False

    def test_clear_database_returns_json_confirmation(self, client):
        response = client.post("/api/clear-database", json={})
        assert response.status_code == 200
        assert response.is_json
        data = response.get_json()
        assert data.get("status") == "success"
        assert "Database cleared" in data.get("message")
        assert "deleted" in data

    def test_logged_in_user_history_flow(self, client):
        # Register and log in
        reg_payload = {
            "username": "histuser",
            "email": "hist@example.com",
            "password": "StrongPassword123!"
        }
        client.post("/register", json=reg_payload)
        client.post("/login", json={"email": "hist@example.com", "password": "StrongPassword123!"})

        # Fetch history
        res = client.get("/api/history")
        assert res.status_code == 200
        assert res.is_json
        data = res.get_json()
        assert data.get("authenticated") is True
        assert "analyses" in data


class TestUrlAnalysis:
    def test_analyze_url_claim_returns_source_based_report(self, client):
        # Even when scraping and search fail, URL analysis returns a full report
        payload = {
            "text": "https://example.com/article",
            "type": "url"
        }
        with patch("debunkit_app.scrape_article", return_value=(None, "Failed to fetch URL.")), \
             patch("Core.ai_engine.get_live_context", return_value=("No results.", [])),              patch("Core.ai_engine.urllib.request.urlopen", side_effect=OSError("offline")):
            response = client.post("/analyze", json=payload)
        assert response.status_code == 200
        assert response.is_json
        data = response.get_json()
        assert "verdict" in data
        assert "confidence" in data
        assert "fact_check" in data
        assert "red_flags" in data
        assert "sources" in data
        assert isinstance(data["confidence"], (int, float))
        assert len(data["sources"]) > 0
        assert any("example.com" in s.get("url", "") or "Submitted" in s.get("title", "") for s in data["sources"])


class TestReviews:
    def test_guest_cannot_post_review(self, client):
        res = client.post("/api/reviews", json={"role": "Reader", "rating": 5, "content": "Helpful tool"})
        assert res.status_code == 401
        assert client.get("/api/reviews").get_json()["reviews"] == []

    def test_signed_in_review_uses_account_name(self, client):
        client.post("/register", json={"username": "realreader", "email": "rr@example.com", "password": "StrongPassword123!"})
        client.post("/login", json={"email": "rr@example.com", "password": "StrongPassword123!"})
        res = client.post("/api/reviews", json={"author": "Spoofed Name", "role": "Reader", "rating": 4, "content": "Caught a fake headline."})
        assert res.status_code == 201
        assert res.get_json()["review"]["author_name"] == "realreader"
        assert len(client.get("/api/reviews").get_json()["reviews"]) == 1


class TestCSPNoInlineEventHandlers:
    def test_no_inline_event_handlers_in_templates(self):
        """Verify strict CSP compliance: no inline on* event handler attributes in any template."""
        import glob
        import os
        import re

        template_dir = os.path.join(os.path.dirname(__file__), "..", "Template")
        html_files = glob.glob(os.path.join(template_dir, "*.html"))
        assert len(html_files) > 0, "No template files found to check"

        pattern = re.compile(r'\son[a-z]+="', re.IGNORECASE)
        violations = {}

        for path in html_files:
            filename = os.path.basename(path)
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
                matches = pattern.findall(content)
                if matches:
                    violations[filename] = matches

        assert not violations, f"Templates contain inline event handlers forbidden by CSP: {violations}"
