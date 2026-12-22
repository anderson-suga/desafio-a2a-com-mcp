"""Host MCP do agente: descoberta de tools, leitura de resource e MRTR cru.

Fala HTTP/JSON-RPC direto com o servidor MCP, com `_meta` e headers espelhados
do protocolo `2026-07-28`. O `input_required` volta cru — nenhum callback de
elicitation e nenhum `requestState` aberto ou modificado.
"""

from __future__ import annotations

import itertools
import json
import secrets
from typing import Any

import httpx

PROTOCOLO = "2026-07-28"
NOME_DO_CLIENTE = "agente-central-de-salas"
VERSAO_DO_CLIENTE = "1.0.0"

CAPACIDADES = {"elicitation": {"form": {}}}
INFO_DO_CLIENTE = {"name": NOME_DO_CLIENTE, "version": VERSAO_DO_CLIENTE}

CAMPOS_DO_PEDIDO = frozenset({"sala", "inicio", "fim", "responsavel"})


class ErroMCP(Exception):
    """Falha de transporte ou erro JSON-RPC devolvido pelo servidor MCP."""

    def __init__(self, mensagem: str, codigo: int | None = None) -> None:
        super().__init__(mensagem)
        self.codigo = codigo


def gerar_traceparent(trace_id: str | None) -> str | None:
    """Preserva o trace-id da Task e gera um span novo por request."""
    if not trace_id:
        return None
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


def extrair_trace_id(traceparent: str | None) -> str | None:
    """Valida o formato W3C do header e devolve o trace-id (32 hex)."""
    if not traceparent:
        return None
    partes = traceparent.split("-")
    if len(partes) != 4:
        return None
    _versao, trace_id, span_id, flags = partes
    if (
        len(trace_id) != 32
        or len(span_id) != 16
        or len(flags) != 2
        or any(c not in "0123456789abcdefABCDEF" for c in trace_id + span_id + flags)
    ):
        return None
    return trace_id.lower()


class ClienteMCP:
    """Cliente HTTP stateless com contador monotono de ids JSON-RPC."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._ids = itertools.count(1)
        self._http = httpx.AsyncClient(timeout=30.0)

    async def fechar(self) -> None:
        await self._http.aclose()

    async def descobrir_tool(self, trace_id: str | None = None) -> str:
        """Escolhe a tool cujo inputSchema exige exatamente os campos do pedido."""
        resposta = await self.chamar("tools/list", {}, trace_id=trace_id)
        tools = (resposta.get("result") or {}).get("tools") or []
        for tool in tools:
            schema = tool.get("inputSchema") or {}
            exigidos = frozenset(schema.get("required") or [])
            declarados = frozenset((schema.get("properties") or {}).keys())
            if exigidos == CAMPOS_DO_PEDIDO and declarados == CAMPOS_DO_PEDIDO:
                return tool.get("name") or ""
        raise ErroMCP("Nenhuma tool do servidor atende ao formato de pedido")

    async def ler_versao_politica(self, trace_id: str | None = None) -> str:
        resposta = await self.chamar(
            "resources/read", {"uri": "politica://uso"}, nome="politica://uso", trace_id=trace_id
        )
        conteudos = (resposta.get("result") or {}).get("contents") or []
        texto = (conteudos[0].get("text", "") if conteudos else "")
        for linha in texto.splitlines():
            if linha.strip().startswith("versao:"):
                return linha.split(":", 1)[1].strip()
        raise ErroMCP("Recurso politica://uso sem versao declarada")

    async def chamar(
        self,
        metodo: str,
        params: dict[str, Any],
        nome: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """POST JSON-RPC com envelope completo. Devolve o corpo JSON-RPC da resposta."""
        corpo = self._envelope(metodo, params, trace_id)
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO,
            "Mcp-Method": metodo,
        }
        if nome:
            cabecalhos["Mcp-Name"] = nome

        ultimo_erro: Exception | None = None
        for _tentativa in range(2):
            try:
                resposta = await self._http.post(self.url, json=corpo, headers=cabecalhos)
            except httpx.TransportError as erro:
                ultimo_erro = erro
                await self._reconectar()
                continue
            try:
                return json.loads(resposta.content.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as erro:
                raise ErroMCP(f"Resposta ilegivel do servidor MCP: {erro}") from erro
        raise ErroMCP(f"Falha de transporte com o servidor MCP: {ultimo_erro}")

    async def chamar_tool(
        self,
        tool: str,
        argumentos: dict[str, Any],
        trace_id: str | None = None,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> dict[str, Any]:
        """`tools/call`. `request_state` viaja intacto, byte a byte."""
        params: dict[str, Any] = {"name": tool, "arguments": argumentos}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state
        return await self.chamar("tools/call", params, nome=tool, trace_id=trace_id)

    def _envelope(self, metodo: str, params: dict[str, Any], trace_id: str | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
            "io.modelcontextprotocol/clientInfo": dict(INFO_DO_CLIENTE),
            "io.modelcontextprotocol/clientCapabilities": dict(CAPACIDADES),
        }
        traceparent = gerar_traceparent(trace_id)
        if traceparent:
            meta["traceparent"] = traceparent
        return {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": metodo,
            "params": {**params, "_meta": meta},
        }

    async def _reconectar(self) -> None:
        try:
            await self._http.aclose()
        except Exception:
            pass
        self._http = httpx.AsyncClient(timeout=30.0)
