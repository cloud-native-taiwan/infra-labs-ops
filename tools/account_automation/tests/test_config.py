import pytest

from account_automation import config as config_module
from account_automation.config import load_config


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "load_dotenv", lambda *args, **kwargs: False)


def test_load_config_reads_env(monkeypatch: pytest.MonkeyPatch, make_config) -> None:
    expected = make_config()
    env_vars = {
        "INFRA_LABS_GOOGLE_SERVICE_ACCOUNT_JSON": expected.google_service_account_json,
        "INFRA_LABS_SPREADSHEET_ID": expected.spreadsheet_id,
        "INFRA_LABS_WORKSHEET_NAME": expected.worksheet_name,
        "INFRA_LABS_OPENSTACK_CLOUD": expected.openstack_cloud,
        "INFRA_LABS_OPENSTACK_DOMAIN_ID": expected.openstack_domain_id,
        "INFRA_LABS_OPENSTACK_MEMBER_ROLE": expected.openstack_member_role,
        "INFRA_LABS_OPENSTACK_LB_ROLE": expected.openstack_lb_role,
        "INFRA_LABS_RESEND_API_KEY": expected.resend_api_key,
        "INFRA_LABS_RESEND_FROM_EMAIL": expected.resend_from_email,
        "INFRA_LABS_EXPIRY_WARNING_DAYS": str(expected.expiry_warning_days),
        "INFRA_LABS_GRACE_PERIOD_DAYS": str(expected.grace_period_days),
        "INFRA_LABS_DRY_RUN": "true",
        "INFRA_LABS_LOG_LEVEL": expected.log_level,
    }

    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    config = load_config()

    assert config == make_config(dry_run=True)


def test_load_config_raises_for_missing_required_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    required_keys = [
        "INFRA_LABS_GOOGLE_SERVICE_ACCOUNT_JSON",
        "INFRA_LABS_SPREADSHEET_ID",
        "INFRA_LABS_OPENSTACK_DOMAIN_ID",
        "INFRA_LABS_RESEND_API_KEY",
        "INFRA_LABS_RESEND_FROM_EMAIL",
    ]

    for key in required_keys:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ValueError, match="Missing required environment variables"):
        load_config()


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch, make_config) -> None:
    expected = make_config()
    for key, value in {
        "INFRA_LABS_GOOGLE_SERVICE_ACCOUNT_JSON": expected.google_service_account_json,
        "INFRA_LABS_SPREADSHEET_ID": expected.spreadsheet_id,
        "INFRA_LABS_OPENSTACK_DOMAIN_ID": expected.openstack_domain_id,
        "INFRA_LABS_RESEND_API_KEY": expected.resend_api_key,
        "INFRA_LABS_RESEND_FROM_EMAIL": expected.resend_from_email,
    }.items():
        monkeypatch.setenv(key, value)


def test_admin_email_optional(monkeypatch: pytest.MonkeyPatch, required_env: None) -> None:
    monkeypatch.delenv("INFRA_LABS_ADMIN_EMAIL", raising=False)

    config = load_config()
    assert config.admin_email == ""


def test_admin_email_comma_separated(monkeypatch: pytest.MonkeyPatch, required_env: None) -> None:
    monkeypatch.setenv("INFRA_LABS_ADMIN_EMAIL", "a@x.com,b@y.com")

    config = load_config()
    assert config.admin_email == "a@x.com,b@y.com"


def test_admin_email_invalid_raises(monkeypatch: pytest.MonkeyPatch, required_env: None) -> None:
    monkeypatch.setenv("INFRA_LABS_ADMIN_EMAIL", "invalid")

    with pytest.raises(ValueError, match="Invalid email in admin_email"):
        load_config()


def test_load_config_require_all_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFRA_LABS_OPENSTACK_DOMAIN_ID", "domain-id")
    for key in [
        "INFRA_LABS_GOOGLE_SERVICE_ACCOUNT_JSON",
        "INFRA_LABS_SPREADSHEET_ID",
        "INFRA_LABS_RESEND_API_KEY",
        "INFRA_LABS_RESEND_FROM_EMAIL",
    ]:
        monkeypatch.delenv(key, raising=False)

    config = load_config(require_all=False)
    assert config.openstack_domain_id == "domain-id"
    assert config.google_service_account_json == ""


def test_load_config_reads_textfile_collector_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INFRA_LABS_OPENSTACK_DOMAIN_ID", "domain-id")
    monkeypatch.delenv("INFRA_LABS_TEXTFILE_COLLECTOR_DIR", raising=False)

    assert (
        load_config(require_all=False).textfile_collector_dir
        == "/var/lib/node_exporter/textfile_collector"
    )

    monkeypatch.setenv("INFRA_LABS_TEXTFILE_COLLECTOR_DIR", "/metrics")
    assert load_config(require_all=False).textfile_collector_dir == "/metrics"
