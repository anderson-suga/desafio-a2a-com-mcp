# A Ponte — Central de Salas (A2A v1.0 + MCP 2026-07-28)

Dois processos independentes que conversam só por HTTP: um **servidor MCP**
(porta `7301`, Streamable HTTP stateless) com as regras de reserva de salas, e um
**agente A2A v1.0** (porta `7300`) que hospeda esse MCP por dentro e traduz o
ciclo `input_required` da ferramenta para o estado `TASK_STATE_INPUT_REQUIRED`
da Task.

## 1. Como rodar

A partir de um clone limpo (Python `>= 3.11` — testado com `3.14.11` no sistema e `3.14.6` no `.venv` do `uv` — e `uv`):

```bash
# 1. Instalar as dependencias travadas
uv sync

# 2. Gerar o segredo do requestState (nunca fixe nem commite o valor)
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

# 3. Terminal 1 — servidor MCP
uv run servidor-mcp/servidor.py

# 4. Terminal 2 — agente A2A
uv run agente/agente.py

# 5. Terminal 3 — validador oficial
#    (reinicie os dois processos antes de cada execucao: as reservas ficam em
#     memoria e alteram o resultado da execucao seguinte)
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

O servidor MCP recusa subir se `REQUEST_STATE_SECRET` estiver ausente ou tiver
menos de 32 bytes. As outras variaveis sao opcionais: `MCP_HOST`/`MCP_PORTA`
(`127.0.0.1:7301`), `AGENTE_HOST`/`AGENTE_PORTA` (`127.0.0.1:7300`), `MCP_URL`
(`http://127.0.0.1:7301/mcp`) e `AGENTE_URL_PUBLICA`
(`http://127.0.0.1:7300/a2a`).

### Teste manual com `curl`

```bash
# Agent Card
curl -s http://localhost:7300/.well-known/agent-card.json | python3 -m json.tool

# Reserva com conflito (a Task para em TASK_STATE_INPUT_REQUIRED)
curl -s http://localhost:7300/a2a \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":"1","method":"SendMessage","params":{"message":{
         "messageId":"msg-1","role":"ROLE_USER",
         "parts":[{"text":"reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"}]}}}'

# Continuacao: enviar "escolha=sala-mirante" (ou "escolha=recusar") com o taskId
# devolvido acima em message.taskId
```

## 2. Onde a ponte acontece

Toda a traducao vive em `agente/ponte.py`. Na abertura de uma nova Task,
`Ponte._abrir` emite `TASK_STATE_SUBMITTED` e `TASK_STATE_WORKING` via
`Ponte._transitar` (`agente/ponte.py:390`) antes de chamar o servidor MCP. Na
**ida**, `Ponte._pausar` (`agente/ponte.py:322`) le a entrada unica de
`inputRequests` do resultado `input_required` da tool, guarda a `Pausa`
(incluindo o `requestState` opaco) em `Ponte.pausas`, fora de qualquer campo da
Task, e publica `TASK_STATE_INPUT_REQUIRED` com a linha `alternativas: ...`
(`agente/ponte.py:376`). Na **volta**, `Ponte._continuar`
(`agente/ponte.py:185`) interpreta `escolha=<id>`, transita a Task para
`TASK_STATE_WORKING` e chama o MCP de novo com `inputResponses` e o
`requestState` ecoado byte a byte (`agente/ponte.py:223-224`); no servidor, o
`RequestStateBoundary` do SDK dessela o estado antes de a tool rodar, e
`_retomar` (`servidor-mcp/servidor.py:216`) le exclusivamente os valores selados
— pedido e alternativas — para concluir, recusar ou reperguntar. Quem sela o
`requestState` e o proprio servidor, em `_montar_input_required`
(`servidor-mcp/servidor.py:89`), via politica configurada em
`servidor-mcp/estado.py` (`montar_seguranca`).

## 3. Decisoes tecnicas

- **Protecao do `requestState`:** `RequestStateSecurity` do SDK
  (`mcp/server/request_state.py`), com codec AES-256-GCM sobre chave derivada por
  HKDF-SHA256 de `REQUEST_STATE_SECRET` (minimo de 32 bytes, lido em
  `servidor-mcp/estado.py` e exigido no boot). O boundary ainda vincula o token a
  `method` + `name` + hash dos `arguments` e recusa adulteracao com `-32602`
  (`"Invalid or expired requestState"`).
- **Validade:** TTL de **15 minutos** (`ttl=900` em `servidor-mcp/estado.py`),
  coerente com o `PRAZO_DA_PAUSA` do agente (`agente/ponte.py:33`).
- **Onde vive o estado:** Tasks em `InMemoryTaskStore` (via
  `LegacyRequestHandler`); pausas em `Ponte.pausas`, um dicionario indexado por
  `taskId` fora da Task — o `requestState` nunca entra em `status`, `history`,
  `artifacts` nem no Agent Card.
- **MRTR manual, sem `Resolve`:** o `Resolve` do SDK reexecuta o corpo da
  resolver a cada rodada e a computacao propria vence o que o cliente ecoa em
  `request_state` (docstring de `mcp/server/mcpserver/resolve.py`). Com o
  servidor em memoria, um restart entre a pausa e o retry faria o conflito
  desaparecer e a tool reservaria a sala original. Por isso o `requestState`
  carrega o pedido e as alternativas, e o retry sempre le o selado.
- **Borda HTTP (`servidor-mcp/transporte.py`):** registra todo `POST /mcp` no
  `stderr` (metodo, id, nome/uri, `traceparent`, `retry`, cliente e status),
  rejeita o caminho legado sem `MCP-Protocol-Version` e valida `_meta` e headers
  espelhados antes de repassar ao SDK (`-32602`/`-32020` com HTTP `400`).
- **`input_required` cru:** o host MCP (`agente/cliente_mcp.py`) fala JSON-RPC
  HTTP com o envelope exato do protocolo — `_meta` com apenas
  `{"elicitation": {"form": {}}}`, headers espelhados e ids monotonicos — e
  devolve o resultado `input_required` sem nenhum callback de elicitation (o
  equivalente a `allow_input_required=True` do SDK). O contador de ids nao
  reinicia em reconexao, entao o retry nunca repete o id da chamada inicial.
- **`traceparent`:** o agente extrai o `trace-id` do header do `SendMessage`,
  preserva esse `trace-id` em `_meta.traceparent` de todos os requests MCP da
  Task (`tools/list`, `resources/read`, `tools/call` inicial e retry) com um
  `span-id` novo por request, mesmo quando a continuacao nao envia header.
- **Default `A2A-Version: 1.0` (`agente/agente.py`, `BordaA2A`):** sem o header,
  o `a2a-sdk` assume a versao `0.3` e recusa o cliente
  (`a2a/utils/version_validator.py`); o middleware injeta `1.0` quando o header
  esta ausente ou vazio.
- **Historico da Task:** o `task_manager.py` do `a2a-sdk` so promove
  `status.message` ao `history` na transicao seguinte
  (`a2a/server/tasks/task_manager.py`, `save_task_event`). Os eventos
  intermediarios (`TASK_STATE_SUBMITTED` e `TASK_STATE_WORKING`) saem sem
  `status.message`, e o agente publica a Task final/pausada ja com o historico
  completo, entao a mensagem exata aparece tanto em `status.message` quanto em
  `history` — inclusive em `TASK_STATE_FAILED`.
- **Forma de artefato e de `GetTask`:** `result.task` tambem no `GetTask` e
  `artifacts: []` sempre presente, normalizados em `agente/agente.py`
  (`_com_task`), porque `MessageToDict` do protobuf omite listas vazias.
- **Sem LLM:** nenhuma dependencia de modelo ou provedor de IA; o mesmo pedido
  produz sempre o mesmo resultado.

### Limitacoes reais de SDK encontradas

| Comportamento | Onde | Efeito |
|---|---|---|
| Header `A2A-Version` ausente vira `0.3` | `a2a/utils/version_validator.py` (`_get_actual_version`) | contornado pelo middleware `BordaA2A` |
| `status.message` so entra no `history` na transicao seguinte | `a2a/server/tasks/task_manager.py` (`save_task_event`) | a Task final e publicada com o historico pronto |
| `MessageToDict` omite campos default e listas vazias | `a2a/server/routes/jsonrpc_dispatcher.py` (`_handle_send_message`) | `artifacts: []` re-inserido em `_com_task` |

## 4. Saida do validador

Execucao com os dois processos recem-iniciados
(`python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301`):

```text
trace-id desta execucao: 5986045974cf29650810aec2e1e09c6a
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
