"""E-mail, indicação e observação do cliente nas chaves de ativação.

Revision ID: 0005_key_customer_details
Revises: 0004_user_referral

Somente adiciona colunas opcionais (NULL) em activation_keys.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_key_customer_details"
down_revision: str | Sequence[str] | None = "0004_user_referral"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("activation_keys", sa.Column("customer_email", sa.String(length=320), nullable=True))
    op.add_column("activation_keys", sa.Column("referral", sa.String(length=100), nullable=True))
    op.add_column("activation_keys", sa.Column("notes", sa.String(length=1000), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("activation_keys", "notes")
    op.drop_column("activation_keys", "referral")
    op.drop_column("activation_keys", "customer_email")
