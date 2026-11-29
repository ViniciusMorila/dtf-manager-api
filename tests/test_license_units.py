"""Regras puras de licença, telefone, chave, rate limit e página admin (sem banco)."""

import asyncio
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.access_log import RedactAdminQueryFilter
from app.db.session import get_session
from app.main import create_app
from app.modules.licenses.models import License, LicensePlanCode, LicenseState
from app.modules.licenses.rules import (
    days_remaining,
    expire_if_due,
    plan_end,
    renewed_expiration,
    state_after_change,
)
from app.modules.licenses.schemas.contract import GerarChaveRequest
from app.shared.exceptions.api import TooManyRequests
from app.shared.exceptions.license import LicenseAlreadyLifetime
from app.shared.security.activation_key import (
    ALPHABET,
    generate_activation_key,
    hash_activation_key,
    normalize_activation_key,
)
from app.shared.security.jwt import create_refresh_token
from app.shared.security.rate_limit import (
    INVALID_ADDRESS_BUCKET,
    RateLimiter,
    address_bucket,
    limit_refresh_token_owner,
    limit_user,
)
from app.shared.utils.calendar import add_calendar_months
from app.shared.utils.machine import normalize_machine_id
from app.shared.utils.phone import normalize_phone

NOW: datetime = datetime(2026, 1, 31, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(("raw", "expected"), [
    ("(11) 91234-5678", "11912345678"), ("11912345678", "11912345678"), ("+55 11 91234-5678", "11912345678"),
    ("5511912345678", "11912345678"), ("(21) 3456-7890", "2134567890"), (" 61.99876.5432 ", "61998765432"),
])
def test_phone_normalized_to_digits(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "1234", "(10) 91234-5678", "(20) 91234-5678", "(11) 81234-5678", "(11) 1234-5678",
    "11 9123a-5678", "(11) 99999-9999", "+1 415 555 0100", "1191234567890", "11/91234-5678", "１１９１２３４５６７８",
])
def test_phone_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)


def test_machine_id_normalization() -> None:
    assert normalize_machine_id("  ABCDEF12-3456  ") == "abcdef12-3456"
    for invalid in ("curto", "com espaço no meio", "x" * 129, "<script>alert</script>"):
        with pytest.raises(ValueError):
            normalize_machine_id(invalid)


def test_activation_key_format_entropy_and_normalization() -> None:
    keys: set[str] = {generate_activation_key() for _ in range(500)}
    assert len(keys) == 500
    for key in keys:
        assert re.fullmatch(rf"[{ALPHABET}]{{4}}(-[{ALPHABET}]{{4}}){{3}}", key)
        assert normalize_activation_key(key.lower().replace("-", " ")) == key
        digest: str = hash_activation_key(key, "a" * 32)
        assert digest != key and len(digest) == 64 and digest != hash_activation_key(key, "b" * 32)
    for invalid in ("", "ABCD-EFGH", "ABCD-EFGH-JKMN-PQR0", "ABCD-EFGH-JKMN-PQRS-TVWX", "ABCD_EFGH_JKMN_PQRS"):
        assert normalize_activation_key(invalid) is None


def make_license(plan: LicensePlanCode, status: LicenseState, expires_at: datetime | None) -> License:
    return License(plan=plan, status=status, activated_at=NOW - timedelta(days=1), expires_at=expires_at)


@pytest.mark.parametrize(("plan", "expected"), [
    (LicensePlanCode.TESTE, NOW + timedelta(days=7)),
    (LicensePlanCode.MENSAL, datetime(2026, 2, 28, 12, 0, tzinfo=UTC)),
    (LicensePlanCode.SEMESTRAL, datetime(2026, 7, 31, 12, 0, tzinfo=UTC)),
    (LicensePlanCode.ANUAL, datetime(2027, 1, 31, 12, 0, tzinfo=UTC)),
    (LicensePlanCode.VITALICIO, None),
])
def test_plan_durations_count_from_start(plan: LicensePlanCode, expected: datetime | None) -> None:
    assert plan_end(plan, NOW) == expected


def test_renewal_adds_to_valid_expiration() -> None:
    current: datetime = NOW + timedelta(days=10)
    license: License = make_license(LicensePlanCode.MENSAL, LicenseState.ATIVA, current)
    assert renewed_expiration(license, LicensePlanCode.ANUAL, NOW) == add_calendar_months(current, 12)


@pytest.mark.parametrize("current", [LicensePlanCode.MENSAL, LicensePlanCode.SEMESTRAL, LicensePlanCode.ANUAL])
def test_renewal_of_valid_paid_plan_keeps_remaining_days(current: LicensePlanCode) -> None:
    expires_at: datetime = NOW + timedelta(days=20)
    license: License = make_license(current, LicenseState.ATIVA, expires_at)
    assert renewed_expiration(license, LicensePlanCode.MENSAL, NOW) == add_calendar_months(expires_at, 1)


@pytest.mark.parametrize("plan", [LicensePlanCode.MENSAL, LicensePlanCode.SEMESTRAL, LicensePlanCode.ANUAL])
def test_paid_plan_over_valid_trial_starts_now_discarding_trial_days(plan: LicensePlanCode) -> None:
    trial: License = make_license(LicensePlanCode.TESTE, LicenseState.ATIVA, NOW + timedelta(days=5))
    assert renewed_expiration(trial, plan, NOW) == plan_end(plan, NOW)


def test_lifetime_over_trial_has_no_expiration() -> None:
    trial: License = make_license(LicensePlanCode.TESTE, LicenseState.ATIVA, NOW + timedelta(days=5))
    assert renewed_expiration(trial, LicensePlanCode.VITALICIO, NOW) is None


@pytest.mark.parametrize("plan", [LicensePlanCode.TESTE, LicensePlanCode.MENSAL])
@pytest.mark.parametrize("status", [LicenseState.ATIVA, LicenseState.EXPIRADA])
def test_renewal_of_expired_starts_now(plan: LicensePlanCode, status: LicenseState) -> None:
    license: License = make_license(plan, status, NOW - timedelta(days=3))
    assert renewed_expiration(license, LicensePlanCode.MENSAL, NOW) == add_calendar_months(NOW, 1)


def test_lifetime_rules() -> None:
    license: License = make_license(LicensePlanCode.ANUAL, LicenseState.ATIVA, NOW + timedelta(days=1))
    assert renewed_expiration(license, LicensePlanCode.VITALICIO, NOW) is None
    lifetime: License = make_license(LicensePlanCode.VITALICIO, LicenseState.ATIVA, None)
    with pytest.raises(LicenseAlreadyLifetime):
        renewed_expiration(lifetime, LicensePlanCode.MENSAL, NOW)
    assert days_remaining(lifetime, NOW) is None
    assert expire_if_due(lifetime, NOW + timedelta(days=10_000)) is False


def test_expiration_and_days_remaining() -> None:
    license: License = make_license(LicensePlanCode.TESTE, LicenseState.ATIVA, NOW + timedelta(days=6, hours=1))
    assert days_remaining(license, NOW) == 7
    assert expire_if_due(license, NOW) is False
    license.expires_at = NOW
    assert expire_if_due(license, NOW) is True and license.status == LicenseState.EXPIRADA
    assert days_remaining(license, NOW) == 0
    blocked: License = make_license(LicensePlanCode.TESTE, LicenseState.BLOQUEADA, NOW - timedelta(days=1))
    assert expire_if_due(blocked, NOW) is False and blocked.status == LicenseState.BLOQUEADA
    assert state_after_change(blocked, NOW) == LicenseState.BLOQUEADA


def test_rate_limiter_sliding_window() -> None:
    limiter: RateLimiter = RateLimiter()
    assert all(limiter.hit("login", "1.1.1.1", 3, 60, now=100.0) is None for _ in range(3))
    assert limiter.hit("login", "1.1.1.1", 3, 60, now=101.0) == 60
    assert limiter.hit("login", "2.2.2.2", 3, 60, now=101.0) is None
    assert limiter.hit("register", "1.1.1.1", 3, 60, now=101.0) is None
    assert limiter.hit("login", "1.1.1.1", 3, 60, now=160.5) is None


def call(method: str, path: str, **kwargs: object) -> Response:
    """Sem banco: a sessão é um mock que estes testes nunca devem alcançar."""
    application = create_app()
    session: MagicMock = MagicMock(spec=Session)
    session.begin.side_effect = AssertionError("banco não deveria ser acessado")
    application.dependency_overrides[get_session] = lambda: session

    async def run() -> Response:
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
            return await client.request(method, path, **kwargs)  # type: ignore[arg-type]

    return asyncio.run(run())


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "testing")
    monkeypatch.setenv("JWT_ACCESS_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("JWT_REFRESH_SECRET", secrets.token_hex(32))


@pytest.mark.parametrize(("path", "body"), [
    ("/auth/login", {"email": "invalido", "password": "x"}),
    ("/auth/register", {"email": "invalido"}),
    ("/licencas/ativar-chave", {"chave": ""}),
])
def test_rate_limit_applies_before_validation(isolated: None, monkeypatch: pytest.MonkeyPatch,
                                              path: str, body: dict[str, str]) -> None:
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "3")
    monkeypatch.setenv("RATE_LIMIT_REGISTER_REQUESTS", "3")
    statuses: list[int] = [call("POST", path, json=body).status_code for _ in range(3)]
    assert statuses == [422, 422, 422]
    blocked: Response = call("POST", path, json=body)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "MUITAS_TENTATIVAS"
    assert int(blocked.headers["retry-after"]) >= 1


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/auth/refresh", {"refresh_token": ""}),
    ("POST", "/auth/logout", {"refresh_token": ""}),
    ("GET", "/licencas/status", None),
])
def test_session_routes_have_an_ip_limit_applied_before_validation(
        isolated: None, monkeypatch: pytest.MonkeyPatch, method: str, path: str,
        body: dict[str, str] | None) -> None:
    monkeypatch.setenv("RATE_LIMIT_SESSION_REQUESTS", "3")
    statuses: list[int] = [call(method, path, json=body).status_code for _ in range(3)]
    assert 429 not in statuses
    blocked: Response = call(method, path, json=body)
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "MUITAS_TENTATIVAS"
    assert int(blocked.headers["retry-after"]) >= 1


def test_session_routes_are_limited_per_route_not_together(isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_SESSION_REQUESTS", "2")
    for _ in range(2):
        call("POST", "/auth/refresh", json={"refresh_token": ""})
    assert call("POST", "/auth/refresh", json={"refresh_token": ""}).status_code == 429
    assert call("POST", "/auth/logout", json={"refresh_token": ""}).status_code == 422
    assert call("POST", "/auth/login", json={"email": "invalido", "password": "x"}).status_code == 422


def test_session_limit_defaults_are_generous_for_normal_use(isolated: None) -> None:
    # Validação a cada hora e na abertura do app: dezenas de chamadas por minuto não devem ser recusadas.
    statuses: list[int] = [call("POST", "/auth/refresh", json={"refresh_token": ""}).status_code
                           for _ in range(100)]
    assert 429 not in statuses
    for _ in range(25):
        limit_user("licencas_status", "usuario-normal")


def test_user_limit_by_refresh_token_owner(isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "2")
    owner, other = create_refresh_token(uuid4()), create_refresh_token(uuid4())
    limit_refresh_token_owner("auth_refresh", owner)
    limit_refresh_token_owner("auth_refresh", create_refresh_token(uuid4()))
    limit_refresh_token_owner("auth_refresh", owner)
    with pytest.raises(TooManyRequests) as limited:
        limit_refresh_token_owner("auth_refresh", owner)
    assert int(limited.value.headers["Retry-After"]) >= 1
    # Outro usuário, outra rota, token inválido ou forjado não gastam o limite deste usuário.
    limit_refresh_token_owner("auth_refresh", other)
    limit_refresh_token_owner("auth_logout", owner)
    for invalid in ("lixo", "", owner[:-3] + "abc"):
        for _ in range(5):
            limit_refresh_token_owner("auth_refresh", invalid)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    limit_refresh_token_owner("auth_refresh", owner)
    limit_user("licencas_status", "qualquer")


def test_registration_ip_limit_is_stricter_and_longer(isolated: None) -> None:
    body: dict[str, str] = {"email": "invalido"}
    assert [call("POST", "/auth/register", json=body).status_code for _ in range(5)] == [422] * 5
    blocked: Response = call("POST", "/auth/register", json=body)
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 3000
    assert call("POST", "/auth/login", json={"email": "invalido", "password": "x"}).status_code == 422


def test_forwarded_header_ignored_by_default(isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sem RATE_LIMIT_TRUST_PROXY o cliente não escolhe o próprio IP."""
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "2")
    body: dict[str, str] = {"email": "invalido", "password": "x"}
    statuses = [call("POST", "/auth/login", json=body, headers={"X-Forwarded-For": f"9.9.9.{index}"}).status_code
                for index in range(3)]
    assert statuses == [422, 422, 429]


def test_trusted_proxy_uses_last_value_of_all_header_lines(isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_TRUST_PROXY", "true")
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "2")
    body: dict[str, str] = {"email": "invalido", "password": "x"}
    for index in range(2):
        call("POST", "/auth/login", json=body, headers={"X-Forwarded-For": f"9.9.9.{index}, 200.1.2.3"})
    # Trocar o valor controlado pelo cliente não escapa do limite, nem com linha separada do cabeçalho.
    spoofed: Response = call("POST", "/auth/login", json=body, headers={"X-Forwarded-For": "8.8.8.8, 200.1.2.3"})
    assert spoofed.status_code == 429
    two_lines: Response = call("POST", "/auth/login", json=body,
                               headers=[("X-Forwarded-For", "7.7.7.7"), ("X-Forwarded-For", "200.1.2.3")])
    assert two_lines.status_code == 429
    other: Response = call("POST", "/auth/login", json=body, headers={"X-Forwarded-For": "8.8.8.8, 200.1.2.4"})
    assert other.status_code == 422


@pytest.mark.parametrize(("address", "bucket"), [
    ("200.1.2.3", "200.1.2.3"), ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"), ("::ffff:200.1.2.3", "200.1.2.3"),
    ("nao-e-ip", INVALID_ADDRESS_BUCKET), ("1.2.3.4.5", INVALID_ADDRESS_BUCKET),
])
def test_address_buckets(address: str, bucket: str) -> None:
    assert address_bucket(address) == bucket


def test_rate_limiter_memory_is_capped() -> None:
    limiter: RateLimiter = RateLimiter(max_keys=3)
    for index in range(10):
        limiter.hit("login", f"10.0.0.{index}", 5, 60, now=100.0 + index)
    assert len(limiter) == 3
    # As chaves recentes continuam contadas; as mais antigas foram descartadas.
    assert limiter.blocked("login", "10.0.0.9", 1, 60, now=110.0) is not None


def test_account_limit_blocks_and_records_separately() -> None:
    limiter: RateLimiter = RateLimiter()
    for _ in range(2):
        assert limiter.blocked("conta", "ana@example.com", 2, 900, now=10.0) is None
        limiter.record("conta", "ana@example.com", 900, now=10.0)
    assert limiter.blocked("conta", "ana@example.com", 2, 900, now=11.0) == 900
    assert limiter.blocked("conta", "ana@example.com", 2, 900, now=911.0) is None


def test_rate_limit_diagnostics_log(isolated: None, monkeypatch: pytest.MonkeyPatch,
                                    caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("RATE_LIMIT_DIAGNOSTICS", "true")
    # alembic/env.py usa fileConfig, que desativa loggers existentes quando test_db.py roda antes.
    monkeypatch.setattr(logging.getLogger("app.shared.security.rate_limit"), "disabled", False)
    with caplog.at_level("WARNING", logger="app.shared.security.rate_limit"):
        call("POST", "/auth/login", json={"email": "invalido", "password": "senha-secreta-1"},
             headers=[("X-Forwarded-For", "7.7.7.7"), ("X-Forwarded-For", "200.1.2.3")])
    message: str = next(record.getMessage() for record in caplog.records if "rate_limit_client_ip" in record.getMessage())
    assert "xff_header_lines=2" in message and "'7.7.7.7', '200.1.2.3'" in message
    assert "trust_proxy=False" in message and "senha-secreta-1" not in message


def test_license_routes_require_authentication(isolated: None) -> None:
    for method, path in (("GET", "/licencas/status"), ("GET", "/admin/licencas"), ("POST", "/admin/chaves")):
        response: Response = call(method, path, json={} if method == "POST" else None)
        assert response.status_code in (401, 422)
    unauthenticated: Response = call("GET", "/admin/licencas")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"
    no_credentials: Response = call("POST", "/licencas/ativar-chave", json={"chave": "ABCD-EFGH-JKMN-PQRS"})
    assert no_credentials.status_code == 401


def test_admin_panel_is_static_with_nonce_csp(isolated: None) -> None:
    response: Response = call("GET", "/admin")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    nonce: str = re.search(r"script-src 'nonce-([^']+)'", response.headers["content-security-policy"]).group(1)
    assert f'<script nonce="{nonce}">' in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "innerHTML" not in response.text
    assert call("GET", "/admin").headers["content-security-policy"] != response.headers["content-security-policy"]


def access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                             ("200.1.2.3:5000", "GET", path, "1.1", 200), None)


@pytest.mark.parametrize(("path", "expected"), [
    ("/admin/licencas?busca=Maria%20Silva&status=ATIVA", "/admin/licencas?[omitido]"),
    ("/admin/chaves?busca=11912345678", "/admin/chaves?[omitido]"),
    ("/admin/licencas", "/admin/licencas"),
    ("/licencas/status", "/licencas/status"),
    ("/payments/x?type=payment", "/payments/x?type=payment"),
])
def test_access_log_redacts_admin_query(path: str, expected: str) -> None:
    record: logging.LogRecord = access_record(path)
    assert RedactAdminQueryFilter().filter(record) is True
    assert record.getMessage() == f'200.1.2.3:5000 - "GET {expected} HTTP/1.1" 200'
    assert "Maria" not in record.getMessage() and "11912345678" not in record.getMessage()


def test_create_app_installs_redaction_once(isolated: None) -> None:
    create_app()
    create_app()
    filters = [item for item in logging.getLogger("uvicorn.access").filters if isinstance(item, RedactAdminQueryFilter)]
    assert len(filters) == 1


# --- Dados do cliente ao gerar chave ----------------------------------------------------

def key_request(**extra: object) -> GerarChaveRequest:
    return GerarChaveRequest.model_validate(
        {"plano": "MENSAL", "nome_cliente": "Ana", "contato_cliente": "11999990000", **extra})


def test_key_request_without_new_fields_is_unchanged() -> None:
    data: GerarChaveRequest = key_request()
    assert (data.email_cliente, data.indicacao, data.observacao) == (None, None, None)


def test_key_request_normalizes_new_fields() -> None:
    data: GerarChaveRequest = key_request(
        email_cliente=" ANA@Example.com ", indicacao="  Instagram  ", observacao="  pago via Pix  ")
    assert (data.email_cliente, data.indicacao, data.observacao) == (
        "ana@example.com", "Instagram", "pago via Pix")


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_key_request_empty_optional_fields_become_none(empty: str | None) -> None:
    data: GerarChaveRequest = key_request(email_cliente=empty, indicacao=empty, observacao=empty)
    assert (data.email_cliente, data.indicacao, data.observacao) == (None, None, None)


@pytest.mark.parametrize(("field", "value"), [
    ("email_cliente", "nao-e-email"), ("indicacao", "x" * 101), ("observacao", "x" * 1001)])
def test_key_request_rejects_invalid_optional_fields(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        key_request(**{field: value})
