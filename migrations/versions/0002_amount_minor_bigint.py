"""Store the full validated minor-unit amount range on Postgres."""
from alembic import op
import sqlalchemy as sa

revision = "0002_amount_minor_bigint"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("reminders") as batch:
        batch.alter_column("amount_minor", type_=sa.BigInteger(), existing_type=sa.Integer())


def downgrade():
    with op.batch_alter_table("reminders") as batch:
        batch.alter_column("amount_minor", type_=sa.Integer(), existing_type=sa.BigInteger())
