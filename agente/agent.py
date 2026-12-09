"""Agente Central de Salas: host MCP por dentro, servidor A2A (JSON-RPC, v1.0) por fora.

Sem LLM: o pedido chega em formato fixo e a decisao e por regra.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import secrets
import sys
from typing import Any

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

PROTOCOLO_MCP = "2026-07-28"
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGENT_PORT", "7300"))
PUBLIC_URL = os.environ.get("AGENT_PUBLIC_URL", f"http://{HOST}:{PORT}")

TERMINAIS = {"TASK_STATE_COMPLETED", "TASK_STATE_CANCELED", "TASK_STATE_FAILED", "TASK_STATE_REJECTED"}

# Codigos de erro do A2A v1.0 (binding JSON-RPC)
TASK_NOT_FOUND = -32001
UNSUPPORTED_OPERATION = -32004


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


# ---------- cliente MCP (stateless: tudo o que o servidor precisa vai em cada request) ----------

class ClienteMCP:
    def __init__(self, url: str) -> None:
        self.url = url
        self.http = httpx2.AsyncClient(timeout=30)
        self._ids = itertools.count(1)  # todo request, inclusive o retry, ganha id novo

    async def rpc(self, method: str, params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO_MCP,
            "io.modelcontextprotocol/clientInfo": {"name": "agente-central-de-salas", "version": "1.0.0"},
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
        }
        if traceparent:
            meta["traceparent"] = traceparent
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO_MCP,
            "Mcp-Method": method,
        }
        if method == "tools/call":
            headers["Mcp-Name"] = params["name"]
        elif method == "resources/read":
            headers["Mcp-Name"] = params["uri"]
        corpo = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": {**params, "_meta": meta}}
        r = await self.http.post(self.url, json=corpo, headers=headers)
        return r.json()


MCP = ClienteMCP(MCP_URL)


def span_de(trace_id: str | None) -> str | None:
    """Mesmo trace-id do cliente A2A, span-id novo por request MCP."""
    return f"00-{trace_id}-{secrets.token_hex(8)}-01" if trace_id else None


def trace_id_de(header: str | None) -> str | None:
    m = re.fullmatch(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}", (header or "").strip())
    return m.group(1) if m else None


# ---------- estado das Tasks (em memoria, por processo) ----------

TASKS: dict[str, dict[str, Any]] = {}
# O que nao pode sair pelo A2A: requestState, chave do inputRequests, args do tools/call.
PAUSAS: dict[str, dict[str, Any]] = {}
TRACES: dict[str, str | None] = {}


def mensagem_agente(task: dict[str, Any], texto: str) -> dict[str, Any]:
    return {
        "messageId": novo_id("msg"),
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task["id"],
        "contextId": task["contextId"],
    }


def transitar(task: dict[str, Any], estado: str, texto: str | None = None) -> None:
    status: dict[str, Any] = {"state": estado}
    if texto is not None:
        msg = mensagem_agente(task, texto)
        status["message"] = msg
        task["history"].append(msg)
    task["status"] = status


def texto_da(mensagem: dict[str, Any]) -> str:
    return " ".join(p.get("text", "") for p in mensagem.get("parts") or []).strip()


PEDIDO = re.compile(r"^reservar\s+(.+)$")


def parse_pedido(texto: str) -> dict[str, str] | None:
    m = PEDIDO.match(texto)
    if not m:
        return None
    campos = dict(par.split("=", 1) for par in m.group(1).split() if "=" in par)
    if set(campos) != {"sala", "inicio", "fim", "responsavel"}:
        return None
    return campos


# ---------- a ponte ----------

async def descobrir(trace: str | None) -> str:
    """tools/list e resources/read a cada Task: nada de lista fixa nem sessao."""
    lista = await MCP.rpc("tools/list", {}, span_de(trace))
    nomes = {t["name"] for t in (lista.get("result") or {}).get("tools", [])}
    if "reservar_sala" not in nomes:
        raise RuntimeError("o servidor MCP nao expoe reservar_sala")
    leitura = await MCP.rpc("resources/read", {"uri": "politica://uso"}, span_de(trace))
    texto = ((leitura.get("result") or {}).get("contents") or [{}])[0].get("text", "")
    primeira = texto.splitlines()[0] if texto else ""
    if not primeira.startswith("versao:"):
        raise RuntimeError("politica://uso sem a linha de versao")
    return primeira.split(":", 1)[1].strip()


async def chamar_reserva(task: dict[str, Any], params: dict[str, Any], politica: str) -> None:
    """Um tools/call de reservar_sala e a traducao do resultado em estado de Task."""
    resposta = await MCP.rpc("tools/call", params, span_de(TRACES.get(task["id"])))
    if "error" in resposta:
        transitar(task, "TASK_STATE_FAILED", resposta["error"].get("message", "erro do servidor MCP"))
        return
    resultado = resposta.get("result") or {}

    if resultado.get("resultType") == "input_required":
        # input_required do MCP -> TASK_STATE_INPUT_REQUIRED do A2A
        (chave, pedido), *_ = resultado["inputRequests"].items()
        campo = pedido["params"]["requestedSchema"]["properties"]["sala"]
        opcoes = campo.get("enum") or [campo["const"]]
        PAUSAS[task["id"]] = {
            "chave": chave,
            "opcoes": opcoes,
            "requestState": resultado["requestState"],  # opaco: guardado e ecoado, nunca aberto
            "params": {"name": params["name"], "arguments": params["arguments"]},
            "politica": politica,
        }
        transitar(task, "TASK_STATE_INPUT_REQUIRED", "alternativas: " + ", ".join(opcoes))
        return

    PAUSAS.pop(task["id"], None)
    texto = " ".join(c.get("text", "") for c in resultado.get("content") or [])
    if resultado.get("isError"):
        transitar(task, "TASK_STATE_FAILED", texto)
        return
    dados = resultado.get("structuredContent") or {}
    if not dados.get("reservado"):
        transitar(task, "TASK_STATE_CANCELED", f"Reserva nao realizada: {dados.get('motivo') or 'recusado'}.")
        return
    reserva = {k: dados.get(k) for k in ("reserva", "sala", "inicio", "fim", "responsavel")}
    reserva["politica"] = politica
    task["artifacts"].append({"artifactId": novo_id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva)}]})
    transitar(task, "TASK_STATE_COMPLETED", f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")


async def nova_task(mensagem: dict[str, Any], trace: str | None) -> dict[str, Any]:
    task = {
        "id": novo_id("task"),
        "contextId": mensagem.get("contextId") or novo_id("ctx"),
        "status": {"state": "TASK_STATE_SUBMITTED"},
        "history": [mensagem],
        "artifacts": [],
    }
    TASKS[task["id"]] = task
    TRACES[task["id"]] = trace
    transitar(task, "TASK_STATE_WORKING")

    pedido = parse_pedido(texto_da(mensagem))
    if pedido is None:
        transitar(task, "TASK_STATE_FAILED",
                  "Pedido invalido: use reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>")
        return task
    try:
        politica = await descobrir(trace)
    except Exception as e:  # servidor MCP fora do ar ou contrato quebrado
        transitar(task, "TASK_STATE_FAILED", f"Falha ao falar com o servidor MCP: {e}")
        return task
    await chamar_reserva(task, {"name": "reservar_sala", "arguments": pedido}, politica)
    return task


async def continuar(task: dict[str, Any], mensagem: dict[str, Any], trace: str | None) -> dict[str, Any]:
    task["history"].append(mensagem)
    if trace:
        TRACES[task["id"]] = trace
    pausa = PAUSAS[task["id"]]
    m = re.fullmatch(r"escolha=(\S+)", texto_da(mensagem))
    valor = m.group(1) if m else None
    if valor == "recusar":
        resposta = {"action": "decline"}
    elif valor in pausa["opcoes"]:
        resposta = {"action": "accept", "content": {"sala": valor}}
    else:
        transitar(task, "TASK_STATE_INPUT_REQUIRED", "alternativas: " + ", ".join(pausa["opcoes"]))
        return task

    transitar(task, "TASK_STATE_WORKING")
    # O retry: mesmo tools/call, id novo, inputResponses com a mesma chave e requestState ecoado
    params = {
        **pausa["params"],
        "inputResponses": {pausa["chave"]: resposta},
        "requestState": pausa["requestState"],
    }
    await chamar_reserva(task, params, pausa["politica"])
    return task


# ---------- A2A: JSON-RPC ----------

def erro(id_: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


async def a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except Exception:
        return erro(None, -32700, "Parse error")
    id_, metodo, params = corpo.get("id"), corpo.get("method"), corpo.get("params") or {}
    trace = trace_id_de(request.headers.get("traceparent"))
    log(f"[a2a] method={metodo} id={id_} traceparent={request.headers.get('traceparent', '-')}")

    if metodo == "GetTask":
        task = TASKS.get(params.get("id"))
        if task is None:
            return erro(id_, TASK_NOT_FOUND, "Task nao encontrada")
        return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": {"task": task}})

    if metodo == "SendMessage":
        mensagem = params.get("message")
        if not isinstance(mensagem, dict) or not mensagem.get("parts"):
            return erro(id_, -32602, "params.message com parts e obrigatorio")
        task_id = mensagem.get("taskId")
        if not task_id:
            task = await nova_task(mensagem, trace)
        else:
            task = TASKS.get(task_id)
            if task is None:
                return erro(id_, TASK_NOT_FOUND, "Task nao encontrada")
            estado = task["status"]["state"]
            if estado in TERMINAIS:
                return erro(id_, UNSUPPORTED_OPERATION, f"Task em estado terminal ({estado}) nao aceita mensagens")
            if estado != "TASK_STATE_INPUT_REQUIRED":
                return erro(id_, UNSUPPORTED_OPERATION, f"Task em {estado} nao espera resposta")
            task = await continuar(task, mensagem, trace)
        return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": {"task": task}})

    return erro(id_, -32601, f"Metodo nao suportado: {metodo}")


CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [{"url": f"{PUBLIC_URL}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [{
        "id": "reservar-sala",
        "name": "Reservar sala",
        "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
        "tags": ["salas", "agenda"],
        "inputModes": ["text/plain"],
        "outputModes": ["text/plain"],
        "examples": ["reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"],
    }],
}


async def card(_: Request) -> JSONResponse:
    return JSONResponse(CARD)


app = Starlette(routes=[
    Route("/.well-known/agent-card.json", card, methods=["GET"]),
    Route("/a2a", a2a, methods=["POST"]),
])

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
