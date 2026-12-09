"""Servidor MCP da Central de Salas (Streamable HTTP, revisao 2026-07-28)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity
from pydantic import BaseModel, Field, create_model

DADOS = Path(__file__).resolve().parent.parent / "dados"
SAO_PAULO = timezone(timedelta(hours=-3))
POLITICA_URI = "politica://uso"

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text())
POR_ID = {s["id"]: s for s in SALAS}
# shortcut: reservas so em memoria, somem no restart (o enunciado permite)
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text())
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text()
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ---------- dominio ----------

def _ts(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError as e:
        raise ToolError(f"Data invalida: {valor}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SAO_PAULO)
    return dt.astimezone(SAO_PAULO)


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    if sala not in POR_ID:
        raise ToolError(f"Sala inexistente: {sala}")
    ini, fi = _ts(inicio), _ts(fim)
    if fi <= ini:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio")
    abre = ini.replace(hour=8, minute=0, second=0, microsecond=0)
    fecha = ini.replace(hour=20, minute=0, second=0, microsecond=0)
    if ini < abre or fi > fecha:
        raise ToolError("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
    if fi - ini > timedelta(hours=2):
        raise ToolError("Duracao acima do limite: a politica permite no maximo 2 horas")
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [r for r in RESERVAS if r["sala"] == sala and _ts(r["inicio"]) < fi and ini < _ts(r["fim"])]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    cap = POR_ID[sala]["capacidade"]
    livres = [s for s in SALAS if s["id"] != sala and s["capacidade"] >= cap and not conflitos(s["id"], ini, fi)]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:3]]


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict[str, Any]:
    reserva = {"id": f"res-{len(RESERVAS) + 1:04d}", "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return reserva


# ---------- schemas de saida ----------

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


# ---------- MRTR ----------

def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[BaseModel] | None:
    """Pergunta a sala alternativa so quando ha conflito. Roda de novo a cada round."""
    ini, fi = validar(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return None
    alts = alternativas(sala, ini, fi)
    if not alts:
        raise ToolError("Sem alternativas disponiveis no intervalo")
    Escolha = create_model(
        "Escolha",
        sala=(Literal[tuple(alts)], Field(title="Sala", description="Sala alternativa escolhida")),
    )
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", Escolha)


# ---------- servidor ----------

def _segredo() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        raise SystemExit("REQUEST_STATE_SECRET ausente ou curto: gere com python3 -c \"import secrets; print(secrets.token_hex(32))\"")
    return segredo


async def log_requests(ctx, call_next):
    meta = (ctx.params or {}).get("_meta") or {}
    log(f"[mcp] method={ctx.method} id={ctx.request_id} traceparent={meta.get('traceparent', '-')}")
    return await call_next(ctx)


mcp = MCPServer(
    "central-de-salas",
    version="1.0.0",
    # AES-256-GCM (AEAD) com chave derivada do segredo; 10 min de validade
    request_state_security=RequestStateSecurity(keys=[_segredo()], ttl=600),
    middleware=[log_requests],
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    em_conflito = [ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in conflitos(sala, ini, fi)]
    return Disponibilidade(sala=sala, livre=not em_conflito, conflitos=em_conflito)


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[BaseModel], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if not isinstance(escolha, AcceptedElicitation):
        return ReservaOut(reservado=False, motivo="recusado")
    destino = escolha.data.sala if escolha.data is not None else sala
    ini, fi = validar(destino, inicio, fim)
    if conflitos(destino, ini, fi):
        raise ToolError(f"Sala ocupada no intervalo: {destino}")
    r = criar_reserva(destino, inicio, fim, responsavel)
    return ReservaOut(reserva=r["id"], sala=destino, inicio=inicio, fim=fim, responsavel=responsavel, politica=POLITICA_VERSAO)


@mcp.resource(POLITICA_URI, name="politica-de-uso", mime_type="text/markdown")
def politica() -> str:
    return POLITICA_TEXTO


if __name__ == "__main__":
    mcp.run(
        "streamable-http",
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "7301")),
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )
