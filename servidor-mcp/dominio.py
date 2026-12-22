"""Regras puras de dominio da Central de Salas.

Estado em memoria (salas + reservas) e validacao de politica de uso.
Este modulo nao depende de nenhum SDK de protocolo.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

FUSO = timezone(timedelta(hours=-3))
JANELA_INICIO = time(8, 0, 0)
JANELA_FIM = time(20, 0, 0)
DURACAO_MAXIMA = timedelta(hours=2)

ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_SEM_ALTERNATIVAS = "Sem alternativas disponiveis no intervalo"

_PREFIXO_RESERVA = re.compile(r"^res-(\d+)$")


class ErroDeDominio(Exception):
    """Violacao de regra de negocio, com a mensagem exata para o cliente."""


def _diretorio_dados() -> Path:
    return Path(__file__).resolve().parent.parent / "dados"


def carregar_salas() -> list[dict]:
    return json.loads((_diretorio_dados() / "salas.json").read_text(encoding="utf-8"))


def carregar_reservas() -> list[dict]:
    return json.loads((_diretorio_dados() / "reservas.json").read_text(encoding="utf-8"))


def carregar_politica() -> str:
    return (_diretorio_dados() / "politica-de-uso.md").read_text(encoding="utf-8")


def versao_da_politica(texto: str | None = None) -> str:
    conteudo = carregar_politica() if texto is None else texto
    primeira = conteudo.splitlines()[0].strip()
    if not primeira.startswith("versao:"):
        raise ErroDeDominio("Politica de uso sem versao declarada")
    return primeira.split(":", 1)[1].strip()


def parse_horario(valor: str) -> datetime:
    """Converte ISO 8601 para o fuso -03:00. Entrada invalida vira erro de intervalo."""
    try:
        momento = datetime.fromisoformat(valor)
    except (TypeError, ValueError):
        raise ErroDeDominio(ERRO_INTERVALO) from None
    if momento.tzinfo is None:
        return momento.replace(tzinfo=FUSO)
    return momento.astimezone(FUSO)


class Agenda:
    """Reservas em memoria, partindo do estado inicial de `dados/`."""

    def __init__(self) -> None:
        self.salas: list[dict] = carregar_salas()
        self.reservas: list[dict] = carregar_reservas()
        self.politica: str = carregar_politica()
        self.versao_politica: str = versao_da_politica(self.politica)
        self._por_id: dict[str, dict] = {sala["id"]: sala for sala in self.salas}

    def listar_salas(self) -> list[dict]:
        return [dict(sala) for sala in self.salas]

    def sala_existe(self, sala: str) -> bool:
        return sala in self._por_id

    def validar_pedido(self, sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
        """Ordem fixa: existencia da sala, intervalo, janela de uso, duracao maxima."""
        if not self.sala_existe(sala):
            raise ErroDeDominio(f"Sala inexistente: {sala}")
        comeco = parse_horario(inicio)
        termino = parse_horario(fim)
        if termino <= comeco:
            raise ErroDeDominio(ERRO_INTERVALO)
        if (
            comeco.date() != termino.date()
            or comeco.time() < JANELA_INICIO
            or termino.time() > JANELA_FIM
        ):
            raise ErroDeDominio(ERRO_JANELA)
        if termino - comeco > DURACAO_MAXIMA:
            raise ErroDeDominio(ERRO_DURACAO)
        return comeco, termino

    def conflitos(self, sala: str, inicio: str, fim: str) -> list[dict]:
        comeco = parse_horario(inicio)
        termino = parse_horario(fim)
        achados: list[dict] = []
        for reserva in self.reservas:
            if reserva["sala"] != sala:
                continue
            r_inicio = parse_horario(reserva["inicio"])
            r_fim = parse_horario(reserva["fim"])
            if r_inicio < termino and comeco < r_fim:
                achados.append(
                    {
                        "id": reserva["id"],
                        "inicio": reserva["inicio"],
                        "fim": reserva["fim"],
                        "responsavel": reserva["responsavel"],
                    }
                )
        return achados

    def consultar_disponibilidade(self, sala: str, inicio: str, fim: str) -> dict:
        achados = self.conflitos(sala, inicio, fim)
        return {"sala": sala, "livre": not achados, "conflitos": achados}

    def calcular_alternativas(self, sala_pedida: str, inicio: str, fim: str) -> list[str]:
        pedida = self._por_id[sala_pedida]
        livres: list[dict] = []
        for sala in self.salas:
            if sala["id"] == sala_pedida:
                continue
            if sala["capacidade"] < pedida["capacidade"]:
                continue
            if self.conflitos(sala["id"], inicio, fim):
                continue
            livres.append(sala)
        livres.sort(key=lambda sala: (sala["capacidade"], sala["id"]))
        return [sala["id"] for sala in livres[:3]]

    def criar_reserva(self, sala: str, inicio: str, fim: str, responsavel: str) -> dict:
        reserva = {
            "id": self._proximo_id(),
            "sala": sala,
            "inicio": inicio,
            "fim": fim,
            "responsavel": responsavel,
        }
        self.reservas.append(reserva)
        return dict(reserva)

    def _proximo_id(self) -> str:
        maior = 0
        for reserva in self.reservas:
            achou = _PREFIXO_RESERVA.match(reserva["id"])
            if achou:
                maior = max(maior, int(achou.group(1)))
        return f"res-{maior + 1:04d}"
