"""Servidor MCP da Central de Salas (Streamable HTTP stateless, revisao 2026-07-28).

Expoe 3 tools (`listar_salas`, `consultar_disponibilidade`, `reservar_sala`) e o
resource `politica://uso`. O ciclo MRTR de `reservar_sala` e manual: o
`requestState` carrega o pedido e as alternativas, e o retry le apenas o que foi
selado — nada de `Resolve`.
"""

from __future__ import annotations

import json
import os
import sys

from typing import Any

import uvicorn

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from mcp_types.jsonrpc import INVALID_PARAMS, MISSING_REQUIRED_CLIENT_CAPABILITY
from pydantic import BaseModel

from dominio import Agenda, ErroDeDominio
from estado import carregar_segredo
from transporte import BordaMCP

NOME_DO_SERVIDOR = "central-de-salas"
VERSAO_DO_SERVIDOR = "1.0.0"
CAMINHO = "/mcp"

CHAVE_ESCOLHA = "__main__:escolha_de_sala"
MENSAGEM_DE_ESCOLHA = (
    "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
)


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def _modelo_de_escolha(alternativas: list[str]) -> dict[str, Any]:
    if len(alternativas) == 1:
        campo: dict[str, Any] = {"const": alternativas[0]}
    else:
        campo = {"enum": list(alternativas)}
    campo.update({"type": "string", "title": "Sala", "description": "Sala alternativa escolhida"})
    return {
        "type": "object",
        "properties": {"sala": campo},
        "required": ["sala"],
    }


def _montar_input_required(estado: dict, alternativas: list[str]) -> InputRequiredResult:
    pedido = ElicitRequest(
        params=ElicitRequestFormParams(
            message=MENSAGEM_DE_ESCOLHA,
            mode="form",
            requested_schema=_modelo_de_escolha(alternativas),
        )
    )
    return InputRequiredResult.model_validate(
        {
            "inputRequests": {CHAVE_ESCOLHA: pedido},
            "requestState": json.dumps(estado),
        }
    )


def _sem_form(ctx: Context) -> None:
    """Rejeita com -32021 quem nao declarou `elicitation.form`."""
    capacidades = ctx.client_capabilities
    tem_form = bool(
        capacidades
        and capacidades.elicitation
        and capacidades.elicitation.form is not None
    )
    if not tem_form:
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="Client did not declare the form elicitation capability",
            data={"requiredCapabilities": {"elicitation": {"form": {}}}},
        )


def _resultado_de_erro(motivo: str) -> ReservaOut:
    return ReservaOut(reservado=False, motivo=motivo)


def _resultado_de_reserva(reserva: dict, agenda: Agenda) -> ReservaOut:
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=reserva["sala"],
        inicio=reserva["inicio"],
        fim=reserva["fim"],
        responsavel=reserva["responsavel"],
        politica=agenda.versao_politica,
        motivo=None,
    )


def criar_servidor(agenda: Agenda, seguranca: RequestStateSecurity | None = None) -> MCPServer:
    mcp = MCPServer(
        name=NOME_DO_SERVIDOR,
        version=VERSAO_DO_SERVIDOR,
        request_state_security=seguranca if seguranca is not None else montar_seguranca(),
    )

    @mcp.tool(description="Lista todas as salas com capacidade e recursos.")
    def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(
            salas=[
                SalaOut(
                    id=sala["id"],
                    nome=sala["nome"],
                    capacidade=sala["capacidade"],
                    recursos=list(sala["recursos"]),
                )
                for sala in agenda.listar_salas()
            ]
        )

    @mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        try:
            agenda.validar_pedido(sala, inicio, fim)
        except ErroDeDominio as erro:
            raise ToolError(str(erro))
        dados = agenda.consultar_disponibilidade(sala, inicio, fim)
        return Disponibilidade(
            sala=dados["sala"],
            livre=dados["livre"],
            conflitos=[ConflitoOut(**conflito) for conflito in dados["conflitos"]],
        )

    @mcp.tool(
        description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."
    )
    def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        ctx: Context,
    ) -> ReservaOut | InputRequiredResult:
        if ctx.request_state:
            return _retomar(agenda, ctx)

        try:
            agenda.validar_pedido(sala, inicio, fim)
        except ErroDeDominio as erro:
            raise ToolError(str(erro))

        if not agenda.conflitos(sala, inicio, fim):
            return _resultado_de_reserva(
                agenda.criar_reserva(sala, inicio, fim, responsavel), agenda
            )

        alternativas = agenda.calcular_alternativas(sala, inicio, fim)
        if not alternativas:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        _sem_form(ctx)
        estado = {
            "sala": sala,
            "inicio": inicio,
            "fim": fim,
            "responsavel": responsavel,
            "alternativas": alternativas,
            "chave": CHAVE_ESCOLHA,
        }
        return _montar_input_required(estado, alternativas)

    @mcp.resource("politica://uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        return agenda.politica

    return mcp


def _retomar(agenda: Agenda, ctx: Context) -> ReservaOut | InputRequiredResult:
    """Retomada MRTR: o payload selado manda, nunca os `arguments` do retry."""
    try:
        estado = json.loads(ctx.request_state or "")
    except json.JSONDecodeError:
        raise MCPError(
            code=INVALID_PARAMS,
            message="Invalid or expired requestState",
            data={"reason": "malformed"},
        )
    if not isinstance(estado, dict):
        raise MCPError(
            code=INVALID_PARAMS,
            message="Invalid or expired requestState",
            data={"reason": "malformed"},
        )

    sala = estado.get("sala")
    inicio = estado.get("inicio")
    fim = estado.get("fim")
    responsavel = estado.get("responsavel")
    alternativas = list(estado.get("alternativas") or [])
    chave = estado.get("chave") or CHAVE_ESCOLHA

    respostas = ctx.input_responses or {}
    resposta = respostas.get(chave)
    if resposta is None:
        raise MCPError(
            code=INVALID_PARAMS,
            message="inputResponses ausente ou com chave desconhecida",
        )

    acao = getattr(resposta, "action", None)
    if acao in ("decline", "cancel"):
        return _resultado_de_erro("recusado" if acao == "decline" else "cancelado")

    conteudo = getattr(resposta, "content", None) or {}
    escolhida = conteudo.get("sala") if isinstance(conteudo, dict) else None

    if escolhida not in alternativas:
        return _montar_input_required(estado, alternativas)

    if agenda.conflitos(escolhida, inicio, fim):
        novas = agenda.calcular_alternativas(escolhida, inicio, fim)
        if not novas:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        novo_estado = {
            "sala": escolhida,
            "inicio": inicio,
            "fim": fim,
            "responsavel": responsavel,
            "alternativas": novas,
            "chave": CHAVE_ESCOLHA,
        }
        return _montar_input_required(novo_estado, novas)

    reserva = agenda.criar_reserva(escolhida, inicio, fim, responsavel)
    return _resultado_de_reserva(reserva, agenda)


def main() -> None:
    segredo = carregar_segredo()
    agenda = Agenda()
    servidor = criar_servidor(
        agenda, RequestStateSecurity(keys=[segredo], ttl=900)
    )
    app = BordaMCP(
        servidor.streamable_http_app(
            streamable_http_path=CAMINHO,
            json_response=True,
            stateless_http=True,
        )
    )
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    porta = int(os.environ.get("MCP_PORTA", "7301"))
    print(
        f"[servidor-mcp] escutando em http://{host}:{porta}{CAMINHO}",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(app, host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
