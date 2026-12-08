"""painel de atendimento: conversas, usuárias, auditoria e autor no outbox

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08

- conversations: estado de atendimento por contato (número).
- painel_users: quem pode entrar no painel.
- painel_audit: quem fez o quê no painel.
- outbox_messages.sent_by: e-mail de quem respondeu pelo painel.
- Backfill: uma conversa ENCERRADA e LIDA para cada número que já escreveu,
  para o histórico aparecer no painel sem inundar "Em andamento" nem as não lidas.
Só acrescenta tabelas/colunas: o código anterior continua funcionando (rollback).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, Sequence[str], None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'conversations',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('contact', sa.String(), nullable=False),
        sa.Column('display_name', sa.String(), nullable=True),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('last_inbound_at', sa.DateTime(), nullable=True),
        sa.Column('read_up_to_at', sa.DateTime(), nullable=True),
        sa.Column('opened_at', sa.DateTime(), nullable=False),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_conversations_contact'), ['contact'], unique=True)
        batch_op.create_index(batch_op.f('ix_conversations_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_conversations_status'), ['status'], unique=False)

    op.create_table(
        'painel_users',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('email', sa.String(), nullable=False),
        sa.Column('name', sa.String(), nullable=True),
        sa.Column('active', sa.Boolean(), server_default='1', nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('painel_users', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_painel_users_email'), ['email'], unique=True)
        batch_op.create_index(batch_op.f('ix_painel_users_id'), ['id'], unique=False)

    op.create_table(
        'painel_audit',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_email', sa.String(), nullable=False),
        sa.Column('action', sa.String(), nullable=False),
        sa.Column('conversation_id', sa.Integer(), nullable=True),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('painel_audit', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_painel_audit_id'), ['id'], unique=False)
        batch_op.create_index(batch_op.f('ix_painel_audit_user_email'), ['user_email'], unique=False)

    with op.batch_alter_table('outbox_messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('sent_by', sa.String(), nullable=True))

    # Backfill: quem já escreveu ganha uma conversa encerrada. O nome é o do
    # perfil na mensagem mais recente que trouxe nome.
    op.execute("""
        INSERT INTO conversations
            (contact, display_name, status, last_inbound_at, read_up_to_at, opened_at, closed_at, updated_at)
        SELECT
            m.sender,
            (SELECT n.sender_name FROM inbound_messages n
              WHERE n.sender = m.sender AND n.sender_name IS NOT NULL
              ORDER BY n.sent_at DESC, n.id DESC LIMIT 1),
            'closed',
            MAX(m.sent_at),
            MAX(m.sent_at),
            MIN(m.sent_at),
            MAX(m.sent_at),
            MAX(m.sent_at)
        FROM inbound_messages m
        GROUP BY m.sender
    """)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('outbox_messages', schema=None) as batch_op:
        batch_op.drop_column('sent_by')
    op.drop_table('painel_audit')
    op.drop_table('painel_users')
    op.drop_table('conversations')
