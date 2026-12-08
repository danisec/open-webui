"""create api_usage table

Revision ID: b3c4d5e6f7a8
Revises: c7d8e9f0a1b2
Create Date: 2026-10-30

WHY A SEPARATE TABLE
Token usage from the OpenAI-compatible API (`/api/chat/completions`) was not
recorded anywhere. `chat_message` cannot hold it: it requires a `chat_id` that
points at a `chat` row, and an API client has no chat. Forcing one would mean
creating throwaway chats, which is exactly the pollution the automation
rework removed.

So this table records one row per completed upstream call, whether it came from
the chat UI or from an API key. That makes it the single place to answer "how
many tokens did this account use", which `chat_message` could never do on its
own: it only ever saw traffic that went through the chat middleware.
"""

from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = 'b3c4d5e6f7a8'
down_revision: Union[str, None] = 'c7d8e9f0a1b2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'api_usage',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('user_id', sa.Text(), nullable=False),
        # How the call arrived. 'chat' for the UI path, 'api' for an API key.
        sa.Column('source', sa.Text(), nullable=False, server_default='api'),
        # Model as the client asked for it, before any base-model rewrite.
        sa.Column('model_id', sa.Text(), nullable=True),
        # Provider actually called, so a rotator can be told apart from a model.
        sa.Column('provider', sa.Text(), nullable=True),
        sa.Column('endpoint', sa.Text(), nullable=True),
        sa.Column('input_tokens', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('output_tokens', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('cached_tokens', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('total_tokens', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('status', sa.Text(), nullable=False, server_default='ok'),
        sa.Column('error', sa.Text(), nullable=True),
        # Raw usage object as the provider sent it, for anything we do not model.
        sa.Column('usage', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('latency_ms', sa.Integer(), nullable=True),
    )
    # The Usage panel filters by user and time, so those two lead the index.
    op.create_index('ix_api_usage_user_created', 'api_usage', ['user_id', 'created_at'])
    op.create_index('ix_api_usage_created', 'api_usage', ['created_at'])
    op.create_index('ix_api_usage_source', 'api_usage', ['source'])

    # Backfill the history that only ever lived in chat_message.
    #
    # Without this the panel would appear to lose 125M tokens on deploy: the new
    # table starts empty while three years of chat usage sits in chat_message.
    # Only assistant rows that actually carry token data are copied, which is
    # what the old aggregation counted too, so the totals stay identical.
    #
    # Rows whose usage is the JSON literal `null` are skipped on purpose: they
    # have no tokens and would inflate the request count.
    conn = op.get_bind()
    # The backfill uses SQLite functions (randomblob, json_extract). Other
    # dialects start with an empty table rather than failing the upgrade.
    if conn.dialect.name != 'sqlite':
        return
    conn.execute(
        sa.text(
            """
            INSERT INTO api_usage (
                id, user_id, source, model_id, provider, endpoint,
                input_tokens, output_tokens, cached_tokens, total_tokens,
                status, error, usage, created_at, latency_ms
            )
            SELECT
                lower(hex(randomblob(16))),
                user_id,
                'chat',
                model_id,
                NULL,
                'chat',
                COALESCE(CAST(json_extract(usage, '$.input_tokens') AS INTEGER),
                         CAST(json_extract(usage, '$.prompt_tokens') AS INTEGER), 0),
                COALESCE(CAST(json_extract(usage, '$.output_tokens') AS INTEGER),
                         CAST(json_extract(usage, '$.completion_tokens') AS INTEGER), 0),
                COALESCE(CAST(json_extract(usage, '$.cached_tokens') AS INTEGER),
                         CAST(json_extract(usage, '$.cache_read_input_tokens') AS INTEGER),
                         CAST(json_extract(usage, '$.prompt_tokens_details.cached_tokens') AS INTEGER), 0),
                COALESCE(CAST(json_extract(usage, '$.total_tokens') AS INTEGER),
                         CAST(json_extract(usage, '$.input_tokens') AS INTEGER)
                           + CAST(json_extract(usage, '$.output_tokens') AS INTEGER), 0),
                'ok',
                NULL,
                usage,
                created_at,
                NULL
            FROM chat_message
            WHERE role = 'assistant'
              AND user_id IS NOT NULL
              AND json_extract(usage, '$.input_tokens') IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_index('ix_api_usage_source', table_name='api_usage')
    op.drop_index('ix_api_usage_created', table_name='api_usage')
    op.drop_index('ix_api_usage_user_created', table_name='api_usage')
    op.drop_table('api_usage')
