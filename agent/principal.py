"""
呼び出し主体（Principal）

v2 設計 §5.1「本人の権限で下流を呼ぶ」/ §9 判断 2 に対応。

stdio の MCP にはトークン認証が無いので、ローカルでは環境変数 `AGENT_PRINCIPAL`
で主体を与える。ロールは v2 では `agent` の 1 つだけ（ロール別の射影は P7）。
主体はツール呼び出しごとに監査ログへ渡す。

    AGENT_PRINCIPAL=alice            -> Principal(id="alice", role="agent")
    AGENT_PRINCIPAL=alice AGENT_ROLE=agent

未設定・不正な値ならサーバーは起動しない（主体の無い監査行を作らないため）。
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

# v2 はロール 1 つ。増やすときは L5 の射影（agent_<role>.duckdb）と一緒に増やす。
ALLOWED_ROLES = frozenset({"agent"})
DEFAULT_ROLE = "agent"

_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")


class PrincipalError(Exception):
    """主体が未設定・不正。起動時に失敗させる。"""


@dataclass(frozen=True)
class Principal:
    id: str
    role: str = DEFAULT_ROLE

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID_PATTERN.fullmatch(self.id):
            raise PrincipalError(
                f"主体 ID が不正です: {self.id!r}"
                "（英数字で始まり、英数字と . _ @ - のみ、64 文字以内）"
            )
        if self.role not in ALLOWED_ROLES:
            raise PrincipalError(
                f"ロール {self.role!r} は定義されていません。利用可能: {sorted(ALLOWED_ROLES)}"
            )

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "role": self.role}


def principal_from_env(env: Mapping[str, str] | None = None) -> Principal:
    """環境変数から主体を作る。未設定なら PrincipalError。"""
    source: Mapping[str, str] = os.environ if env is None else env
    pid = (source.get("AGENT_PRINCIPAL") or "").strip()
    if not pid:
        raise PrincipalError(
            "環境変数 AGENT_PRINCIPAL が未設定です。"
            "ツール呼び出しの主体を監査に残すため、主体 ID を設定してください。"
        )
    role = (source.get("AGENT_ROLE") or DEFAULT_ROLE).strip()
    return Principal(id=pid, role=role)
