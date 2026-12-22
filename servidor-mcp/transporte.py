"""Borda ASGI do servidor MCP: log em stderr e validacao do envelope 2026-07-28.

Envolve o app Streamable HTTP do SDK para:
- registrar todo `POST /mcp` no stderr (metodo, id, nome/uri, retry, traceparent);
- rejeitar o caminho legado (sem `MCP-Protocol-Version`) com `-32602` e HTTP 400;
- validar `_meta` e headers espelhados antes de repassar ao SDK.
"""

from __future__ import annotations

import json
import sys
from typing import Any

PROTOCOLO = "2026-07-28"
CAMINHO = "/mcp"

CHAVE_VERSAO = "io.modelcontextprotocol/protocolVersion"
CHAVE_CAPACIDADES = "io.modelcontextprotocol/clientCapabilities"
CHAVE_CLIENTE = "io.modelcontextprotocol/clientInfo"

CODIGO_INVALIDO = -32602
CODIGO_DIVERGENCIA = -32020
CODIGO_PARSE = -32700

METODOS_COM_NOME = {"tools/call": "name", "resources/read": "uri"}


class BordaMCP:
    """Middleware ASGI em volta do app do SDK."""

    def __init__(self, app: Any, caminho: str = CAMINHO) -> None:
        self.app = app
        self.caminho = caminho

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") != self.caminho:
            await self._responder(send, 404, _erro(None, CODIGO_INVALIDO, "Rota inexistente"))
            return
        if scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        corpo = await _ler_corpo(receive)
        cabecalhos = {
            chave.decode("latin-1").lower(): valor.decode("latin-1")
            for chave, valor in scope.get("headers", ())
        }
        requisicao, erro_de_json = _interpretar(corpo)
        if erro_de_json is not None:
            self._registrar(requisicao, http=400)
            await self._responder(send, 400, erro_de_json)
            return

        recusa = self._validar(requisicao, cabecalhos)
        if recusa is not None:
            self._registrar(requisicao, http=400)
            await self._responder(send, 400, recusa)
            return

        status = {"http": 500}

        async def enviar(mensagem: dict) -> None:
            if mensagem["type"] == "http.response.start":
                status["http"] = mensagem.get("status", 200)
            await send(mensagem)

        async def receber() -> dict:
            if corpo is None:
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.request", "body": corpo, "more_body": False}

        try:
            await self.app(scope, receber, enviar)
        finally:
            self._registrar(requisicao, http=status["http"])

    def _validar(self, requisicao: dict | None, cabecalhos: dict[str, str]) -> dict | None:
        requisicao = requisicao or {}
        params = requisicao.get("params") if isinstance(requisicao.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
        id_rpc = _id_de(requisicao)

        if cabecalhos.get("mcp-protocol-version") is None:
            return _erro(id_rpc, CODIGO_INVALIDO, "Header MCP-Protocol-Version ausente (caminho legado)")

        if meta is None or CHAVE_VERSAO not in meta or CHAVE_CAPACIDADES not in meta:
            faltantes = []
            if meta is None or CHAVE_VERSAO not in meta:
                faltantes.append(CHAVE_VERSAO)
            if meta is None or CHAVE_CAPACIDADES not in meta:
                faltantes.append(CHAVE_CAPACIDADES)
            return _erro(
                id_rpc,
                CODIGO_INVALIDO,
                "params._meta is missing the required envelope key(s): " + ", ".join(faltantes),
            )

        metodo = requisicao.get("method")
        if cabecalhos.get("mcp-protocol-version") != meta[CHAVE_VERSAO]:
            return _erro(
                id_rpc,
                CODIGO_DIVERGENCIA,
                "MCP-Protocol-Version header does not match the request envelope's protocol version",
            )
        if cabecalhos.get("mcp-method") is None or cabecalhos.get("mcp-method") != metodo:
            return _erro(
                id_rpc,
                CODIGO_DIVERGENCIA,
                "Mcp-Method header does not match the request body's method",
            )
        chave_nome = METODOS_COM_NOME.get(metodo)
        if chave_nome is not None:
            valor = params.get(chave_nome)
            if valor is not None and cabecalhos.get("mcp-name") != str(valor):
                return _erro(
                    id_rpc,
                    CODIGO_DIVERGENCIA,
                    f"Mcp-Name header does not match the request body's {chave_nome!r} parameter",
                )
        return None

    def _registrar(self, requisicao: dict | None, http: int) -> None:
        requisicao = requisicao or {}
        params = requisicao.get("params") if isinstance(requisicao.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        nome = params.get("name") or params.get("uri") or ""
        retry = "true" if params.get("requestState") is not None else "false"
        traceparent = meta.get("traceparent", "")
        cliente = ""
        info = meta.get(CHAVE_CLIENTE)
        if isinstance(info, dict):
            cliente = info.get("name", "")
        metodo = requisicao.get("method", "")
        id_rpc = _id_de(requisicao)
        print(
            f'[mcp] metodo="{metodo}" id={id_rpc!r} nome="{nome}" '
            f'traceparent="{traceparent}" retry={retry} cliente="{cliente}" http={http}',
            file=sys.stderr,
            flush=True,
        )

    async def _responder(self, send: Any, status: int, corpo: dict) -> None:
        bruto = json.dumps(corpo).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(bruto)).encode("latin-1")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": bruto})


async def _ler_corpo(receive: Any) -> bytes:
    pedacos: list[bytes] = []
    while True:
        mensagem = await receive()
        if mensagem["type"] == "http.request":
            pedacos.append(mensagem.get("body", b"") or b"")
            if not mensagem.get("more_body"):
                return b"".join(pedacos)
        elif mensagem["type"] == "http.disconnect":
            return b"".join(pedacos)


def _interpretar(corpo: bytes) -> tuple[dict | None, dict | None]:
    try:
        bruto = json.loads(corpo.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _erro(None, CODIGO_PARSE, "Parse error")
    if not isinstance(bruto, dict):
        return None, _erro(None, CODIGO_INVALIDO, "Requisicao JSON-RPC invalida")
    return bruto, None


def _id_de(requisicao: dict | None) -> Any:
    candidato = (requisicao or {}).get("id")
    if isinstance(candidato, bool) or not isinstance(candidato, (str, int, type(None))):
        return None
    return candidato


def _erro(id_rpc: Any, codigo: int, mensagem: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": id_rpc,
        "error": {"code": codigo, "message": mensagem},
    }
