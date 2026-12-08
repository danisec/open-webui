"""Merge the fork's custom migrations into the v0.14.0 chain.

Revision ID: c37a429be9d4
Revises: 3b7e1c9a5f20, b3c4d5e6f7a8
Create Date: 2026-12-08 00:00:00

The fork added two migrations on top of v0.12.0's head (b8f2c6d91a04):
c7d8e9f0a1b2 (terminal_upload) and b3c4d5e6f7a8 (api_usage). Upstream
continued from the same revision, so the graph has two heads and
`command.upgrade(cfg, 'head')` at startup would fail.

The custom chain is deliberately left where it is. Databases already
stamped b3c4d5e6f7a8 then still run every upstream migration between
b8f2c6d91a04 and 3b7e1c9a5f20 before reaching this merge point. Moving
the custom chain after 3b7e1c9a5f20 instead would make those databases
look up to date and silently skip the upstream migrations.

No schema change happens here.
"""

from collections.abc import Sequence

revision: str = 'c37a429be9d4'
down_revision: tuple[str, str] = ('3b7e1c9a5f20', 'b3c4d5e6f7a8')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
