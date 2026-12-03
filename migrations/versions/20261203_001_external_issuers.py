"""External issuer policy storage for management UI/API.

Stores issuer configuration and identity mappings in the database,
enabling runtime management through admin API without file redeployment.

Issue #3500: Provide external issuer policy management UI/API.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261203_001_external_issuers"
down_revision = "20260926_002_daily_messages_user_lookup_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    # Create external_issuers table
    if "external_issuers" not in existing_tables:
        op.create_table(
            "external_issuers",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("issuer_id", sa.Text(), nullable=False),
            sa.Column("audience", sa.Text(), nullable=False),
            sa.Column("secret_hash", sa.Text(), nullable=False),
            sa.Column("allowed_providers", sa.Text(), nullable=True),
            sa.Column("allowed_models", sa.Text(), nullable=True),
            sa.Column("max_ttl_seconds", sa.Integer(), nullable=False, server_default="900"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "uq_external_issuers_issuer_id", "external_issuers", ["issuer_id"], unique=True
        )
        op.create_index("idx_external_issuers_enabled", "external_issuers", ["enabled"])

    # Create external_identity_mappings table
    if "external_identity_mappings" not in existing_tables:
        op.create_table(
            "external_identity_mappings",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("issuer_id", sa.Text(), nullable=False),
            sa.Column("external_org", sa.Text(), nullable=False),
            sa.Column("external_user", sa.Text(), nullable=False),
            sa.Column("external_login", sa.Text(), nullable=False),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "uq_external_identity_mappings",
            "external_identity_mappings",
            ["issuer_id", "external_org", "external_user", "external_login"],
            unique=True,
        )
        op.create_index(
            "idx_external_identity_mappings_issuer", "external_identity_mappings", ["issuer_id"]
        )
        op.create_index(
            "idx_external_identity_mappings_tenant_user",
            "external_identity_mappings",
            ["tenant_id", "user_id"],
        )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if "external_identity_mappings" in existing_tables:
        op.drop_index(
            "idx_external_identity_mappings_tenant_user", table_name="external_identity_mappings"
        )
        op.drop_index(
            "idx_external_identity_mappings_issuer", table_name="external_identity_mappings"
        )
        op.drop_index("uq_external_identity_mappings", table_name="external_identity_mappings")
        op.drop_table("external_identity_mappings")

    if "external_issuers" in existing_tables:
        op.drop_index("idx_external_issuers_enabled", table_name="external_issuers")
        op.drop_index("uq_external_issuers_issuer_id", table_name="external_issuers")
        op.drop_table("external_issuers")
