"""Issue #3582: per-issuer content-filter mode for external delegation tokens.

Adds the ``filter_mode`` column (two states: "off" / "enforce", default
"off") to ``external_issuers``, and performs the one-time explicit
transition: all active external proxy tokens are revoked so callers must
re-exchange after the operator configures each issuer. Legacy tokens carry
no ``filter_mode`` claim; ``validate_proxy_token`` fails closed on them
(401), so the revoke plus the validation gate together make the
default-off transition visible (401 wall) rather than silent.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261215_001_external_filter_mode"
down_revision = "20261203_001_external_issuers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if "external_issuers" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("external_issuers")}
        if "filter_mode" not in columns:
            op.add_column(
                "external_issuers",
                sa.Column(
                    "filter_mode",
                    sa.Text(),
                    nullable=False,
                    server_default="off",
                ),
            )

    # One-time explicit transition (Issue #3582 §3.5): revoke every active
    # external proxy token so the legacy -> filter_mode switch surfaces as
    # 401 + re-exchange, never as a silent behavior flip.
    if "proxy_token_jtis" in existing_tables:
        connection.execute(
            sa.text(
                "UPDATE proxy_token_jtis SET revoked_at = CURRENT_TIMESTAMP, "
                "revoke_reason = 'legacy_filter_mode_revoked' "
                "WHERE session_type = 'external' AND revoked_at IS NULL"
            )
        )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if "external_issuers" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("external_issuers")}
        if "filter_mode" in columns:
            op.drop_column("external_issuers", "filter_mode")
