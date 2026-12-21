"""Servidor MCP da Central de Salas (Streamable HTTP, porta 7301, endpoint /mcp).

Tres tools (listar_salas, consultar_disponibilidade, reservar_sala) e um resource
(politica://uso). O conflito de horario na reserva vira MRTR: a tool termina a
resposta com input_required, pedindo a escolha entre as salas alternativas, e o
requestState selado pelo SDK carrega tudo que o retry precisa.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from pydantic import BaseModel, Field, create_model

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORTA = int(os.environ.get("MCP_PORT", "7301"))

FUSO = timezone(timedelta(hours=-3))
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_ALTERNATIVAS = 3

# Validade do requestState: dentro da faixa de 5 a 30 minutos exigida.
VALIDADE_ESTADO_SEGUNDOS = 10 * 60

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"
MENSAGEM_ELICITATION = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."


def log(texto: str) -> None:
    print(texto, file=sys.stderr, flush=True)


# --- dados do dominio -------------------------------------------------------

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()

# Reservas em memoria: as do arquivo mais as criadas durante a execucao.
RESERVAS: list[dict[str, str]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))


def proximo_id_reserva() -> str:
    maior = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0)
    return f"res-{maior + 1:04d}"


# --- regras -------------------------------------------------------------------


def instante(valor: str) -> datetime:
    try:
        convertido = datetime.fromisoformat(valor)
    except ValueError as e:
        raise ToolError(f"Data invalida: {valor}") from e
    if convertido.tzinfo is None:
        convertido = convertido.replace(tzinfo=FUSO)
    return convertido.astimezone(FUSO)


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras de sala e de politica. Erro vira isError com a mensagem exata."""
    if sala not in SALAS_POR_ID:
        raise ToolError(f"Sala inexistente: {sala}")
    comeco, termino = instante(inicio), instante(fim)
    if termino <= comeco:
        raise ToolError(ERRO_INTERVALO)
    limite = datetime.combine(comeco.date(), FECHAMENTO, tzinfo=FUSO)
    if comeco.time() < ABERTURA or termino > limite:
        raise ToolError(ERRO_JANELA)
    if termino - comeco > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return comeco, termino


def conflitos(sala: str, comeco: datetime, termino: datetime) -> list[dict[str, str]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and instante(r["inicio"]) < termino and comeco < instante(r["fim"])
    ]


def alternativas(sala: str, comeco: datetime, termino: datetime) -> list[str]:
    """Salas livres no intervalo com capacidade >= a pedida, ate tres, por capacidade e id."""
    capacidade = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [
        s
        for s in SALAS
        if s["id"] != sala and s["capacidade"] >= capacidade and not conflitos(s["id"], comeco, termino)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:MAXIMO_ALTERNATIVAS]]


# --- contratos de saida ---------------------------------------------------------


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


def esquema_de_escolha(opcoes: list[str]) -> type[BaseModel]:
    """Schema plano da elicitation: uma propriedade sala restrita as alternativas, na ordem."""
    return create_model(
        "EscolhaDeSala",
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),
    )


# --- servidor -------------------------------------------------------------------


def seguranca_do_estado() -> RequestStateSecurity:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        raise SystemExit(
            "REQUEST_STATE_SECRET ausente ou curto (minimo 32 bytes). Gere com: "
            'python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return RequestStateSecurity(keys=[segredo], ttl=VALIDADE_ESTADO_SEGUNDOS)


async def registrar_request(ctx: Any, call_next: Any) -> Any:
    """Middleware: registra metodo, id e traceparent de cada request no stderr."""
    meta = (ctx.params or {}).get("_meta") or {}
    traceparent = meta.get("traceparent") if isinstance(meta, dict) else None
    nome = (ctx.params or {}).get("name") or (ctx.params or {}).get("uri") or ""
    log(f"[mcp] method={ctx.method} id={ctx.request_id} name={nome} traceparent={traceparent}")
    return await call_next(ctx)


servidor = MCPServer(
    "central-de-salas",
    version="1.0.0",
    request_state_security=seguranca_do_estado(),
    middleware=[registrar_request],
)


@servidor.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@servidor.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    comeco, termino = validar(sala, inicio, fim)
    ocupadas = conflitos(sala, comeco, termino)
    return Disponibilidade(
        sala=sala,
        livre=not ocupadas,
        conflitos=[ConflitoOut(id=r["id"], inicio=r["inicio"], fim=r["fim"], responsavel=r["responsavel"]) for r in ocupadas],
    )


class Recusa:
    """Resposta de recusa (decline/cancel) lida pelo proprio resolver no retry."""


def resposta_do_retry(ctx: Context[Any, Any]) -> Any:
    """A resposta que o cliente mandou no retry para a pergunta deste resolver, se houver."""
    chave = f"{escolha_de_sala.__module__}:{escolha_de_sala.__qualname__}"
    return (ctx.input_responses or {}).get(chave)


def escolha_de_sala(sala: str, inicio: str, fim: str, ctx: Context[Any, Any]) -> str | Recusa | Elicit[Any]:
    """Resolver da reserva: sala livre segue direto; ocupada pede a alternativa (MRTR).

    No retry, a resposta e conferida contra as alternativas calculadas agora, e nao
    contra a pergunta da rodada anterior: as reservas vivem em memoria e, depois de
    um restart, a lista pode ter mudado. Escolha que ainda esta livre e atende a
    regra conclui; recusa conclui sem reservar; qualquer outra coisa pergunta de novo.
    A integridade do requestState e o vinculo com os argumentos ja foram conferidos
    pelo SDK antes de a tool rodar.
    """
    comeco, termino = validar(sala, inicio, fim)
    if not conflitos(sala, comeco, termino):
        return sala
    opcoes = alternativas(sala, comeco, termino)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    resposta = resposta_do_retry(ctx)
    if resposta is not None:
        acao = getattr(resposta, "action", None)
        if acao in ("decline", "cancel"):
            return Recusa()
        escolhida = (getattr(resposta, "content", None) or {}).get("sala")
        if acao == "accept" and escolhida in opcoes:
            return escolhida
    return Elicit(MENSAGEM_ELICITATION, esquema_de_escolha(opcoes))


@servidor.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[
        AcceptedElicitation[Any] | DeclinedElicitation | CancelledElicitation | str,
        Resolve(escolha_de_sala),
    ],
) -> ReservaOut:
    # O resolver devolve um id de sala (livre, ou a alternativa escolhida no retry),
    # que o SDK entrega como aceite; ou uma Recusa. Declined/Cancelled e o aceite com
    # o formulario ainda podem vir do proprio SDK.
    dado = escolha.data if isinstance(escolha, AcceptedElicitation) else escolha
    if isinstance(dado, (Recusa, DeclinedElicitation, CancelledElicitation)):
        # decline ou cancel: conclui normalmente, sem reservar.
        return ReservaOut(reservado=False, motivo="recusado")
    sala_final = dado if isinstance(dado, str) else dado.sala
    reserva = {"id": proximo_id_reserva(), "sala": sala_final, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return ReservaOut(
        reserva=reserva["id"],
        sala=sala_final,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


@servidor.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


if __name__ == "__main__":
    log(f"[mcp] central-de-salas em http://{HOST}:{PORTA}/mcp (politica {POLITICA_VERSAO})")
    servidor.run(transport="streamable-http", host=HOST, port=PORTA)
