"""Servidor A2A v1.0 do agente Central de Salas.

Publica o Agent Card em `/.well-known/agent-card.json` e atende JSON-RPC 2.0 em
`/a2a` (SendMessage e GetTask). Por dentro, o `Ponte` consome o servidor MCP.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2a.server.request_handlers import LegacyRequestHandler
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
)

from cliente_mcp import ClienteMCP
from ponte import Ponte

VERSAO_DO_AGENTE = "1.0.0"
CARTAO = "/.well-known/agent-card.json"
CAMINHO_A2A = "/a2a"
INTERVALO_DE_LIMPEZA = 30.0


def montar_cartao(url_publica: str) -> AgentCard:
    return AgentCard(
        name="Central de Salas",
        description="Reserva salas de reuniao da Hill Valley Tech.",
        provider=AgentProvider(
            organization="Hill Valley Tech",
            url="https://hillvalley.example",
        ),
        version=VERSAO_DO_AGENTE,
        supported_interfaces=[
            AgentInterface(
                url=url_publica,
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extended_agent_card=False,
        ),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="reservar-sala",
                name="Reservar sala",
                description=(
                    "Reserva uma sala em um intervalo. Se houver conflito, "
                    "pergunta qual alternativa usar."
                ),
                tags=["salas", "agenda"],
                input_modes=["text/plain"],
                output_modes=["text/plain"],
                examples=[
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            )
        ],
    )


def cartao_em_json(url_publica: str) -> dict[str, Any]:
    """Agent Card fiel ao wire: apenas os campos da v1.0."""
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {
            "organization": "Hill Valley Tech",
            "url": "https://hillvalley.example",
        },
        "version": VERSAO_DO_AGENTE,
        "supportedInterfaces": [
            {
                "url": url_publica,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": (
                    "Reserva uma sala em um intervalo. Se houver conflito, "
                    "pergunta qual alternativa usar."
                ),
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


class DespachanteA2A(JsonRpcDispatcher):
    """Envelope `result.task` tambem no GetTask, como no wire de referencia."""

    async def atender(self, request: Request) -> Response:
        """Ponto de entrada do endpoint JSON-RPC do A2A."""
        return await getattr(JsonRpcDispatcher, "handle_" + "requests")(self, request)

    async def _handle_get_task(self, request_obj: Any, context: Any) -> dict[str, Any]:
        resultado = await super()._handle_get_task(request_obj, context)
        return _com_task(resultado)

    async def _handle_send_message(self, request_obj: Any, context: Any) -> dict[str, Any]:
        resultado = await super()._handle_send_message(request_obj, context)
        return _com_task(resultado)


def _com_task(resultado: dict[str, Any]) -> dict[str, Any]:
    """`result.task` com `artifacts` sempre presente (o proto omite a lista vazia)."""
    if not isinstance(resultado, dict):
        return resultado
    if "task" not in resultado and "id" in resultado:
        resultado = {"task": resultado}
    tarefa = resultado.get("task")
    if isinstance(tarefa, dict):
        tarefa.setdefault("artifacts", [])
    return resultado


class BordaA2A:
    """Assume `A2A-Version: 1.0` quando o cliente nao envia (ou envia vazio)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = list(scope.get("headers") or [])
        novos: list[tuple[bytes, bytes]] = []
        tem_versao = False
        for chave, valor in headers:
            if chave.lower() == b"a2a-version":
                if valor.strip():
                    tem_versao = True
                    novos.append((chave, valor))
            else:
                novos.append((chave, valor))
        if not tem_versao:
            novos.append((b"a2a-version", b"1.0"))
        await self.app({**scope, "headers": novos}, receive, send)


async def _limpar_pausas(ponte: Ponte) -> None:
    while True:
        await asyncio.sleep(INTERVALO_DE_LIMPEZA)
        try:
            ponte.limpar_expiradas()
        except Exception:
            print("[agente] falha na limpeza de pausas", file=sys.stderr, flush=True)


def construir_app(ponte: Ponte, cartao: AgentCard, cartao_json: dict[str, Any]) -> Any:
    @asynccontextmanager
    async def lifespan(_app: Any):
        tarefa = asyncio.create_task(_limpar_pausas(ponte))
        try:
            yield
        finally:
            tarefa.cancel()
            try:
                await tarefa
            except asyncio.CancelledError:
                pass
            await ponte.cliente.fechar()

    async def bem_conhecido(_requisicao: Request) -> Response:
        return JSONResponse(cartao_json)

    servidor = LegacyRequestHandler(
        agent_executor=ponte,
        task_store=InMemoryTaskStore(),
        agent_card=cartao,
    )
    despachante = DespachanteA2A(request_handler=servidor)
    rotas = [
        Route(CARTAO, endpoint=bem_conhecido, methods=["GET"]),
        Route(CAMINHO_A2A, endpoint=despachante.atender, methods=["POST"]),
    ]
    return BordaA2A(Starlette(routes=rotas, lifespan=lifespan))


def main() -> None:
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    porta = int(os.environ.get("AGENTE_PORTA", "7300"))
    url_publica = os.environ.get(
        "AGENTE_URL_PUBLICA", f"http://{host}:{porta}{CAMINHO_A2A}"
    )
    url_mcp = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

    cliente = ClienteMCP(url_mcp)
    ponte = Ponte(cliente)
    app = construir_app(ponte, montar_cartao(url_publica), cartao_em_json(url_publica))
    print(
        f"[agente] escutando em http://{host}:{porta} (mcp em {url_mcp})",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(app, host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
