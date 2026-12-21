# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio *A Ponte* (MBA Engenharia de Software com IA). São dois processos separados que conversam por HTTP:

- **`servidor-mcp/servidor.py`**: servidor MCP (Streamable HTTP, `http://127.0.0.1:7301/mcp`). Tem as tools `listar_salas`, `consultar_disponibilidade` e `reservar_sala` e o resource `politica://uso`. Quando a sala pedida está ocupada, a reserva responde com MRTR.
- **`agente/agente.py`**: agente que é host MCP por dentro e servidor A2A v1.0 por fora (`http://127.0.0.1:7300`). O Agent Card fica em `/.well-known/agent-card.json`, e `SendMessage`/`GetTask` são atendidos em JSON-RPC no `/a2a`.

Stack: Python, SDK oficial do MCP v2 (`mcp==2.4.0`, revisão 2026-07-28 da spec), Starlette e Uvicorn. As versões estão travadas no `pyproject.toml`. Não há LLM nem SDK de provedor de LLM: o agente lê o pedido em formato fixo e decide por regra.

## Como rodar

Pré-requisito: Python 3.11 ou superior para os dois processos (o `mcp==2.4.0` exige 3.11; testado com 3.14.6). O validador roda com 3.10 ou superior. Os comandos abaixo são para Linux/macOS; as diferenças no Windows (PowerShell) estão logo depois.

**1. Instalar** (uma vez, na raiz do clone):

```bash
git clone https://github.com/ronaldsobrinho/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

**2. Terminal 1: servidor MCP.** O servidor exige a variável `REQUEST_STATE_SECRET` com pelo menos 32 bytes e não sobe sem ela. Gere a sua (o valor nunca vai para o repositório):

```bash
source .venv/bin/activate
export REQUEST_STATE_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
python3 servidor-mcp/servidor.py
```

O stderr deste terminal mostra uma linha por request recebido, com método, id, nome da tool ou do resource e `traceparent`. Para conferir o retry depois de um restart, pare o servidor (Ctrl+C) e suba de novo **no mesmo terminal**, para manter o mesmo segredo.

**3. Terminal 2: agente.**

```bash
source .venv/bin/activate
python3 agente/agente.py
```

**4. Terminal 3: validador**, com os dois processos recém-iniciados:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

**Windows (PowerShell):** troque `python3` por `python`, `source .venv/bin/activate` por `.venv\Scripts\Activate.ps1`, e gere o segredo com:

```powershell
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
```

**Variáveis de ambiente** (todas opcionais, menos o segredo):

| Variável | Padrão | Uso |
|---|---|---|
| `REQUEST_STATE_SECRET` | (obrigatória) | Chave de integridade do `requestState`, com 32 bytes ou mais |
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `7301` | Onde o servidor MCP escuta |
| `AGENTE_HOST` / `AGENTE_PORT` | `127.0.0.1` / `7300` | Onde o agente escuta |
| `AGENTE_URL` | `http://127.0.0.1:7300` | URL pública do agente, usada no Agent Card |
| `MCP_URL` | `http://127.0.0.1:7301/mcp` | Endpoint MCP que o agente consome |

## Onde a ponte acontece

A ponte fica toda em `agente/agente.py`. O agente chama `reservar_sala` pelo método `HostMCP.reservar` (linha 203), que usa `session.call_tool(..., allow_input_required=True)` (linha 216) para receber o `input_required` cru, em vez de deixar o SDK respondê-lo sozinho. O **`input_required` do MCP vira `TASK_STATE_INPUT_REQUIRED`** em `tratar_resultado` (linha 241). Quando o resultado é um `InputRequiredResult` (linha 245), o agente guarda em `PAUSAS[task_id]` (linha 250) a chave do `inputRequests`, o `requestState` opaco e as alternativas do enum. Em seguida coloca a Task em pausa com a mensagem exata `alternativas: ...` (linha 256). O **`requestState` volta para o servidor** em `continuar_task` (linha 323): ao receber `escolha=<sala>` (ou `escolha=recusar`, que vira `action: decline`), o agente chama de novo `HostMCP.reservar` (linha 344) com os argumentos originais, `inputResponses` com a mesma chave e o `requestState` ecoado sem modificação. O SDK emite esse retry com um id JSON-RPC novo. Uma escolha fora do enum não chega ao servidor: a Task continua pausada e a lista é repetida (linha 336).

Do lado do servidor, a pergunta nasce no resolver `escolha_de_sala` (`servidor-mcp/servidor.py`, linha 217). Ele valida sala e política e, se a sala estiver ocupada, devolve `Elicit(...)` (linha 241) com um schema plano cujo enum são as alternativas, na ordem da regra. Com o protocolo 2026-07-28, o SDK transforma isso em `input_required`. No retry, o mesmo resolver lê a resposta do cliente (linha 233) e entrega à tool `reservar_sala` (linha 245) a sala escolhida ou a recusa.

## Decisões técnicas

**Proteção do `requestState`.** O utilitário do próprio SDK, `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=...)` (`servidor-mcp/servidor.py`, linha 171), lacra o estado com **AES-256-GCM**, que é AEAD: dá integridade e também sigilo. A chave AES é derivada do segredo com HKDF-SHA256. Quem confere tudo é o SDK, e qualquer falha devolve `-32602` (`Invalid or expired requestState`):
- **Adulteração:** um caractere trocado no token já é recusado.
- **Expiração:** o token vencido é recusado.
- **Vínculo com o pedido:** o token fica amarrado ao nome da tool, a um digest dos argumentos e à audiência (o nome do servidor). Por isso, um retry com argumentos diferentes dos selados é rejeitado: é o caminho "rejeitar o estado" que o enunciado aceita.

O segredo vem só da variável de ambiente, e o servidor se recusa a subir se ela tiver menos de 32 bytes.

**Validade.** O `requestState` vale **10 minutos** (`VALIDADE_ESTADO_SEGUNDOS`, linha 38), dentro da faixa de 5 a 30 minutos.

**Nada em memória entre as rodadas.** O servidor não guarda nada entre o `input_required` e o retry: o que é preciso para reconstruir o pedido viaja no próprio `requestState`. Por isso, um retry apresentado depois de reiniciar o servidor (com o mesmo segredo) conclui a reserva. As reservas ficam em memória e recomeçam do `dados/reservas.json` a cada subida, como o enunciado permite.

**Retry conferido contra a disponibilidade atual.** Como as reservas recomeçam a cada subida, a lista de alternativas pode mudar entre a pausa e o retry. Exemplo: a pausa ofereceu só `sala-fusca` e, depois do restart, a lista volta a ser `sala-fusca, sala-mirante`. O comportamento padrão do SDK é comparar a pergunta refeita com a anterior e, se mudou, perguntar de novo. Isso impediria o retry depois do restart de concluir a reserva. Por isso, o resolver lê a resposta do cliente (`resposta_do_retry`, linha 211) e decide pela situação atual:
- **Recusa** (`decline`/`cancel`): conclui sem reservar.
- **Sala ainda livre e entre as alternativas calculadas agora:** conclui a reserva nela.
- **Qualquer outra resposta** (sala fora da lista ou já ocupada): pergunta de novo, com a lista atual.

A decisão continua sendo do servidor, e a integridade do token e o vínculo com os argumentos já foram conferidos pelo SDK antes de a tool rodar.

**Onde fica o estado das Tasks.** Na memória do processo do agente, em dois dicionários (`agente/agente.py`, linhas 115 e 116):
- `TASKS` guarda o que o cliente A2A vê: id, contextId, status, history e artifacts.
- `PAUSAS` guarda, à parte, o que a retomada precisa: `requestState`, chave do `inputRequests`, alternativas, argumentos originais e versão da política.

Como `PAUSAS` nunca é serializado, o `requestState` não aparece no card, no artifact nem em nenhuma mensagem. Cada Task tem a sua entrada, então duas pausas simultâneas não trocam de estado.

**Demais decisões:**
- **O agente traduz protocolo, não domínio.** Conflito, política e alternativas são decididos só pelo servidor MCP. O agente lê as alternativas do enum (ou do `const`, quando há uma só) e devolve a mensagem de erro da tool como veio, terminando a Task em `TASK_STATE_FAILED`.
- **Descoberta por Task.** Cada Task começa com `tools/list` e `resources/read` de `politica://uso`, antes do primeiro `tools/call`. A versão da política (primeira linha do resource) vai no artifact `reserva`. O cache de respostas do cliente está desligado (`cache=None`), para que toda descoberta chegue ao servidor.
- **Sem sessão.** O agente mantém um cliente MCP aberto entre as chamadas (`Client(..., mode="2026-07-28")`), mas cada request leva o próprio `_meta` com `protocolVersion`, `clientInfo` e `clientCapabilities` (`{"elicitation": {"form": {}}}`). O SDK também envia os headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name`.
- **Trace context.** O primeiro `traceparent` válido que chega numa Task fixa o trace-id dela. Todo request MCP daquela Task leva esse trace-id, com um span-id novo a cada request.
- **A2A escrito à mão com Starlette.** São só o card, `SendMessage` e `GetTask`. Escrever à mão dá controle exato sobre a máquina de estados e a forma das mensagens, sem mais uma dependência. A Task passa por `SUBMITTED` e `WORKING` antes do estado final. Estado terminal é definitivo: mensagem para Task terminal recebe erro `-32004`, e Task inexistente recebe `-32001`.

**Limitação do SDK, documentada em vez de contornada.** O cliente MCP do SDK Python só declara a capability de elicitation quando há um `elicitation_callback` registrado (`mcp/client/session.py`, método `_build_capabilities`, versão 2.4.0):

```python
elicitation = (
    (self._elicitation_capabilities or all_modes)
    if self._elicitation_callback is not _default_elicitation_callback
    else None
)
```

Sem callback, o servidor responderia `-32021`. Por isso o agente registra `elicitation_nunca_respondida` (`agente/agente.py`, linha 163), com `elicitation_capabilities` só em form mode. Ela é uma guarda: se for chamada, levanta erro em vez de responder. Ela nunca é chamada, porque o agente não usa o laço automático do `Client.call_tool`: usa `session.call_tool(..., allow_input_required=True)` e devolve a pergunta ao cliente A2A. Assim a Task sempre pausa.

## Limitações conhecidas

Pontos que ficaram fora do escopo ou fora do que foi testado, registrados para não parecerem descuido:

- **Plataformas testadas.** Tudo foi executado e validado só no Windows (PowerShell), com Python 3.14.6. Linux e macOS não foram testados; os comandos do "Como rodar" para essas plataformas seguem o mesmo fluxo, mas não foram executados.
- **Header `MCP-Protocol-Version` divergente.** Um header `Mcp-Method` ou `Mcp-Name` que não bate com o corpo devolve `-32020` + HTTP 400, como pede o enunciado. Já um `MCP-Protocol-Version` diferente do `_meta` devolve `-32600`, comportamento do próprio SDK (`mcp==2.4.0`), que não foi alterado. O enunciado não exige um código específico para esse caso e o validador não o cobre.
- **Tasks do agente só em memória.** `TASKS` e `PAUSAS` (`agente/agente.py`) vivem no processo do agente: reiniciar o agente perde o estado das Tasks, e uma Task pausada deixa de poder ser retomada. O enunciado permite persistência em memória. O servidor MCP, ao contrário, retoma depois de reiniciar, porque o que o retry precisa viaja no `requestState`.

## Saída do validador

Última execução, com os dois processos recém-iniciados:

```text
trace-id desta execucao: 974704d579598b151c65d6c974a20092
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
