"""Ponte entre o MRTR do MCP e a maquina de estados da Task A2A.

`input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED` (com a `Pausa` guardada
fora da Task), e a resposta do usuario volta ao servidor MCP como
`inputResponses` + `requestState` opaco. Nada de regra de negocio de sala aqui.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)

from cliente_mcp import ClienteMCP, ErroMCP, extrair_trace_id

PRAZO_DA_PAUSA = 900.0  # 15 minutos, mesmo TTL do requestState

_FORMATO_PEDIDO = re.compile(
    r"^reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>.+?)\s*$"
)
_FORMATO_ESCOLHA = re.compile(r"^escolha=(?P<valor>.+?)\s*$")

MENSAGEM_DE_FORMATO = (
    "Formato invalido. Use: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
)
MENSAGEM_DE_PAUSA_VENCIDA = "Pausa expirada; envie um novo pedido"

ARTIFATO = "reserva"


@dataclass
class Pausa:
    """Estado selado de um `input_required`, isolado por `task_id`."""

    tool_name: str
    argumentos: dict[str, str]
    chave_elicitation: str
    alternativas: list[str]
    request_state: str
    versao_politica: str
    trace_id: str | None
    criada_em: float = field(default_factory=time.monotonic)

    def vencida(self) -> bool:
        return (time.monotonic() - self.criada_em) > PRAZO_DA_PAUSA


def parse_pedido(texto: str) -> dict[str, str] | None:
    achado = _FORMATO_PEDIDO.match((texto or "").strip())
    if not achado:
        return None
    return {
        "sala": achado.group("sala"),
        "inicio": achado.group("inicio"),
        "fim": achado.group("fim"),
        "responsavel": achado.group("responsavel"),
    }


def parse_escolha(texto: str) -> str | None:
    achado = _FORMATO_ESCOLHA.match((texto or "").strip())
    return None if not achado else achado.group("valor")


def linha_de_alternativas(alternativas: list[str]) -> str:
    return "alternativas: " + ", ".join(alternativas)


def _sem_repeticao(mensagens: list[Message]) -> list[Message]:
    """O `task_manager` do SDK re-insere a mensagem de status no historico; aqui ela aparece uma vez."""
    limpo: list[Message] = []
    for mensagem in mensagens:
        if limpo and limpo[-1].message_id == mensagem.message_id:
            continue
        limpo.append(mensagem)
    return limpo


class Ponte(AgentExecutor):
    """Executor A2A que traduz os resultados do MCP para estados de Task."""

    def __init__(self, cliente: ClienteMCP) -> None:
        self.cliente = cliente
        self.pausas: dict[str, Pausa] = {}
        self._travas: dict[str, asyncio.Lock] = {}

    def _trava_de(self, task_id: str) -> asyncio.Lock:
        trava = self._travas.get(task_id)
        if trava is None:
            trava = self._travas[task_id] = asyncio.Lock()
        return trava

    def limpar_expiradas(self) -> None:
        agora = time.monotonic()
        vencidas = [
            task_id
            for task_id, pausa in self.pausas.items()
            if (agora - pausa.criada_em) > PRAZO_DA_PAUSA
        ]
        for task_id in vencidas:
            self.pausas.pop(task_id, None)

    def _descartar(self, task_id: str) -> None:
        self.pausas.pop(task_id, None)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        texto = context.get_user_input()
        estado_http = context.call_context.state or {}
        cabecalhos = estado_http.get("headers") or {}
        trace_id = extrair_trace_id(cabecalhos.get("traceparent"))
        async with self._trava_de(context.task_id):
            if context.current_task is None:
                await self._abrir(context, event_queue, texto, trace_id)
            else:
                await self._continuar(context, event_queue, texto, trace_id)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        async with self._trava_de(context.task_id):
            self._descartar(context.task_id)
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_CANCELED,
                "Pedido cancelado pelo cliente.",
            )

    # ------------------------------------------------------------------
    # Fluxos
    # ------------------------------------------------------------------

    async def _abrir(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        texto: str,
        trace_id: str | None,
    ) -> None:
        await self._transitar(context, event_queue, TaskState.TASK_STATE_SUBMITTED)
        await self._transitar(context, event_queue, TaskState.TASK_STATE_WORKING)

        pedido = parse_pedido(texto)
        if pedido is None:
            await self._publicar(
                context, event_queue, TaskState.TASK_STATE_FAILED, MENSAGEM_DE_FORMATO
            )
            return

        try:
            tool = await self.cliente.descobrir_tool(trace_id)
            versao = await self.cliente.ler_versao_politica(trace_id)
            resposta = await self.cliente.chamar_tool(tool, pedido, trace_id=trace_id)
        except ErroMCP as erro:
            await self._publicar(
                context, event_queue, TaskState.TASK_STATE_FAILED, str(erro)
            )
            return

        await self._traduzir(
            context,
            event_queue,
            resposta,
            tool_name=tool,
            argumentos=pedido,
            versao=versao,
            trace_id=trace_id,
        )

    async def _continuar(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        texto: str,
        trace_id: str | None,
    ) -> None:
        task_id = context.task_id
        pausa = self.pausas.get(task_id)
        if pausa is None or pausa.vencida():
            self._descartar(task_id)
            await self._publicar(
                context, event_queue, TaskState.TASK_STATE_FAILED, MENSAGEM_DE_PAUSA_VENCIDA
            )
            return

        escolha = parse_escolha(texto)
        if escolha is None or (escolha != "recusar" and escolha not in pausa.alternativas):
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_INPUT_REQUIRED,
                linha_de_alternativas(pausa.alternativas),
            )
            return

        if escolha == "recusar":
            resposta_de_escolha: dict[str, Any] = {"action": "decline"}
        else:
            resposta_de_escolha = {"action": "accept", "content": {"sala": escolha}}

        trace = trace_id or pausa.trace_id
        await self._transitar(context, event_queue, TaskState.TASK_STATE_WORKING)
        try:
            resposta = await self.cliente.chamar_tool(
                pausa.tool_name,
                dict(pausa.argumentos),
                trace_id=trace,
                input_responses={pausa.chave_elicitation: resposta_de_escolha},
                request_state=pausa.request_state,
            )
        except ErroMCP as erro:
            self._descartar(task_id)
            await self._publicar(
                context, event_queue, TaskState.TASK_STATE_FAILED, str(erro)
            )
            return

        await self._traduzir(
            context,
            event_queue,
            resposta,
            tool_name=pausa.tool_name,
            argumentos=pausa.argumentos,
            versao=pausa.versao_politica,
            trace_id=trace,
        )

    # ------------------------------------------------------------------
    # Traducao MCP -> A2A
    # ------------------------------------------------------------------

    async def _traduzir(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        resposta: dict[str, Any],
        *,
        tool_name: str,
        argumentos: dict[str, str],
        versao: str,
        trace_id: str | None,
    ) -> None:
        task_id = context.task_id

        if isinstance(resposta.get("error"), dict):
            self._descartar(task_id)
            mensagem = str(resposta["error"].get("message") or "Erro de protocolo no servidor MCP")
            await self._publicar(context, event_queue, TaskState.TASK_STATE_FAILED, mensagem)
            return

        resultado = resposta.get("result") or {}

        if resultado.get("resultType") == "input_required":
            await self._pausar(
                context,
                event_queue,
                resultado,
                tool_name=tool_name,
                argumentos=argumentos,
                versao=versao,
                trace_id=trace_id,
            )
            return

        if resultado.get("isError"):
            self._descartar(task_id)
            mensagem = " ".join(
                parte.get("text", "") for parte in resultado.get("content", [])
            ).strip()
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_FAILED,
                mensagem or "A tool recusou o pedido",
            )
            return

        dados = resultado.get("structuredContent") or {}
        if dados.get("reservado"):
            self._descartar(task_id)
            artefato = {
                "reserva": dados.get("reserva"),
                "sala": dados.get("sala"),
                "inicio": dados.get("inicio"),
                "fim": dados.get("fim"),
                "responsavel": dados.get("responsavel"),
                "politica": versao,
            }
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_COMPLETED,
                f"Reserva {dados.get('reserva')} confirmada na {dados.get('sala')}.",
                artifact=artefato,
            )
            return

        self._descartar(task_id)
        motivo = dados.get("motivo") or "recusado"
        await self._publicar(
            context,
            event_queue,
            TaskState.TASK_STATE_CANCELED,
            f"Reserva nao concluida ({motivo}).",
        )

    async def _pausar(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        resultado: dict[str, Any],
        *,
        tool_name: str,
        argumentos: dict[str, str],
        versao: str,
        trace_id: str | None,
    ) -> None:
        pedidos = resultado.get("inputRequests") or {}
        if len(pedidos) != 1:
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_FAILED,
                "Servidor MCP devolveu input_required sem um unico pedido de elicitation",
            )
            return
        chave, pedido = next(iter(pedidos.items()))
        params = pedido.get("params") or {}
        if pedido.get("method") != "elicitation/create" or params.get("mode") != "form":
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_FAILED,
                "Servidor MCP devolveu elicitation fora do modo form",
            )
            return
        campo = ((params.get("requestedSchema") or {}).get("properties") or {}).get("sala") or {}
        alternativas = list(campo.get("enum") or ([campo["const"]] if "const" in campo else []))
        estado_opaco = resultado.get("requestState")
        if not alternativas or not estado_opaco:
            await self._publicar(
                context,
                event_queue,
                TaskState.TASK_STATE_FAILED,
                "Servidor MCP devolveu input_required incompleto",
            )
            return

        self.pausas[context.task_id] = Pausa(
            tool_name=tool_name,
            argumentos=dict(argumentos),
            chave_elicitation=chave,
            alternativas=alternativas,
            request_state=estado_opaco,
            versao_politica=versao,
            trace_id=trace_id,
        )
        await self._publicar(
            context,
            event_queue,
            TaskState.TASK_STATE_INPUT_REQUIRED,
            linha_de_alternativas(alternativas),
        )

    # ------------------------------------------------------------------
    # Publicacao na Task
    # ------------------------------------------------------------------

    def _historico_base(self, context: RequestContext) -> list[Message]:
        if context.current_task is not None:
            return _sem_repeticao(list(context.current_task.history))
        mensagem = context.message
        return [mensagem] if mensagem is not None else []

    async def _transitar(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        estado: TaskState,
    ) -> None:
        evento = TaskStatusUpdateEvent(
            task_id=context.task_id,
            context_id=context.context_id,
            status=TaskStatus(state=estado),
        )
        await event_queue.enqueue_event(evento)

    async def _publicar(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        estado: TaskState,
        texto: str,
        artifact: dict[str, Any] | None = None,
    ) -> None:
        """Grava a Task final com status, historico e artefato — o `requestState` nunca entra aqui."""
        mensagem = Message(
            role=Role.ROLE_AGENT,
            task_id=context.task_id,
            context_id=context.context_id,
            message_id=f"msg-{secrets.token_hex(6)}",
            parts=[Part(text=texto)],
        )
        historico = self._historico_base(context) + [mensagem]
        artefatos: list[Artifact] = []
        if artifact is not None:
            artefatos.append(
                Artifact(
                    artifact_id=f"art-{secrets.token_hex(6)}",
                    name=ARTIFATO,
                    parts=[Part(text=json.dumps(artifact))],
                )
            )
        tarefa = Task(
            id=context.task_id,
            context_id=context.context_id,
            status=TaskStatus(state=estado, message=mensagem),
            history=historico,
            artifacts=artefatos,
        )
        await event_queue.enqueue_event(tarefa)
