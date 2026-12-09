# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio. Dois processos Python:

- `servidor-mcp/server.py`: servidor MCP (SDK oficial `mcp==2.3.0`, revisao `2026-07-28`) em Streamable HTTP na porta `7301`, endpoint `/mcp`. Tools `listar_salas`, `consultar_disponibilidade`, `reservar_sala`, resource `politica://uso` e MRTR na reserva.
- `agente/agent.py`: agente sem LLM. Por dentro e host MCP (fala JSON-RPC por HTTP com o servidor). Por fora e servidor A2A v1.0 (binding JSON-RPC) na porta `7300`, com card em `/.well-known/agent-card.json` e endpoint em `/a2a`.

## Como rodar

Pre-requisitos: [uv](https://docs.astral.sh/uv/) e Python 3.10+ para o validador. O `uv` baixa o Python 3.12 do projeto sozinho. As versoes estao travadas em `pyproject.toml` e `uv.lock`.

```bash
git clone https://github.com/luizcalazans16/desafio-a2a-com-mcp.git
```

```bash
cd desafio-a2a-com-mcp && uv sync
```

O servidor MCP exige a chave de integridade do `requestState` em `REQUEST_STATE_SECRET` (no minimo 32 bytes; o processo se recusa a subir sem ela). Gere uma e exporte no terminal do servidor. Nunca commite o valor.

Terminal 1, servidor MCP (o stderr mostra `method`, `id` e `traceparent` de cada request):

```bash
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
uv run python servidor-mcp/server.py
```

Terminal 2, agente:

```bash
uv run python agente/agent.py
```

Terminal 3, validador (com os dois processos recem-iniciados):

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Para testar o `requestState` depois de reiniciar o servidor MCP, reinicie-o com o mesmo valor de `REQUEST_STATE_SECRET` (exporte o segredo uma vez e reutilize a variavel).

Variaveis opcionais, todas com o padrao exigido: `MCP_HOST`/`MCP_PORT` (`127.0.0.1`/`7301`), `AGENT_HOST`/`AGENT_PORT` (`127.0.0.1`/`7300`), `AGENT_PUBLIC_URL` (URL publicada no card) e `MCP_URL` (`http://127.0.0.1:7301/mcp`).

## Onde a ponte acontece

No agente, em [`chamar_reserva`](agente/agent.py:148). Quando o `tools/call` de `reservar_sala` volta com `resultType: input_required`, o agente pega a unica entrada de `inputRequests`, le o `enum` (ou `const`) do `requestedSchema`, guarda em `PAUSAS[task_id]` a chave, as opcoes, o `requestState` opaco e os parametros originais, e coloca a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem `alternativas: ...` ([agent.py:157](agente/agent.py:157)). Nada disso sai pelo A2A: `PAUSAS` fica fora do objeto Task que e serializado.

A volta acontece em [`continuar`](agente/agent.py:228): o `SendMessage` com `taskId` e `escolha=<id>` vira `inputResponses` com a mesma chave (`accept` com `content.sala`, ou `decline` para `escolha=recusar`), e o agente repete o mesmo `tools/call` com o `requestState` ecoado sem modificacao. O id JSON-RPC sai de um contador do cliente MCP, entao o retry sempre tem id novo. Escolha fora do `enum` nao chega ao servidor: a Task continua em `TASK_STATE_INPUT_REQUIRED` e repete a lista.

No servidor, o MRTR e o resolver [`escolha_de_sala`](servidor-mcp/server.py:118): ele valida o pedido e, so quando ha conflito, devolve um `Elicit` com o `enum` das alternativas. O SDK transforma isso no `input_required`, sela o `requestState` e, no retry, injeta a resposta na tool. Sem alternativas, o resolver levanta o erro `Sem alternativas disponiveis no intervalo`. Recusa (`decline`/`cancel`) conclui com `reservado: false` e `motivo: recusado`.

O `traceparent` do header A2A e propagado no `_meta` de todo request MCP da Task, com o mesmo trace-id e span-id novo.

## Decisoes tecnicas

- **Protecao do `requestState`**: o `RequestStateSecurity` do SDK com `keys=[REQUEST_STATE_SECRET]` ([server.py:152](servidor-mcp/server.py:152)). E AEAD (AES-256-GCM, chave derivada por HKDF do segredo): o token e cifrado e autenticado. O envelope liga o token a tool e a um digest dos argumentos, entao adulterar o token ou reenviar argumentos diferentes no retry e rejeitado com `-32602` (o validador confere as duas coisas). Nao ha segredo no codigo; sem a variavel o processo nao sobe.
- **Validade**: 10 minutos (`ttl=600`), dentro da faixa de 5 a 30.
- **Sem estado no servidor entre rounds**: tudo que o retry precisa vem no proprio request (argumentos, `inputResponses`, `requestState`). O resolver roda de novo, recalcula as alternativas e o SDK confere que a pergunta e a mesma que foi respondida. Por isso o retry funciona depois de reiniciar o servidor (com o mesmo segredo). As reservas ficam em memoria e somem no restart, como o enunciado permite.
- **Estado das Tasks**: em memoria no processo do agente. `TASKS` guarda o objeto publico (id, contextId, status, history, artifacts); `PAUSAS` guarda, por Task, o que e privado da ponte (`requestState`, chave, opcoes, argumentos). Cada Task pausada tem a sua entrada, entao duas pausas simultaneas nao se misturam.
- **Cliente MCP sem SDK**: o agente fala JSON-RPC cru por HTTP (`httpx2`) para enxergar o `input_required` sem callback de elicitation, que responderia sozinho e nunca pausaria a Task. Cada request leva `protocolVersion`, `clientInfo`, `clientCapabilities` (`{"elicitation": {"form": {}}}`) e `traceparent` no `_meta`, e os headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name`. A cada Task ele faz `tools/list` (confere que `reservar_sala` existe) e le `politica://uso` para extrair a versao da primeira linha, que vai no artifact.
- **Erros A2A**: `SendMessage` para Task terminal ou que nao espera resposta devolve `-32004`; Task desconhecida, `-32001`.
- **Determinismo**: sem LLM; pedido em formato fixo, parse por regex. Nenhum SDK de provedor de LLM nas dependencias.

## Saida do validador

Execucao com os dois processos recem-iniciados:

```
trace-id desta execucao: f5b5b3bb5c124e189155c6332973ec84
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
