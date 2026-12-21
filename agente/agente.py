"""Agente Central de Salas: host MCP por dentro, servidor A2A v1.0 por fora (porta 7300).

Por fora: Agent Card em /.well-known/agent-card.json e JSON-RPC 2.0 em /a2a
(SendMessage e GetTask). Por dentro: um cliente MCP do SDK oficial que descobre
as tools do servidor de salas, le a politica e chama reservar_sala.

A ponte: quando o servidor MCP responde input_required, a Task vai para
TASK_STATE_INPUT_REQUIRED e o requestState fica guardado, opaco, ligado a ela.
A continuacao escolha=<sala> repete o tools/call com id novo, levando
inputResponses e o requestState sem modificacao.

Sem LLM: o pedido tem formato fixo e a decisao e por regra.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sys
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import (
    CallToolResult,
    ElicitationCapability,
    FormElicitationCapability,
    Implementation,
    InputRequiredResult,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL", f"http://{HOST}:{PORTA}")
URL_MCP = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

VERSAO_MCP = "2026-07-28"
TOOL_RESERVA = "reservar_sala"
URI_POLITICA = "politica://uso"

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
TERMINAIS = {COMPLETED, CANCELED, FAILED}

# Codigos JSON-RPC: os gerais da especificacao e os do A2A v1.0.
ERRO_PARSE = -32700
ERRO_REQUEST_INVALIDO = -32600
ERRO_METODO_INEXISTENTE = -32601
ERRO_PARAMS_INVALIDOS = -32602
ERRO_TASK_INEXISTENTE = -32001
ERRO_OPERACAO_NAO_SUPORTADA = -32004

FORMATO_PEDIDO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
PADRAO_PEDIDO = re.compile(
    r"^reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>.+?)\s*$"
)
PADRAO_ESCOLHA = re.compile(r"^escolha=(?P<valor>\S+)\s*$")
PADRAO_TRACEPARENT = re.compile(r"^00-(?P<trace>[0-9a-f]{32})-[0-9a-f]{16}-(?P<flags>[0-9a-f]{2})$")

CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [
        {"url": f"{URL_PUBLICA}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
    ],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


def log(texto: str) -> None:
    print(texto, file=sys.stderr, flush=True)


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


# --- estado das Tasks --------------------------------------------------------
#
# TASKS guarda o que o cliente A2A ve (id, contextId, status, history, artifacts).
# PAUSAS guarda, fora da Task publica, o que a retomada precisa: o requestState
# opaco, a chave do inputRequests, as alternativas oferecidas e os argumentos
# originais. Nada de PAUSAS sai em resposta A2A.

TASKS: dict[str, dict[str, Any]] = {}
PAUSAS: dict[str, dict[str, Any]] = {}
TRACES: dict[str, tuple[str, str]] = {}


def mensagem_do_agente(task: dict[str, Any], texto: str) -> dict[str, Any]:
    return {
        "messageId": novo_id("msg"),
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task["id"],
        "contextId": task["contextId"],
    }


def mudar_estado(task: dict[str, Any], estado: str, texto: str | None = None) -> None:
    status: dict[str, Any] = {"state": estado}
    if texto is not None:
        mensagem = mensagem_do_agente(task, texto)
        task["history"].append(mensagem)
        status["message"] = mensagem
    task["status"] = status
    log(f"[a2a] task={task['id']} estado={estado}" + (f" msg={texto!r}" if texto else ""))


# --- trace context -----------------------------------------------------------


def trace_da_task(task_id: str, cabecalho: str | None) -> None:
    """Guarda o trace-id da Task: o do primeiro traceparent valido que chegar."""
    if task_id in TRACES or not cabecalho:
        return
    casou = PADRAO_TRACEPARENT.match(cabecalho.strip().lower())
    if casou:
        TRACES[task_id] = (casou["trace"], casou["flags"])


def meta_da_task(task_id: str) -> dict[str, Any] | None:
    """traceparent com o mesmo trace-id da Task e span-id novo a cada request MCP."""
    if task_id not in TRACES:
        return None
    trace, flags = TRACES[task_id]
    return {"traceparent": f"00-{trace}-{secrets.token_hex(8)}-{flags}"}


# --- host MCP ----------------------------------------------------------------


async def elicitation_nunca_respondida(*_: Any) -> Any:
    """Guarda do callback: o SDK so declara a capability de elicitation com um callback.

    O agente nunca usa o laco automatico do SDK (que chamaria este callback e
    responderia sozinho): ele pede o input_required cru e devolve a pergunta ao
    cliente A2A. Se isto for chamado, algo saiu do desenho, e falha alto.
    """
    raise RuntimeError("o agente nao responde elicitation sozinho: a pergunta vai para o cliente A2A")


class HostMCP:
    """Um cliente MCP vivo entre chamadas; cada request leva o proprio _meta."""

    def __init__(self) -> None:
        self.cliente = Client(
            URL_MCP,
            mode=VERSAO_MCP,
            cache=None,
            client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
            elicitation_callback=elicitation_nunca_respondida,
            elicitation_capabilities=ElicitationCapability(form=FormElicitationCapability()),
        )

    async def __aenter__(self) -> HostMCP:
        await self.cliente.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.cliente.__aexit__(*exc)

    async def descobrir(self, task_id: str) -> tuple[set[str], str]:
        """tools/list e leitura da politica antes de qualquer tools/call da Task."""
        lista = await self.cliente.list_tools(meta=meta_da_task(task_id))
        tools = {t.name for t in lista.tools}
        recurso = await self.cliente.read_resource(URI_POLITICA, meta=meta_da_task(task_id))
        texto = "".join(getattr(c, "text", "") for c in recurso.contents)
        primeira = texto.splitlines()[0] if texto else ""
        versao = primeira.split(":", 1)[1].strip() if primeira.startswith("versao:") else ""
        return tools, versao

    async def reservar(
        self,
        task_id: str,
        argumentos: dict[str, str],
        respostas: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        return await self.cliente.session.call_tool(
            TOOL_RESERVA,
            argumentos,
            input_responses=respostas,
            request_state=request_state,
            meta=meta_da_task(task_id),
            allow_input_required=True,
        )


HOST_MCP: HostMCP | None = None


# --- a ponte -----------------------------------------------------------------


def texto_do_resultado(resultado: CallToolResult) -> str:
    return " ".join(getattr(c, "text", "") for c in resultado.content).strip()


def alternativas_da_elicitation(pedido: Any) -> list[str]:
    """Le as alternativas do schema da elicitation, na ordem do enum (ou const, com uma so)."""
    esquema = pedido.params.requested_schema
    campo = (esquema.get("properties") or {}).get("sala") or {}
    if "enum" in campo:
        return list(campo["enum"])
    if "const" in campo:
        return [campo["const"]]
    return []


async def tratar_resultado(task: dict[str, Any], resultado: CallToolResult | InputRequiredResult) -> None:
    """Traduz a resposta do servidor MCP para o estado da Task."""
    task_id = task["id"]
    pausa = PAUSAS.get(task_id, {})
    if isinstance(resultado, InputRequiredResult):
        # input_required do MCP -> TASK_STATE_INPUT_REQUIRED do A2A.
        pedidos = resultado.input_requests or {}
        chave, pedido = next(iter(pedidos.items()))
        opcoes = alternativas_da_elicitation(pedido)
        PAUSAS[task_id] = {
            **pausa,
            "chave": chave,
            "request_state": resultado.request_state,
            "opcoes": opcoes,
        }
        mudar_estado(task, INPUT_REQUIRED, "alternativas: " + ", ".join(opcoes))
        return

    PAUSAS.pop(task_id, None)
    if resultado.is_error:
        mudar_estado(task, FAILED, texto_do_resultado(resultado))
        return
    dados = resultado.structured_content or {}
    if not dados.get("reservado", False):
        mudar_estado(task, CANCELED, "Reserva recusada: nenhuma sala foi reservada.")
        return
    reserva = {
        "reserva": dados.get("reserva"),
        "sala": dados.get("sala"),
        "inicio": dados.get("inicio"),
        "fim": dados.get("fim"),
        "responsavel": dados.get("responsavel"),
        "politica": pausa.get("politica"),
    }
    task["artifacts"].append({"artifactId": novo_id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva)}]})
    mudar_estado(task, COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")


def falhar_por_excecao(task: dict[str, Any], erro: Exception) -> None:
    """Erro de protocolo do MCP (ou falha de rede) termina a Task em FAILED."""
    PAUSAS.pop(task["id"], None)
    if isinstance(erro, MCPError):
        mudar_estado(task, FAILED, erro.error.message)
    else:
        log(f"[a2a] task={task['id']} falha inesperada: {erro!r}")
        mudar_estado(task, FAILED, "Falha ao falar com o servidor de salas")


async def abrir_task(mensagem: dict[str, Any], texto: str, traceparent: str | None) -> dict[str, Any]:
    task = {
        "id": novo_id("task"),
        "contextId": novo_id("ctx"),
        "status": {"state": SUBMITTED},
        "history": [mensagem],
        "artifacts": [],
    }
    TASKS[task["id"]] = task
    trace_da_task(task["id"], traceparent)
    log(f"[a2a] task={task['id']} estado={SUBMITTED}")

    pedido = PADRAO_PEDIDO.match(texto)
    if not pedido:
        mudar_estado(task, FAILED, f"Pedido invalido: use {FORMATO_PEDIDO}")
        return task

    mudar_estado(task, WORKING)
    argumentos = pedido.groupdict()
    assert HOST_MCP is not None
    try:
        tools, politica = await HOST_MCP.descobrir(task["id"])
        if TOOL_RESERVA not in tools:
            mudar_estado(task, FAILED, f"O servidor MCP nao oferece a tool {TOOL_RESERVA}")
            return task
        PAUSAS[task["id"]] = {"argumentos": argumentos, "politica": politica}
        resultado = await HOST_MCP.reservar(task["id"], argumentos)
    except Exception as e:
        falhar_por_excecao(task, e)
        return task
    await tratar_resultado(task, resultado)
    return task


async def continuar_task(task: dict[str, Any], mensagem: dict[str, Any], texto: str, traceparent: str | None) -> dict[str, Any]:
    task["history"].append(mensagem)
    trace_da_task(task["id"], traceparent)
    pausa = PAUSAS[task["id"]]
    escolha = PADRAO_ESCOLHA.match(texto)
    valor = escolha["valor"] if escolha else None

    if valor == "recusar":
        resposta: dict[str, Any] = {"action": "decline"}
    elif valor in pausa["opcoes"]:
        resposta = {"action": "accept", "content": {"sala": valor}}
    else:
        # Escolha fora do enum: a Task segue pausada e a lista e repetida.
        mudar_estado(task, INPUT_REQUIRED, "alternativas: " + ", ".join(pausa["opcoes"]))
        return task

    mudar_estado(task, WORKING)
    assert HOST_MCP is not None
    try:
        # Retry: o SDK emite um id JSON-RPC novo; inputResponses com a mesma chave
        # e o requestState ecoado como chegou.
        resultado = await HOST_MCP.reservar(
            task["id"], pausa["argumentos"], {pausa["chave"]: resposta}, pausa["request_state"]
        )
    except Exception as e:
        falhar_por_excecao(task, e)
        return task
    await tratar_resultado(task, resultado)
    return task


# --- JSON-RPC ------------------------------------------------------------------


class ErroRPC(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


def texto_da_mensagem(mensagem: dict[str, Any]) -> str:
    return " ".join(p.get("text", "") for p in mensagem.get("parts") or [] if isinstance(p, dict)).strip()


async def send_message(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    mensagem = params.get("message")
    if not isinstance(mensagem, dict):
        raise ErroRPC(ERRO_PARAMS_INVALIDOS, "params.message e obrigatorio")
    texto = texto_da_mensagem(mensagem)
    task_id = mensagem.get("taskId")
    if not task_id:
        return {"task": await abrir_task(mensagem, texto, traceparent)}
    task = TASKS.get(task_id)
    if task is None:
        raise ErroRPC(ERRO_TASK_INEXISTENTE, f"Task nao encontrada: {task_id}")
    estado = task["status"]["state"]
    if estado in TERMINAIS:
        raise ErroRPC(ERRO_OPERACAO_NAO_SUPORTADA, f"Task {task_id} esta em estado terminal ({estado})")
    if estado != INPUT_REQUIRED:
        raise ErroRPC(ERRO_OPERACAO_NAO_SUPORTADA, f"Task {task_id} nao esta aguardando resposta ({estado})")
    return {"task": await continuar_task(task, mensagem, texto, traceparent)}


async def get_task(params: dict[str, Any]) -> dict[str, Any]:
    task = TASKS.get(params.get("id") or "")
    if task is None:
        raise ErroRPC(ERRO_TASK_INEXISTENTE, f"Task nao encontrada: {params.get('id')}")
    return {"task": task}


def resposta_rpc(id_rpc: Any, *, resultado: Any = None, erro: ErroRPC | None = None) -> JSONResponse:
    corpo: dict[str, Any] = {"jsonrpc": "2.0", "id": id_rpc}
    if erro is not None:
        corpo["error"] = {"code": erro.codigo, "message": erro.mensagem}
    else:
        corpo["result"] = resultado
    return JSONResponse(corpo)


async def endpoint_a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return resposta_rpc(None, erro=ErroRPC(ERRO_PARSE, "JSON invalido"))
    if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or not isinstance(corpo.get("method"), str):
        return resposta_rpc(corpo.get("id") if isinstance(corpo, dict) else None, erro=ErroRPC(ERRO_REQUEST_INVALIDO, "request JSON-RPC invalido"))
    id_rpc, metodo = corpo.get("id"), corpo["method"]
    params = corpo.get("params") or {}
    traceparent = request.headers.get("traceparent")
    log(f"[a2a] method={metodo} id={id_rpc} traceparent={traceparent}")
    try:
        if metodo == "SendMessage":
            return resposta_rpc(id_rpc, resultado=await send_message(params, traceparent))
        if metodo == "GetTask":
            return resposta_rpc(id_rpc, resultado=await get_task(params))
        raise ErroRPC(ERRO_METODO_INEXISTENTE, f"Metodo nao suportado: {metodo}")
    except ErroRPC as e:
        return resposta_rpc(id_rpc, erro=e)


async def agent_card(_: Request) -> JSONResponse:
    return JSONResponse(CARD)


@contextlib.asynccontextmanager
async def ciclo_de_vida(_: Starlette) -> AsyncIterator[None]:
    global HOST_MCP
    async with HostMCP() as host:
        HOST_MCP = host
        log(f"[a2a] central-de-salas em {URL_PUBLICA} (MCP em {URL_MCP})")
        yield
    HOST_MCP = None


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", endpoint_a2a, methods=["POST"]),
    ],
    lifespan=ciclo_de_vida,
)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
