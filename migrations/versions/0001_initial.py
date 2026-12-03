"""Initial schema for reminders, events, idempotency and JWT users."""
from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "users",
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("password_hash", sa.String(256), nullable=False),
    )
    op.create_table(
        "reminders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("type", sa.String(10), nullable=False),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("payee_name", sa.String(100)),
        sa.Column("notification_email", sa.String(254)),
        sa.Column("amount_minor", sa.BigInteger()),
        sa.Column("currency", sa.String(3), server_default="INR", nullable=False),
        sa.Column("day_of_month", sa.Integer(), nullable=False),
        sa.Column("remind_time", sa.String(5), nullable=False),
        sa.Column("advance_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("status", sa.String(10), server_default="ACTIVE", nullable=False),
        sa.Column("next_fire_at", sa.DateTime()),
        sa.Column("next_due_date", sa.Date()),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_reminders_user_id", "reminders", ["user_id"])
    op.create_index("ix_fire", "reminders", ["next_fire_at"], postgresql_where=sa.text("status = 'ACTIVE'"))
    op.create_table(
        "reminder_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("reminder_id", sa.Integer(), sa.ForeignKey("reminders.id"), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime()),
        sa.Column("queued", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("followup_due_at", sa.DateTime()),
        sa.Column("followup_queued", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("followup_sent_at", sa.DateTime()),
        sa.Column("sent_at", sa.DateTime()),
        sa.Column("paid_at", sa.DateTime()),
        sa.UniqueConstraint("reminder_id", "due_date", name="uq_reminder_cycle"),
    )
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("key", sa.String(100), nullable=False),
        sa.Column("reminder_id", sa.Integer(), nullable=False),
        sa.UniqueConstraint("user_id", "key", name="uq_idempotency_user_key"),
    )


def downgrade():
    op.drop_table("idempotency_keys")
    op.drop_table("reminder_events")
    op.drop_index("ix_fire", table_name="reminders")
    op.drop_index("ix_reminders_user_id", table_name="reminders")
    op.drop_table("reminders")
    op.drop_table("users")
