"""Protecao do `requestState` (AES-256-GCM) a partir de `REQUEST_STATE_SECRET`."""

from __future__ import annotations

import os
import sys

from mcp.server.request_state import RequestStateSecurity

TEMPO_DE_VIDA = 900  # 15 minutos

_COMANDO_DE_GERACAO = (
    "export REQUEST_STATE_SECRET=\"$(python3 -c 'import secrets; print(secrets.token_hex(32))')\""
)


def carregar_segredo() -> bytes:
    """Le e valida `REQUEST_STATE_SECRET` (>= 32 bytes de entropia). Sem fallback."""
    valor = os.environ.get("REQUEST_STATE_SECRET", "")
    if not valor:
        _falhar("variavel REQUEST_STATE_SECRET ausente ou vazia")
    try:
        if len(valor) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in valor):
            bruto = bytes.fromhex(valor)
        else:
            bruto = valor.encode("utf-8")
    except ValueError:
        bruto = valor.encode("utf-8")
    if len(bruto) < 32:
        _falhar(
            f"REQUEST_STATE_SECRET com apenas {len(bruto)} bytes; sao necessarios no minimo 32 bytes"
        )
    return bruto


def montar_seguranca() -> RequestStateSecurity:
    """Politica do boundary: sela/verifica `requestState` com TTL de 15 minutos."""
    return RequestStateSecurity(keys=[carregar_segredo()], ttl=TEMPO_DE_VIDA)


def _falhar(motivo: str) -> None:
    print(f"[servidor-mcp] recusando subir: {motivo}", file=sys.stderr, flush=True)
    print("[servidor-mcp] gere um segredo com:", file=sys.stderr, flush=True)
    print(f"  {_COMANDO_DE_GERACAO}", file=sys.stderr, flush=True)
    raise SystemExit(1)
