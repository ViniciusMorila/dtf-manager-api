"""Ponta a ponta das licenças via HTTP com PostgreSQL real, revertido ao final.

Requer DATABASE_URL de um banco de TESTE com `alembic upgrade head` aplicado;
sem ela os testes são ignorados. Os testes de concorrência gravam e apagam
dados reais e só rodam quando o nome do banco contém "test".
"""

import asyncio
import hmac
import os
import secrets
import threading
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.session import get_engine, get_session
from app.main import create_app
from app.modules.auth.models import RefreshToken
from app.modules.auth.registration import register_user
from app.modules.licenses import admin_service
from app.modules.licenses.models import (
    ActivationKey,
    ActivationKeyStatus,
    License,
    LicensePlanCode,
    LicenseReset,
    LicenseState,
    TrialUsage,
)
from app.modules.licenses.schemas.contract import GerarChaveRequest
from app.modules.licenses.service import redeem_key
from app.modules.users.models import User, UserRole
from app.modules.users.schemas.input import UserCreate
from app.shared.exceptions.license import InvalidActivationKey, TrialAlreadyUsed
from app.shared.security.password import hash_password
from app.shared.utils.calendar import add_calendar_months
from scripts.backfill_licenses import backfill_licenses
from scripts.seed_admin import PromotionRefused, seed_admin

HEAD: str = "0005_key_customer_details"


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if Settings().database_url is None:
        pytest.skip("DATABASE_URL ausente: licenças no PostgreSQL não verificadas")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "testing")
    monkeypatch.setenv("JWT_ACCESS_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("JWT_REFRESH_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("ACTIVATION_KEY_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


@pytest.fixture
def db(environment: None) -> Generator[Session, None, None]:
    """Commits dos serviços viram savepoints; tudo é revertido ao final."""
    with get_engine().connect() as connection:
        if MigrationContext.configure(connection).get_current_revision() != HEAD:
            pytest.skip(f"banco sem a migration {HEAD}: execute alembic upgrade head no banco de teste")
        connection.rollback()
        outer = connection.begin()
        try:
            with Session(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as session:
                yield session
        finally:
            outer.rollback()


def settle(session: Session) -> None:
    """Fecha a transação implícita de leituras do teste (cada requisição real usa sessão nova)."""
    if session.in_transaction():
        session.commit()


def random_phone() -> str:
    while True:
        subscriber: str = "9" + f"{secrets.randbelow(10**8):08d}"
        if len(set(subscriber)) > 1:
            return f"(11) {subscriber[:5]}-{subscriber[5:]}"


def random_machine() -> str:
    return f"PC-{uuid4().hex}"


@dataclass
class Account:
    email: str
    password: str
    phone: str
    machine: str
    token: str | None = None


class Api:
    def __init__(self, application: FastAPI, session: Session) -> None:
        self.application = application
        self.session = session

    def request(self, method: str, path: str, *, json: Any = None, token: str | None = None,
                headers: dict[str, str] | None = None) -> Response:
        settle(self.session)
        all_headers: dict[str, str] = dict(headers or {})
        if token:
            all_headers["Authorization"] = f"Bearer {token}"

        async def run() -> Response:
            async with AsyncClient(transport=ASGITransport(app=self.application), base_url="http://test") as client:
                return await client.request(method, path, json=json, headers=all_headers)

        return asyncio.run(run())

    def register(self, *, phone: str | None = None, machine: str | None = None,
                 key: str | None = None) -> tuple[Account, Response]:
        account = Account(email=f"{uuid4().hex}@example.com", password=secrets.token_urlsafe(16) + "a1",
                          phone=phone or random_phone(), machine=machine or random_machine())
        body: dict[str, Any] = {
            "nome": "Cliente Teste", "telefone": account.phone, "email": account.email,
            "senha": account.password, "id_maquina": account.machine}
        if key is not None:
            body["chave_ativacao"] = key
        return account, self.request("POST", "/auth/register", json=body)

    def login(self, account: Account, machine: str | None = "__same__") -> Response:
        body: dict[str, Any] = {"email": account.email, "senha": account.password}
        target: str | None = account.machine if machine == "__same__" else machine
        if target is not None:
            body["id_maquina"] = target
        response: Response = self.request("POST", "/auth/login", json=body)
        if response.status_code == 200:
            account.token = response.json()["access_token"]
        return response

    def status(self, account: Account, machine: str | None = None) -> Response:
        return self.request("GET", "/licencas/status", token=account.token,
                            headers={"X-Id-Maquina": machine or account.machine})

    def activate(self, account: Account, key: str, *, machine: str | None = None,
                 with_password: bool = False) -> Response:
        body: dict[str, Any] = {"chave": key, "id_maquina": machine or account.machine}
        if with_password:
            body.update(email=account.email, senha=account.password)
        return self.request("POST", "/licencas/ativar-chave", json=body,
                            token=None if with_password else account.token)

    def license_of(self, account: Account) -> License:
        settle(self.session)
        self.session.expire_all()
        license: License = self.session.scalars(select(License).join(User).where(User.email == account.email)).one()
        settle(self.session)
        return license

    def set_expiration(self, account: Account, when: datetime) -> None:
        settle(self.session)
        with self.session.begin():
            self.session.execute(update(License).where(
                License.user_id == select(User.id).where(User.email == account.email).scalar_subquery(),
            ).values(expires_at=when))


@pytest.fixture
def api(db: Session) -> Api:
    application: FastAPI = create_app()
    application.dependency_overrides[get_session] = lambda: db
    return Api(application, db)


@pytest.fixture
def admin(api: Api, db: Session) -> Account:
    account = Account(email=f"admin-{uuid4().hex}@example.com", password=secrets.token_urlsafe(16) + "a1",
                      phone="", machine="")
    settle(db)
    seed_admin(db, email=account.email, password=account.password, name="Admin Teste")
    response: Response = api.login(account, machine=None)
    assert response.status_code == 200, response.text
    return account


def new_key(api: Api, admin: Account, plan: str) -> str:
    response: Response = api.request("POST", "/admin/chaves", token=admin.token, json={
        "plano": plan, "nome_cliente": "Cliente Chave", "contato_cliente": "(11) 98888-7777"})
    assert response.status_code == 201, response.text
    return response.json()["chave"]


def error_code(response: Response) -> str:
    return response.json()["error"]["code"]


# --- Cadastro e trava de teste -----------------------------------------------------------

def test_registration_creates_bound_trial(api: Api) -> None:
    before: datetime = datetime.now(UTC)
    account, response = api.register()
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"user", "subscription", "licenca"} and body["subscription"] is None
    assert body["licenca"]["plano"] == "TESTE" and body["licenca"]["status"] == "ATIVA"
    assert body["licenca"]["dias_restantes"] == 7
    license: License = api.license_of(account)
    assert license.machine_id == account.machine.lower()
    assert license.phone == "".join(ch for ch in account.phone if ch.isdigit())
    assert before + timedelta(days=7) <= license.expires_at <= datetime.now(UTC) + timedelta(days=7)
    trial: TrialUsage = api.session.scalars(select(TrialUsage).where(TrialUsage.machine_id == license.machine_id)).one()
    assert trial.phone == license.phone


def test_second_trial_on_same_machine_is_refused(api: Api) -> None:
    first, _ = api.register()
    _, response = api.register(machine=first.machine.upper())
    assert response.status_code == 409
    assert error_code(response) == "TESTE_JA_UTILIZADO"
    assert "utilizado" in response.json()["error"]["message"]


def test_second_trial_with_same_phone_on_other_machine_is_refused(api: Api) -> None:
    first, _ = api.register()
    digits: str = "".join(ch for ch in first.phone if ch.isdigit())
    _, response = api.register(phone=f"+55 {digits}")
    assert response.status_code == 409
    assert error_code(response) == "TESTE_JA_UTILIZADO"


def test_refused_trial_does_not_create_account(api: Api) -> None:
    first, _ = api.register()
    second, response = api.register(machine=first.machine)
    assert response.status_code == 409
    assert api.session.scalar(select(User.id).where(User.email == second.email)) is None


def test_trial_lock_survives_account_deletion(api: Api, db: Session) -> None:
    account, _ = api.register()
    settle(db)
    with db.begin():
        db.execute(delete(User).where(User.email == account.email))
    assert db.scalar(select(TrialUsage.user_id).where(TrialUsage.machine_id == account.machine.lower())) is None
    _, response = api.register(machine=account.machine)
    assert error_code(response) == "TESTE_JA_UTILIZADO"


def forget_account(db: Session, account: Account) -> None:
    """Apaga a conta (e a licença em cascata); a trava de teste da máquina e do telefone permanece."""
    settle(db)
    with db.begin():
        db.execute(delete(User).where(User.email == account.email))


def hmac_key(key: str) -> str:
    return hmac.new(Settings().validate_activation_key_secret().encode(), key.encode(), sha256).hexdigest()


def key_status(db: Session, key: str) -> ActivationKeyStatus:
    settle(db)
    db.expire_all()
    status: ActivationKeyStatus = db.scalars(select(ActivationKey.status).where(
        ActivationKey.key_hash == hmac_key(key))).one()
    settle(db)
    return status


def test_registration_with_key_after_trial_used_on_machine(api: Api, admin: Account, db: Session) -> None:
    used, _ = api.register()
    forget_account(db, used)
    key: str = new_key(api, admin, "ANUAL")
    account, response = api.register(machine=used.machine, key=key)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["licenca"]["plano"] == "ANUAL" and body["licenca"]["vitalicia"] is False
    assert body["licenca"]["dias_restantes"] >= 364
    license: License = api.license_of(account)
    assert license.plan == LicensePlanCode.ANUAL and license.machine_id == used.machine.lower()
    assert key_status(db, key) == ActivationKeyStatus.USADA
    # Nenhum teste foi criado: a trava continua só com o registro antigo da máquina.
    assert db.scalars(select(TrialUsage).where(TrialUsage.machine_id == used.machine.lower())).one().user_id is None
    assert api.login(account).status_code == 200


def test_registration_with_key_after_trial_used_with_phone(api: Api, admin: Account, db: Session) -> None:
    used, _ = api.register()
    digits: str = "".join(ch for ch in used.phone if ch.isdigit())
    key: str = new_key(api, admin, "MENSAL")
    account, response = api.register(phone=used.phone, key=key)
    assert response.status_code == 201, response.text
    assert response.json()["licenca"]["plano"] == "MENSAL"
    assert api.license_of(account).phone == digits
    # O telefone continua preso só ao teste: não há nova linha de trava com ele.
    assert len(db.scalars(select(TrialUsage).where(TrialUsage.phone == digits)).all()) == 1
    # A máquina que comprou também não recebe um teste depois.
    forget_account(db, account)
    _, refused = api.register(machine=account.machine)
    assert refused.status_code == 409 and error_code(refused) == "TESTE_JA_UTILIZADO"


def test_registration_with_invalid_key_creates_nothing(api: Api, db: Session) -> None:
    for bad in ("ABCD-EFGH-JKMN-PQRS", "nao-e-chave", ""):
        account, response = api.register(key=bad)
        assert response.status_code == 422 and error_code(response) == "CHAVE_INVALIDA", bad
        settle(db)
        assert db.scalar(select(User.id).where(User.email == account.email)) is None
        assert db.scalar(select(TrialUsage.id).where(TrialUsage.machine_id == account.machine.lower())) is None
        assert db.scalar(select(License.id).where(License.machine_id == account.machine.lower())) is None
    # A mesma máquina ainda pode abrir o teste depois: nada ficou preso.
    machine: str = random_machine()
    api.register(machine=machine, key="ABCD-EFGH-JKMN-PQRS")
    _, trial = api.register(machine=machine)
    assert trial.status_code == 201 and trial.json()["licenca"]["plano"] == "TESTE"


def test_registration_with_used_key_is_refused_without_account(api: Api, admin: Account, db: Session) -> None:
    key: str = new_key(api, admin, "SEMESTRAL")
    first, ok = api.register(key=key)
    assert ok.status_code == 201
    second, response = api.register(key=key.lower())
    assert response.status_code == 422 and error_code(response) == "CHAVE_INVALIDA"
    settle(db)
    assert db.scalar(select(User.id).where(User.email == second.email)) is None
    assert api.license_of(first).plan == LicensePlanCode.SEMESTRAL


def test_registration_with_cancelled_key_is_refused(api: Api, admin: Account, db: Session) -> None:
    key: str = new_key(api, admin, "ANUAL")
    settle(db)
    with db.begin():
        db.execute(update(ActivationKey).where(ActivationKey.key_hash == hmac_key(key))
                   .values(status=ActivationKeyStatus.CANCELADA))
    account, response = api.register(key=key)
    assert response.status_code == 422 and error_code(response) == "CHAVE_INVALIDA"
    settle(db)
    assert db.scalar(select(User.id).where(User.email == account.email)) is None


def test_registration_with_lifetime_key(api: Api, admin: Account) -> None:
    account, response = api.register(key=new_key(api, admin, "VITALICIO"))
    assert response.status_code == 201, response.text
    licenca = response.json()["licenca"]
    assert licenca["plano"] == "VITALICIO" and licenca["vitalicia"] is True
    assert licenca["data_expiracao"] is None and licenca["dias_restantes"] is None
    assert api.license_of(account).expires_at is None


def test_registration_with_key_on_machine_of_another_active_license_keeps_key(
        api: Api, admin: Account, db: Session) -> None:
    owner, _ = api.register()
    key: str = new_key(api, admin, "ANUAL")
    account, response = api.register(machine=owner.machine, key=key)
    assert response.status_code == 409 and error_code(response) == "MAQUINA_EM_USO"
    assert key_status(db, key) == ActivationKeyStatus.DISPONIVEL
    assert db.scalar(select(User.id).where(User.email == account.email)) is None


def test_registration_with_key_for_existing_email_does_not_consume_key(api: Api, admin: Account, db: Session) -> None:
    existing, _ = api.register()
    key: str = new_key(api, admin, "MENSAL")
    response: Response = api.request("POST", "/auth/register", json={
        "nome": "Outra", "telefone": random_phone(), "email": existing.email, "senha": "outra-senha-1a",
        "id_maquina": random_machine(), "chave_ativacao": key})
    assert response.status_code == 409 and error_code(response) == "EMAIL_ALREADY_EXISTS"
    assert key_status(db, key) == ActivationKeyStatus.DISPONIVEL


def test_registration_without_key_is_unchanged(api: Api, db: Session) -> None:
    account, response = api.register()
    assert response.status_code == 201 and response.json()["licenca"]["plano"] == "TESTE"
    trial: TrialUsage = db.scalars(select(TrialUsage).where(TrialUsage.machine_id == account.machine.lower())).one()
    assert trial.phone == api.license_of(account).phone
    assert api.register(machine=account.machine)[1].status_code == 409


def test_registration_referral_is_saved_and_listed_for_admin(api: Api, admin: Account, db: Session) -> None:
    account: Account = Account(email=f"{uuid4().hex}@example.com", password=secrets.token_urlsafe(16) + "a1",
                               phone=random_phone(), machine=random_machine())
    response: Response = api.request("POST", "/auth/register", json={
        "nome": "Cliente Indicado", "telefone": account.phone, "email": account.email, "senha": account.password,
        "id_maquina": account.machine, "indicacao": "  Parceiro Zeta  "})
    assert response.status_code == 201, response.text
    assert db.scalars(select(User).where(User.email == account.email)).one().referral == "Parceiro Zeta"
    listed = api.request("GET", "/admin/licencas?busca=parceiro zeta", token=admin.token).json()["itens"]
    assert [item["usuario"]["email"] for item in listed] == [account.email]
    assert listed[0]["usuario"]["indicacao"] == "Parceiro Zeta" and listed[0]["usuario"]["cadastrado_em"]


def test_registration_without_referral_stores_null(api: Api, db: Session) -> None:
    account, response = api.register()
    assert response.status_code == 201
    assert db.scalars(select(User).where(User.email == account.email)).one().referral is None


def test_invalid_phone_code(api: Api) -> None:
    _, response = api.register(phone="(11) 1234")
    assert response.status_code == 422
    assert error_code(response) == "TELEFONE_INVALIDO"


# --- Login e máquina ---------------------------------------------------------------------

def test_login_on_bound_machine_returns_license_and_server_time(api: Api) -> None:
    account, _ = api.register()
    response: Response = api.login(account)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["licenca"]["plano"] == "TESTE" and body["licenca"]["dias_restantes"] == 7
    assert abs(datetime.fromisoformat(body["servidor_agora"]) - datetime.now(UTC)) < timedelta(minutes=1)
    status: Response = api.status(account)
    assert status.status_code == 200 and status.json()["licenca"]["status"] == "ATIVA"


def test_login_on_other_machine_is_refused_without_tokens(api: Api, db: Session) -> None:
    account, _ = api.register()
    response: Response = api.login(account, machine=random_machine())
    assert response.status_code == 403
    assert error_code(response) == "MAQUINA_DIFERENTE"
    assert "access_token" not in response.text
    api.login(account)
    status: Response = api.status(account, machine=random_machine())
    assert status.status_code == 403 and error_code(status) == "MAQUINA_DIFERENTE"


def test_login_without_machine_is_refused_for_common_user(api: Api) -> None:
    account, _ = api.register()
    response: Response = api.login(account, machine=None)
    assert response.status_code == 422 and error_code(response) == "ID_MAQUINA_INVALIDO"


def test_wrong_password_stays_generic(api: Api) -> None:
    account, _ = api.register()
    account.password += "x"
    response: Response = api.login(account)
    assert response.status_code == 401 and error_code(response) == "INVALID_CREDENTIALS"


# --- Expiração ---------------------------------------------------------------------------

def test_expiration_is_persisted_and_refused_on_login_and_status(api: Api) -> None:
    account, _ = api.register()
    api.login(account)
    api.set_expiration(account, datetime.now(UTC) - timedelta(minutes=1))
    status: Response = api.status(account)
    assert status.status_code == 403 and error_code(status) == "LICENCA_EXPIRADA"
    assert status.json()["licenca"]["status"] == "EXPIRADA"
    assert api.license_of(account).status == LicenseState.EXPIRADA
    login: Response = api.login(account)
    assert login.status_code == 403 and error_code(login) == "LICENCA_EXPIRADA"
    assert "access_token" not in login.text


# --- Chaves -------------------------------------------------------------------------------

def test_key_over_valid_trial_counts_from_now_discarding_trial_days(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    trial_end: datetime = api.license_of(account).expires_at
    key: str = new_key(api, admin, "MENSAL")
    before: datetime = datetime.now(UTC)
    response: Response = api.activate(account, key.lower())
    assert response.status_code == 200, response.text
    assert response.json()["plano_ativado"] == "MENSAL"
    license: License = api.license_of(account)
    assert license.plan == LicensePlanCode.MENSAL and license.status == LicenseState.ATIVA
    assert add_calendar_months(before, 1) <= license.expires_at <= add_calendar_months(datetime.now(UTC), 1)
    assert license.expires_at < add_calendar_months(trial_end, 1)
    stored: ActivationKey = api.session.scalars(select(ActivationKey).where(ActivationKey.license_id == license.id)).one()
    assert stored.status == ActivationKeyStatus.USADA and stored.used_at is not None
    assert key not in (stored.key_hash, stored.key_suffix)
    # O digest é HMAC com o pepper: sem o segredo, a chave não pode ser testada contra o banco.
    assert stored.key_hash != sha256(key.encode()).hexdigest()
    assert stored.key_hash == hmac.new(os.environ["ACTIVATION_KEY_SECRET"].encode(), key.encode(), sha256).hexdigest()


def test_key_over_valid_trial_using_password_counts_from_now(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    key: str = new_key(api, admin, "ANUAL")
    before: datetime = datetime.now(UTC)
    response: Response = api.activate(account, key, with_password=True)
    assert response.status_code == 200, response.text
    license: License = api.license_of(account)
    assert add_calendar_months(before, 12) <= license.expires_at <= add_calendar_months(datetime.now(UTC), 12)


def test_valid_key_renews_valid_paid_license_from_current_expiration(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    assert api.activate(account, new_key(api, admin, "MENSAL")).status_code == 200
    previous: datetime = api.license_of(account).expires_at
    response: Response = api.activate(account, new_key(api, admin, "SEMESTRAL"), with_password=True)
    assert response.status_code == 200, response.text
    license: License = api.license_of(account)
    assert license.plan == LicensePlanCode.SEMESTRAL and license.status == LicenseState.ATIVA
    assert license.expires_at == add_calendar_months(previous, 6)


def test_key_on_expired_license_counts_from_now_using_password(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.set_expiration(account, datetime.now(UTC) - timedelta(days=30))
    assert error_code(api.login(account)) == "LICENCA_EXPIRADA"
    key: str = new_key(api, admin, "SEMESTRAL")
    before: datetime = datetime.now(UTC)
    response: Response = api.activate(account, key, with_password=True)
    assert response.status_code == 200, response.text
    license: License = api.license_of(account)
    assert add_calendar_months(before, 6) <= license.expires_at <= add_calendar_months(datetime.now(UTC), 6)
    assert api.login(account).status_code == 200


def test_lifetime_key_clears_expiration_and_protects_later_keys(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    response: Response = api.activate(account, new_key(api, admin, "VITALICIO"))
    assert response.status_code == 200
    licenca = response.json()["licenca"]
    assert licenca["vitalicia"] is True and licenca["data_expiracao"] is None and licenca["dias_restantes"] is None
    monthly: str = new_key(api, admin, "MENSAL")
    refused: Response = api.activate(account, monthly)
    assert refused.status_code == 409 and error_code(refused) == "LICENCA_JA_VITALICIA"
    listed = api.request("GET", "/admin/chaves?status=DISPONIVEL", token=admin.token).json()["itens"]
    assert any(item["chave_mascarada"].endswith(monthly[-4:]) for item in listed)


def test_nonexistent_used_and_cancelled_keys_are_invalid(api: Api, admin: Account) -> None:
    first, _ = api.register()
    second, _ = api.register()
    api.login(first)
    api.login(second)
    for bad in ("ABCD-EFGH-JKMN-PQRS", "nao-e-chave", ""):
        response: Response = api.activate(first, bad)
        assert response.status_code == 422 and error_code(response) == "CHAVE_INVALIDA", bad
    used: str = new_key(api, admin, "ANUAL")
    assert api.activate(first, used).status_code == 200
    reused: Response = api.activate(second, used)
    assert reused.status_code == 422 and error_code(reused) == "CHAVE_INVALIDA"
    cancelled: str = new_key(api, admin, "ANUAL")
    key_id: str = next(item["id"] for item in api.request(
        "GET", "/admin/chaves?status=DISPONIVEL&limite=200", token=admin.token).json()["itens"]
        if item["chave_mascarada"].endswith(cancelled[-4:]))
    assert api.request("POST", f"/admin/chaves/{key_id}/cancelar", token=admin.token).json()["status"] == "CANCELADA"
    refused: Response = api.activate(second, cancelled)
    assert refused.status_code == 422 and error_code(refused) == "CHAVE_INVALIDA"
    again: Response = api.request("POST", f"/admin/chaves/{key_id}/cancelar", token=admin.token)
    assert again.status_code == 409 and error_code(again) == "CHAVE_INVALIDA"


def test_key_activation_checks_machine(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    response: Response = api.activate(account, new_key(api, admin, "MENSAL"), machine=random_machine())
    assert response.status_code == 403 and error_code(response) == "MAQUINA_DIFERENTE"


# --- Bloqueio, reset e administração ------------------------------------------------------

def test_block_and_unblock(api: Api, admin: Account) -> None:
    account, _ = api.register()
    api.login(account)
    license_id: UUID = api.license_of(account).id
    blocked: Response = api.request("POST", f"/admin/licencas/{license_id}/bloquear", token=admin.token)
    assert blocked.status_code == 200 and blocked.json()["status"] == "BLOQUEADA"
    for response in (api.status(account), api.login(account)):
        assert response.status_code == 403 and error_code(response) == "LICENCA_BLOQUEADA"
    key_refused: Response = api.activate(account, new_key(api, admin, "MENSAL"), with_password=True)
    assert error_code(key_refused) == "LICENCA_BLOQUEADA"
    unblocked: Response = api.request("POST", f"/admin/licencas/{license_id}/desbloquear", token=admin.token)
    assert unblocked.json()["status"] == "ATIVA"
    assert api.login(account).status_code == 200


def test_reset_machine_rebinds_and_enforces_limit(api: Api, admin: Account, db: Session) -> None:
    account, _ = api.register()
    api.login(account)
    license_id: UUID = api.license_of(account).id
    path: str = f"/admin/licencas/{license_id}/resetar-maquina"
    for count in range(1, 4):
        response: Response = api.request("POST", path, token=admin.token, json={"forcar": False})
        assert response.status_code == 200, response.text
        assert response.json()["id_maquina"] is None and response.json()["contador_resets"] == count
        old_machine: str = account.machine
        account.machine = random_machine()
        assert api.login(account).status_code == 200
        assert error_code(api.login(account, machine=old_machine)) == "MAQUINA_DIFERENTE"
    limited: Response = api.request("POST", path, token=admin.token)
    assert limited.status_code == 409 and error_code(limited) == "LIMITE_RESETS"
    forced: Response = api.request("POST", path, token=admin.token, json={"forcar": True})
    assert forced.status_code == 200 and forced.json()["contador_resets"] == 4
    history = db.scalars(select(LicenseReset).where(LicenseReset.license_id == license_id)
                         .order_by(LicenseReset.created_at)).all()
    assert len(history) == 4 and [item.forced for item in history] == [False, False, False, True]
    assert history[0].previous_machine_id is not None


def test_machine_cannot_hold_active_licenses_of_two_accounts(api: Api, admin: Account) -> None:
    first, _ = api.register()
    second, _ = api.register()
    license_id: UUID = api.license_of(second).id
    api.request("POST", f"/admin/licencas/{license_id}/resetar-maquina", token=admin.token)
    response: Response = api.login(second, machine=first.machine)
    assert response.status_code == 409 and error_code(response) == "MAQUINA_EM_USO"


def test_admin_list_filters_search_and_manual_change(api: Api, admin: Account) -> None:
    account, _ = api.register()
    digits: str = "".join(ch for ch in account.phone if ch.isdigit())
    found = api.request("GET", f"/admin/licencas?busca={digits[-6:]}&plano=TESTE&status=ATIVA",
                        token=admin.token).json()
    assert found["total"] == 1 and found["itens"][0]["usuario"]["email"] == account.email
    license_id: str = found["itens"][0]["id"]
    expires: datetime = datetime(2030, 5, 1, tzinfo=UTC)
    changed: Response = api.request("PATCH", f"/admin/licencas/{license_id}", token=admin.token,
                                    json={"plano": "ANUAL", "data_expiracao": expires.isoformat()})
    assert changed.status_code == 200 and changed.json()["plano"] == "ANUAL"
    assert datetime.fromisoformat(changed.json()["data_expiracao"]) == expires
    lifetime = api.request("PATCH", f"/admin/licencas/{license_id}", token=admin.token, json={"plano": "VITALICIO"})
    assert lifetime.json()["data_expiracao"] is None
    invalid = api.request("PATCH", f"/admin/licencas/{license_id}", token=admin.token,
                          json={"plano": "VITALICIO", "data_expiracao": expires.isoformat()})
    assert invalid.status_code == 422 and error_code(invalid) == "ALTERACAO_INVALIDA"
    past = api.request("PATCH", f"/admin/licencas/{license_id}", token=admin.token,
                       json={"plano": "MENSAL", "data_expiracao": "2020-01-01T00:00:00Z"})
    assert past.json()["status"] == "EXPIRADA"
    assert api.request("GET", f"/admin/licencas?busca={uuid4().hex}", token=admin.token).json()["total"] == 0
    assert api.request("POST", f"/admin/licencas/{uuid4()}/bloquear", token=admin.token).status_code == 404


def test_admin_routes_denied_for_common_user(api: Api) -> None:
    account, _ = api.register()
    api.login(account)
    for method, path, body in (
        ("GET", "/admin/licencas", None), ("GET", "/admin/chaves", None),
        ("POST", "/admin/chaves", {"plano": "VITALICIO", "nome_cliente": "x", "contato_cliente": "y"}),
        ("POST", f"/admin/licencas/{uuid4()}/resetar-maquina", {"forcar": True}),
        ("DELETE", f"/admin/licencas/{uuid4()}", None), ("DELETE", f"/admin/chaves/{uuid4()}", None),
    ):
        response: Response = api.request(method, path, token=account.token, json=body)
        assert response.status_code == 403, path
        assert error_code(response) == "ACESSO_NEGADO"


def test_admin_has_lifetime_license_without_machine_lock(api: Api, admin: Account, db: Session) -> None:
    license: License = db.scalars(select(License).join(User).where(User.email == admin.email)).one()
    assert license.plan == LicensePlanCode.VITALICIO and license.machine_id is None
    assert db.scalar(select(User.role).where(User.email == admin.email)) == UserRole.ADMIN
    for machine in (random_machine(), random_machine()):
        assert api.status(admin, machine=machine).status_code == 200
    assert api.license_of(admin).machine_id is None
    settle(db)
    again = seed_admin(db, email=admin.email, password=admin.password, name="Outro nome")
    assert not again.created and not again.password_updated and not again.license_created


def test_seed_admin_refuses_to_promote_account_registered_by_someone_else(api: Api, db: Session) -> None:
    """Quem cadastra o ADMIN_EMAIL antes do seed não pode virar admin com a própria senha."""
    attacker, _ = api.register()
    refresh_token: str = api.login(attacker).json()["refresh_token"]
    admin_password: str = secrets.token_urlsafe(12) + "a1"
    for flags in ({}, {"promote_existing": True}, {"reset_password": True}):
        settle(db)
        with pytest.raises(PromotionRefused):
            seed_admin(db, email=attacker.email, password=admin_password, name="x", **flags)
        settle(db)
        assert db.scalar(select(User.role).where(User.email == attacker.email)) == UserRole.USER
    settle(db)
    result = seed_admin(db, email=attacker.email, password=admin_password, name="x",
                        promote_existing=True, reset_password=True)
    assert result.promoted and result.password_updated and result.sessions_revoked == 1
    assert api.license_of(attacker).plan == LicensePlanCode.VITALICIO
    assert api.login(attacker, machine=None).status_code == 401
    attacker.password = admin_password
    assert api.login(attacker, machine=None).status_code == 200
    stale: Response = api.request("POST", "/auth/refresh", json={"refresh_token": refresh_token})
    assert stale.status_code == 401


def test_backfill_creates_missing_licenses(api: Api, db: Session) -> None:
    settle(db)
    with db.begin():
        legacy: User = User(name="Antigo", email=f"{uuid4().hex}@example.com", password_hash="x", cpf=None)
        db.add(legacy)
    simulated = backfill_licenses(db, apply=False)
    assert legacy.email in [item.email for item in simulated]
    assert db.scalar(select(License.id).where(License.user_id == legacy.id)) is None
    settle(db)
    applied = backfill_licenses(db, apply=True)
    assert any(item.email == legacy.email and item.plan == LicensePlanCode.TESTE for item in applied)
    assert db.scalar(select(License.plan).where(License.user_id == legacy.id)) == LicensePlanCode.TESTE
    settle(db)
    assert legacy.email not in [item.email for item in backfill_licenses(db, apply=False)]


# --- Concorrência (dados reais, apagados ao final) ------------------------------------------

@pytest.fixture
def committing(environment: None) -> Generator[list[str], None, None]:
    url = get_engine().url
    if "test" not in (url.database or ""):
        pytest.skip("testes de concorrência só rodam em banco cujo nome contém 'test'")
    emails: list[str] = []
    yield emails
    with Session(get_engine()) as session, session.begin():
        ids = select(User.id).where(User.email.in_(emails)).scalar_subquery()
        session.execute(delete(ActivationKey).where(ActivationKey.created_by.in_(ids)))
        session.execute(delete(TrialUsage).where(TrialUsage.user_id.in_(ids)))
        session.execute(delete(User).where(User.email.in_(emails)))


def fresh_user(emails: list[str], machine: str | None = None) -> UserCreate:
    email: str = f"race-{uuid4().hex}@example.com"
    emails.append(email)
    return UserCreate(name="Corrida", email=email, password=secrets.token_urlsafe(12) + "a1",
                      phone="".join(ch for ch in random_phone() if ch.isdigit()), machine_id=machine or uuid4().hex)


def run_concurrently(*tasks: Any) -> list[Any]:
    barrier = threading.Barrier(len(tasks))
    results: list[Any] = [None] * len(tasks)

    def worker(index: int, task: Any) -> None:
        barrier.wait()
        try:
            results[index] = task()
        except Exception as exc:  # noqa: BLE001 - o teste inspeciona o tipo do erro
            results[index] = exc

    threads = [threading.Thread(target=worker, args=(index, task)) for index, task in enumerate(tasks)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results


def test_same_key_redeemed_concurrently_only_once(committing: list[str]) -> None:
    users = []
    for _ in range(2):
        data = fresh_user(committing)
        with Session(get_engine(), expire_on_commit=False) as session:
            users.append((register_user(data, session).user.id, data.machine_id))
    with Session(get_engine(), expire_on_commit=False) as session:
        key: str = admin_service.generate_key(session, admin_id=users[0][0], data=GerarChaveRequest(
            plano=LicensePlanCode.ANUAL, nome_cliente="Corrida", contato_cliente="corrida")).chave

    def redeem(user_id: UUID, machine: str) -> Any:
        with Session(get_engine(), expire_on_commit=False) as session:
            return redeem_key(session, user_id=user_id, is_admin=False, raw_key=key, machine_id=machine)

    results = run_concurrently(*(lambda u=u, m=m: redeem(u, m) for u, m in users))
    assert sum(not isinstance(item, Exception) for item in results) == 1
    assert sum(isinstance(item, InvalidActivationKey) for item in results) == 1


def test_concurrent_trials_on_same_machine_only_one_succeeds(committing: list[str]) -> None:
    machine: str = uuid4().hex
    attempts = [fresh_user(committing, machine) for _ in range(3)]

    def register(data: UserCreate) -> Any:
        with Session(get_engine(), expire_on_commit=False) as session:
            return register_user(data, session)

    results = run_concurrently(*(lambda d=d: register(d) for d in attempts))
    assert sum(not isinstance(item, Exception) for item in results) == 1
    assert sum(isinstance(item, TrialAlreadyUsed) for item in results) == 2


# --- Rate limit por conta e por e-mail ------------------------------------------------------

@pytest.fixture
def account_limits(monkeypatch: pytest.MonkeyPatch, environment: None) -> None:
    """Limite por IP alto para isolar os limites por conta e por e-mail."""
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_REGISTER_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_ACCOUNT_REQUESTS", "3")
    monkeypatch.setenv("RATE_LIMIT_REGISTER_EMAIL_REQUESTS", "2")


def test_password_failures_are_limited_per_account_across_routes(account_limits: None, api: Api) -> None:
    account, _ = api.register()
    real_password: str = account.password
    account.password = "senha-errada-1"
    assert api.login(account).status_code == 401
    assert api.activate(account, "ABCD-EFGH-JKMN-PQRS", with_password=True).status_code == 401
    assert api.login(account).status_code == 401
    account.password = real_password
    blocked: Response = api.login(account)
    assert blocked.status_code == 429 and error_code(blocked) == "MUITAS_TENTATIVAS"
    assert error_code(api.activate(account, "ABCD-EFGH-JKMN-PQRS", with_password=True)) == "MUITAS_TENTATIVAS"
    other, _ = api.register()
    assert api.login(other).status_code == 200


def test_unknown_email_is_limited_like_existing_one(account_limits: None, api: Api) -> None:
    ghost = Account(email=f"{uuid4().hex}@example.com", password="qualquer-1", phone="", machine=random_machine())
    assert [api.login(ghost).status_code for _ in range(4)] == [401, 401, 401, 429]


def test_registration_is_limited_per_email(account_limits: None, api: Api) -> None:
    email: str = f"{uuid4().hex}@example.com"

    def attempt() -> Response:
        return api.request("POST", "/auth/register", json={
            "nome": "Cliente", "telefone": random_phone(), "email": email.upper(),
            "senha": secrets.token_urlsafe(12) + "a1", "id_maquina": random_machine()})

    assert attempt().status_code == 201
    assert error_code(attempt()) == "EMAIL_ALREADY_EXISTS"
    blocked: Response = attempt()
    assert blocked.status_code == 429 and error_code(blocked) == "MUITAS_TENTATIVAS"


def test_invalid_keys_in_registration_count_in_the_account_limit(account_limits: None, api: Api,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_REGISTER_EMAIL_REQUESTS", "100")
    email: str = f"{uuid4().hex}@example.com"

    def attempt(address: str, key: str) -> Response:
        return api.request("POST", "/auth/register", json={
            "nome": "Cliente", "telefone": random_phone(), "email": address,
            "senha": secrets.token_urlsafe(12) + "a1", "id_maquina": random_machine(),
            "chave_ativacao": key})

    assert [error_code(attempt(email, "ABCD-EFGH-JKMN-PQRS")) for _ in range(3)] == ["CHAVE_INVALIDA"] * 3
    blocked: Response = attempt(email, "ABCD-EFGH-JKMN-PQRS")
    assert blocked.status_code == 429 and error_code(blocked) == "MUITAS_TENTATIVAS"
    assert "retry-after" in blocked.headers
    # O limite é por conta: outro e-mail não é afetado.
    assert attempt(f"{uuid4().hex}@example.com", "ABCD-EFGH-JKMN-PQRS").status_code == 422


@pytest.fixture
def session_limits(monkeypatch: pytest.MonkeyPatch, environment: None) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_REGISTER_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_SESSION_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "1000")


def test_status_is_limited_per_user_and_ip(session_limits: None, api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    first, _ = api.register()
    second, _ = api.register()
    api.login(first)
    api.login(second)
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "2")
    assert [api.status(first).status_code for _ in range(2)] == [200, 200]
    blocked: Response = api.status(first)
    assert blocked.status_code == 429 and error_code(blocked) == "MUITAS_TENTATIVAS"
    assert int(blocked.headers["retry-after"]) >= 1
    assert api.status(second).status_code == 200      # outro usuário, mesmo IP
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "1000")
    monkeypatch.setenv("RATE_LIMIT_SESSION_REQUESTS", "3")
    api.status(second)                                # o IP já contou 5 chamadas à rota: ela recusa
    assert api.status(second).status_code == 429


def test_refresh_limit_does_not_consume_the_token(session_limits: None, api: Api,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "2")
    for _ in range(2):
        response: Response = refresh(api, token, account.machine)
        assert response.status_code == 200, response.text
        token = response.json()["refresh_token"]
    blocked: Response = refresh(api, token, account.machine)
    assert blocked.status_code == 429 and error_code(blocked) == "MUITAS_TENTATIVAS"
    assert "access_token" not in blocked.text
    monkeypatch.setenv("RATE_LIMIT_USER_REQUESTS", "1000")
    assert refresh(api, token, account.machine).status_code == 200      # o token ainda valia


def test_refresh_and_logout_are_limited_per_ip(session_limits: None, api: Api,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    monkeypatch.setenv("RATE_LIMIT_SESSION_REQUESTS", "2")
    for _ in range(2):
        assert api.request("POST", "/auth/logout", json={"refresh_token": token}).status_code == 200
    assert api.request("POST", "/auth/logout", json={"refresh_token": token}).status_code == 429
    garbage: dict[str, str] = {"refresh_token": "nao-e-um-token"}
    assert refresh(api, "nao-e-um-token", None).status_code == 401
    assert refresh(api, "nao-e-um-token", None).status_code == 401
    assert api.request("POST", "/auth/refresh", json=garbage).status_code == 429


def test_normal_session_use_is_not_limited_by_default(session_limits: None, api: Api,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RATE_LIMIT_SESSION_REQUESTS", "RATE_LIMIT_USER_REQUESTS"):
        monkeypatch.delenv(name)
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    for _ in range(10):      # app aberto várias vezes, com renovação de sessão no meio
        assert api.status(account).status_code == 200
    for _ in range(5):
        response: Response = refresh(api, token, account.machine)
        assert response.status_code == 200
        token = response.json()["refresh_token"]


# --- Sessões: sessão única, refresh com licença e máquina, revogação -------------------------

def refresh(api: Api, refresh_token: str, machine: str | None) -> Response:
    body: dict[str, str] = {"refresh_token": refresh_token}
    if machine is not None:
        body["id_maquina"] = machine
    return api.request("POST", "/auth/refresh", json=body)


def test_new_login_ends_previous_session(api: Api) -> None:
    account, _ = api.register()
    first: str = api.login(account).json()["refresh_token"]
    second: str = api.login(account).json()["refresh_token"]
    assert refresh(api, first, account.machine).status_code == 401
    renewed: Response = refresh(api, second, account.machine)
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["licenca"]["plano"] == "TESTE"


def test_refresh_requires_login_machine(api: Api) -> None:
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    for machine in (None, random_machine()):
        response: Response = refresh(api, token, machine)
        assert response.status_code == 403 and error_code(response) == "MAQUINA_DIFERENTE"
    # A recusa não consome o token.
    assert refresh(api, token, account.machine).status_code == 200


def test_refresh_revalidates_expiration(api: Api) -> None:
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    api.set_expiration(account, datetime.now(UTC) - timedelta(seconds=1))
    response: Response = refresh(api, token, account.machine)
    assert response.status_code == 403 and error_code(response) == "LICENCA_EXPIRADA"
    assert "access_token" not in response.text
    assert api.license_of(account).status == LicenseState.EXPIRADA


@pytest.mark.parametrize("action", ["bloquear", "resetar-maquina"])
def test_block_and_reset_revoke_sessions(api: Api, admin: Account, action: str) -> None:
    account, _ = api.register()
    token: str = api.login(account).json()["refresh_token"]
    license_id: UUID = api.license_of(account).id
    assert api.request("POST", f"/admin/licencas/{license_id}/{action}", token=admin.token).status_code == 200
    response: Response = refresh(api, token, account.machine)
    assert response.status_code == 401 and error_code(response) == "INVALID_REFRESH_TOKEN"


# --- Deploy em banco populado ---------------------------------------------------------------

def test_backfill_verification_flags_accounts_without_license(api: Api, db: Session,
                                                              monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    """Contas antigas sem licença não fazem login; --verificar acusa até o backfill rodar."""
    import scripts.backfill_licenses as backfill_module

    settle(db)
    password: str = secrets.token_urlsafe(12) + "a1"
    with db.begin():
        legacy: User = User(name="Antigo", email=f"{uuid4().hex}@example.com",
                            password_hash=hash_password(password), cpf=None)
        db.add(legacy)
    old = Account(email=legacy.email, password=password, phone="", machine=random_machine())
    refused: Response = api.login(old)
    assert refused.status_code == 404 and error_code(refused) == "LICENCA_NAO_ENCONTRADA"

    class BoundSession:
        """main() abre a própria sessão; aqui ela é a sessão revertida do teste."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> Session:
            settle(db)
            return db

        def __exit__(self, *exc: object) -> None:
            settle(db)

    monkeypatch.setattr(backfill_module, "Session", BoundSession)
    assert backfill_module.main(["--verificar"]) == backfill_module.PENDING_EXIT_CODE
    assert legacy.email in capsys.readouterr().out
    assert db.scalar(select(License.id).where(License.user_id == legacy.id)) is None
    assert backfill_module.main(["--aplicar"]) == 0
    assert backfill_module.main(["--verificar"]) == 0
    assert "OK" in capsys.readouterr().out
    assert api.login(old).status_code == 200


def test_backfilled_trial_locks_machine_on_first_binding(api: Api, db: Session) -> None:
    """Conta antiga com TESTE do backfill: a máquina vinculada não recebe outro teste."""
    settle(db)
    password: str = secrets.token_urlsafe(12) + "a1"
    with db.begin():
        legacy: User = User(name="Antigo", email=f"{uuid4().hex}@example.com",
                            password_hash=hash_password(password), cpf=None)
        db.add(legacy)
    backfill_licenses(db, apply=True)
    old = Account(email=legacy.email, password=password, phone="", machine=random_machine())
    assert api.login(old).status_code == 200
    trial: TrialUsage = db.scalars(select(TrialUsage).where(TrialUsage.machine_id == old.machine.lower())).one()
    assert trial.phone is None and trial.user_id == legacy.id
    _, response = api.register(machine=old.machine)
    assert response.status_code == 409 and error_code(response) == "TESTE_JA_UTILIZADO"


def test_trial_rebound_after_reset_also_locks_new_machine(api: Api, admin: Account, db: Session) -> None:
    account, _ = api.register()
    api.login(account)
    api.request("POST", f"/admin/licencas/{api.license_of(account).id}/resetar-maquina", token=admin.token)
    account.machine = random_machine()
    assert api.login(account).status_code == 200
    _, response = api.register(machine=account.machine)
    assert error_code(response) == "TESTE_JA_UTILIZADO"


def test_paid_license_binding_does_not_record_trial(api: Api, admin: Account, db: Session) -> None:
    account, _ = api.register()
    api.login(account)
    api.activate(account, new_key(api, admin, "ANUAL"))
    api.request("POST", f"/admin/licencas/{api.license_of(account).id}/resetar-maquina", token=admin.token)
    account.machine = random_machine()
    assert api.login(account).status_code == 200
    settle(db)
    assert db.scalar(select(TrialUsage.id).where(TrialUsage.machine_id == account.machine.lower())) is None


# --- Migration: downgrade protegido ---------------------------------------------------------

def load_migration() -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0003_licenses.py"
    spec = importlib.util.spec_from_file_location("migration_0003_licenses", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_downgrade_refused_when_license_data_exists(api: Api, db: Session) -> None:
    migration = load_migration()
    api.register()
    settle(db)
    connection = db.connection()
    with pytest.raises(migration.DowngradeRefused) as refused:
        migration.ensure_downgrade_allowed(connection, None)
    assert "licenses=1" in str(refused.value) and "pg_dump" in str(refused.value)
    with pytest.raises(migration.DowngradeRefused):
        migration.ensure_downgrade_allowed(connection, "sim")
    counts = migration.ensure_downgrade_allowed(connection, migration.DOWNGRADE_CONFIRMATION_VALUE)
    assert counts["licenses"] == 1 and counts["trial_usages"] == 1


def test_downgrade_allowed_on_empty_license_tables(db: Session) -> None:
    migration = load_migration()
    assert set(migration.ensure_downgrade_allowed(db.connection(), None).values()) == {0}


# --- Ordem das validações na ativação (sem oráculo de chave) ---------------------------------

def test_license_state_errors_do_not_reveal_whether_key_is_valid(api: Api, admin: Account) -> None:
    valid_key: str = new_key(api, admin, "MENSAL")
    unknown_key: str = "ABCD-EFGH-JKMN-PQRS"

    blocked, _ = api.register()
    api.login(blocked)
    api.request("POST", f"/admin/licencas/{api.license_of(blocked).id}/bloquear", token=admin.token)
    other_machine, _ = api.register()
    api.login(other_machine)
    lifetime, _ = api.register()
    api.login(lifetime)
    assert api.activate(lifetime, new_key(api, admin, "VITALICIO")).status_code == 200

    cases = (
        (lambda key: api.activate(blocked, key, with_password=True), "LICENCA_BLOQUEADA"),
        (lambda key: api.activate(other_machine, key, machine=random_machine()), "MAQUINA_DIFERENTE"),
        (lambda key: api.activate(lifetime, key), "LICENCA_JA_VITALICIA"),
    )
    for attempt, code in cases:
        with_valid: Response = attempt(valid_key)
        with_unknown: Response = attempt(unknown_key)
        assert (with_valid.status_code, with_valid.json()) == (with_unknown.status_code, with_unknown.json()), code
        assert error_code(with_valid) == code
    # Nenhuma das tentativas consumiu a chave válida.
    available = api.request("GET", "/admin/chaves?status=DISPONIVEL&limite=200", token=admin.token).json()["itens"]
    assert any(item["chave_mascarada"].endswith(valid_key[-4:]) for item in available)


def test_key_operations_fail_closed_without_pepper(api: Api, admin: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    key: str = new_key(api, admin, "MENSAL")
    account, _ = api.register()
    api.login(account)
    monkeypatch.delenv("ACTIVATION_KEY_SECRET")
    for response in (api.activate(account, key),
                     api.request("POST", "/admin/chaves", token=admin.token, json={
                         "plano": "MENSAL", "nome_cliente": "x", "contato_cliente": "y"})):
        assert response.status_code == 503 and error_code(response) == "LICENCA_INDISPONIVEL"
        assert "ACTIVATION_KEY_SECRET" not in response.text
    # Com outro pepper, a mesma chave deixa de corresponder.
    monkeypatch.setenv("ACTIVATION_KEY_SECRET", secrets.token_hex(32))
    assert error_code(api.activate(account, key)) == "CHAVE_INVALIDA"


def test_reset_history_survives_account_deletion(api: Api, admin: Account, db: Session) -> None:
    account, _ = api.register()
    api.login(account)
    license_id: UUID = api.license_of(account).id
    assert api.request("POST", f"/admin/licencas/{license_id}/resetar-maquina", token=admin.token).status_code == 200
    settle(db)
    with db.begin():
        user_id = select(User.id).where(User.email == account.email).scalar_subquery()
        db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
        db.execute(delete(User).where(User.email == account.email))
    db.expire_all()
    history: LicenseReset = db.scalars(select(LicenseReset).where(LicenseReset.user_email == account.email)).one()
    assert history.license_id is None
    assert history.previous_machine_id == account.machine.lower()
    assert history.performed_by == db.scalar(select(User.id).where(User.email == admin.email))


def test_key_customer_details_are_listed_searched_and_shown_on_license(
    api: Api, admin: Account, db: Session,
) -> None:
    created: Response = api.request("POST", "/admin/chaves", token=admin.token, json={
        "plano": "MENSAL", "nome_cliente": "Cliente Detalhes", "contato_cliente": "(11) 97777-6666",
        "email_cliente": "Detalhes@Example.com", "indicacao": " Parceiro Omega ", "observacao": "pago em dinheiro"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["email_cliente"], body["indicacao"], body["observacao"]) == (
        "detalhes@example.com", "Parceiro Omega", "pago em dinheiro")
    for term in ("omega", "detalhes@example", "em dinheiro"):
        found = api.request("GET", f"/admin/chaves?busca={term}", token=admin.token).json()["itens"]
        assert body["id"] in [item["id"] for item in found], term
    account, registered = api.register(key=body["chave"])
    assert registered.status_code == 201, registered.text
    listed = api.request("GET", "/admin/licencas?busca=pago em dinheiro", token=admin.token).json()["itens"]
    assert [item["usuario"]["email"] for item in listed] == [account.email]
    assert listed[0]["observacao"] == "pago em dinheiro" and listed[0]["usuario"]["indicacao"] == "Parceiro Omega"
    assert listed[0]["contato_cliente"] == "(11) 97777-6666"


def test_generate_key_without_new_fields_still_works(api: Api, admin: Account) -> None:
    assert new_key(api, admin, "MENSAL")


def test_admin_deletes_license_and_account_and_releases_trial_lock(api: Api, admin: Account, db: Session) -> None:
    account, _ = api.register()
    license_id: str = str(api.license_of(account).id)
    settle(db)
    assert api.request("DELETE", f"/admin/licencas/{license_id}", token=admin.token).status_code == 204
    db.expire_all()
    assert db.scalar(select(User.id).where(User.email == account.email)) is None
    assert db.scalar(select(License.id).where(License.id == license_id)) is None
    settle(db)
    assert api.login(account).status_code == 401
    # A trava do teste também é apagada: a mesma máquina e o mesmo telefone podem se cadastrar de novo.
    assert db.scalars(select(TrialUsage).where(TrialUsage.machine_id == account.machine.lower())).first() is None
    settle(db)
    _, again_registered = api.register(machine=account.machine, phone=account.phone)
    assert again_registered.status_code == 201, again_registered.text
    assert again_registered.json()["licenca"]["plano"] == "TESTE"
    again = api.request("DELETE", f"/admin/licencas/{license_id}", token=admin.token)
    assert again.status_code == 404


def test_admin_account_cannot_be_deleted(api: Api, admin: Account, db: Session) -> None:
    license_id: str = str(api.license_of(admin).id)
    settle(db)
    response: Response = api.request("DELETE", f"/admin/licencas/{license_id}", token=admin.token)
    assert response.status_code == 409 and error_code(response) == "CONTA_NAO_EXCLUIVEL"
    assert api.login(admin, machine=None).status_code == 200


def test_admin_deletes_available_and_used_keys(api: Api, admin: Account, db: Session) -> None:
    free: dict = api.request("POST", "/admin/chaves", token=admin.token, json={
        "plano": "MENSAL", "nome_cliente": "x", "contato_cliente": "y"}).json()
    assert api.request("DELETE", f"/admin/chaves/{free['id']}", token=admin.token).status_code == 204
    assert api.request("DELETE", f"/admin/chaves/{free['id']}", token=admin.token).status_code == 404
    assert api.request("POST", "/licencas/ativar-chave", json={"chave": free["chave"]}).status_code != 200
    used: dict = api.request("POST", "/admin/chaves", token=admin.token, json={
        "plano": "MENSAL", "nome_cliente": "x", "contato_cliente": "y"}).json()
    account, registered = api.register(key=used["chave"])
    assert registered.status_code == 201
    assert api.request("DELETE", f"/admin/chaves/{used['id']}", token=admin.token).status_code == 204
    assert api.login(account).status_code == 200
