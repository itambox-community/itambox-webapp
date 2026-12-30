"""Contract tests for the non-production evaluation Docker Compose stack."""

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
EVAL_COMPOSE_PATH = REPO_ROOT / "docker-compose.eval.yml"
PROD_COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"

PINNED_IMAGE_RE = re.compile(r"^[^@]+:[^:@]+@sha256:[0-9a-f]{64}$")


def _load_compose(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _command_script(service):
    command = service["command"]
    assert isinstance(command, list)
    assert command[:2] == ["sh", "-c"]
    return command[2]


def _depends_condition(service, dependency):
    return service["depends_on"][dependency]["condition"]


class TestEvalComposeContract:
    def setup_method(self):
        self.eval_compose = _load_compose(EVAL_COMPOSE_PATH)
        self.prod_compose = _load_compose(PROD_COMPOSE_PATH)
        self.eval_text = EVAL_COMPOSE_PATH.read_text(encoding="utf-8")
        self.eval_services = self.eval_compose["services"]
        self.prod_services = self.prod_compose["services"]

    def test_eval_stack_defines_required_services(self):
        assert {"db", "valkey", "eval-init", "app", "worker"} <= set(self.eval_services)

    def test_images_match_production_pins(self):
        for service_name in ("db", "valkey"):
            eval_image = self.eval_services[service_name]["image"]
            prod_image = self.prod_services[service_name]["image"]
            assert eval_image == prod_image
            assert PINNED_IMAGE_RE.fullmatch(eval_image), eval_image
            assert "@sha256:" in eval_image

        for service in self.eval_services.values():
            if "image" in service:
                assert PINNED_IMAGE_RE.fullmatch(service["image"]), service["image"]

    def test_eval_stack_is_labelled_non_production(self):
        lowered = self.eval_text.lower()
        assert "non-production" in lowered
        assert "evaluation" in lowered
        assert "do not expose" in lowered
        assert "NON-PRODUCTION EVALUATION STACK" in _command_script(self.eval_services["eval-init"])

    def test_secret_key_is_generated_not_hardcoded(self):
        # No service environment may carry a literal/static secret key.
        assert "ITAMBOX_SECRET_KEY:" not in self.eval_text
        for service_name in ("eval-init", "app", "worker"):
            environment = self.eval_services[service_name]["environment"]
            assert "ITAMBOX_SECRET_KEY" not in environment
            script = _command_script(self.eval_services[service_name])
            assert "/eval-secrets/secret_key" in script
            assert "ITAMBOX_SECRET_KEY" in script

        init_script = _command_script(self.eval_services["eval-init"])
        assert "secrets.token_urlsafe(64)" in init_script
        assert "if [ ! -s /eval-secrets/secret_key ]" in init_script
        assert "python manage.py migrate --noinput" in init_script
        assert "admin_password" in init_script
        assert "admin@eval.local" in init_script
        assert "http://localhost:8000" in init_script

    def test_eval_environment_overrides(self):
        expected = {
            "ITAMBOX_ENV": "prod",
            "ITAMBOX_SECURE_SSL_REDIRECT": "False",
            "ITAMBOX_HSTS_SECONDS": "0",
            "ITAMBOX_REQUIRE_MFA": "False",
            "ITAMBOX_ALLOWED_HOSTS": "localhost,127.0.0.1",
            "ITAMBOX_CSRF_TRUSTED_ORIGINS": "http://localhost:8000,http://127.0.0.1:8000",
            "ITAMBOX_EMAIL_BACKEND": "django.core.mail.backends.console.EmailBackend",
            "ITAMBOX_DB_SSLMODE": "disable",
            "ITAMBOX_CACHE_BACKEND": "redis",
            "ITAMBOX_REDIS_URL": "redis://valkey:6379/1",
            "ITAMBOX_DB_PASSWORD": "${ITAMBOX_EVAL_DB_PASSWORD:-itambox-eval-not-for-prod}",
        }
        for service_name in ("eval-init", "app", "worker"):
            environment = self.eval_services[service_name]["environment"]
            for key, value in expected.items():
                assert environment[key] == value, (service_name, key)

    def test_eval_services_do_not_require_env_file(self):
        for service_name in ("eval-init", "app", "worker"):
            assert "env_file" not in self.eval_services[service_name]

    def test_startup_ordering_and_commands(self):
        init_service = self.eval_services["eval-init"]
        assert _depends_condition(init_service, "db") == "service_healthy"
        assert _depends_condition(init_service, "valkey") == "service_healthy"
        assert init_service["restart"] == "no"

        for service_name in ("app", "worker"):
            service = self.eval_services[service_name]
            assert _depends_condition(service, "db") == "service_healthy"
            assert _depends_condition(service, "valkey") == "service_healthy"
            assert _depends_condition(service, "eval-init") == "service_completed_successfully"
            assert any("eval-secrets:/eval-secrets" in volume for volume in service["volumes"])
            assert service["environment"]["ITAMBOX_AUTO_MIGRATE"] == "False"
            assert "ITAMBOX_AUTO_MIGRATE" not in init_service["environment"]

        app_script = _command_script(self.eval_services["app"])
        assert "exec /app/entrypoint.sh web" in app_script
        assert "/health/" in str(self.eval_services["app"]["healthcheck"]["test"])

        worker_script = _command_script(self.eval_services["worker"])
        assert "exec /app/entrypoint.sh worker" in worker_script

        init_volumes = init_service["volumes"]
        assert any("eval-secrets:/eval-secrets" in volume for volume in init_volumes)

    def test_eval_init_stays_on_the_entrypoint_passthrough_path(self):
        init_command = self.eval_services["eval-init"]["command"]
        assert init_command[:2] == ["sh", "-c"]
        assert "python manage.py migrate --noinput" in init_command[2]
        assert "/app/entrypoint.sh" not in init_command[2]

    def test_eval_database_password_is_clearly_non_production(self):
        db_environment = self.eval_services["db"]["environment"]
        assert db_environment["POSTGRES_PASSWORD"] == "${ITAMBOX_EVAL_DB_PASSWORD:-itambox-eval-not-for-prod}"

    def test_production_compose_still_fails_closed_without_db_password(self):
        prod_db = self.prod_services["db"]
        assert prod_db["environment"]["POSTGRES_PASSWORD"] == "${ITAMBOX_DB_PASSWORD:?set ITAMBOX_DB_PASSWORD in .env}"
        assert self.prod_services["app"]["env_file"] == ".env"
        assert self.prod_services["worker"]["env_file"] == ".env"
