# payments-api

## Resumo

Dona do pedido. Simula o pagamento, valida a opção que o cliente escolheu pagar, chama a cobrança e acompanha cada débito até a liquidação (quando a empresa paga o órgão ou o banco pelo cliente).

Na primeira entrega, os gateways de pagamento, o antifraude e os bancos liquidantes são simulados (mocks) no `payment-strategies`.

Arquitetura **implementada** (pedido, checkout, boleto e liquidação). A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md); como rodar e a estrutura do código estão no [README](README.md).

## Responsabilidades

Faz:

- **Simula** o pagamento: desconto no PIX e parcelas no cartão, com juros compostos em até 12x.
- Oferece as **opções de pagamento** (total, só IPVA, só multas). O cliente escolhe uma delas.
- **Valida a opção escolhida** com a consulta buscada na `debts-search-api`. Só aceita consulta dentro da validade configurada no PostgreSQL, contada a partir de quando o provedor respondeu; se venceu, o app precisa consultar de novo.
- Cobra pelas formas de pagamento do `payment-strategies` (cartão e PIX). O cliente não paga por boleto: boleto, aqui, é só o do débito, pago na liquidação.
- Informa ao app, antes do pagamento com cartão, o **gateway** escolhido pelo `payment-strategies`, para o app tokenizar o cartão no SDK (simulado) dele. O token só vale nesse gateway: se ele falhar antes da autorização, devolve ao app o próximo gateway, para tokenizar de novo.
- Cria o pedido e chama o **checkout** do `payment-strategies`, com chave de idempotência.
- Controla o **status do pedido e de cada item**, consultado pelo app de tempos em tempos (polling) pelo `api-gateway`.
- Coordena a **geração de boleto** e a **liquidação** de cada item, um por vez em cada pedido. O boleto é pedido pela família do fetcher que encontrou o débito, recebida da `debts-search-api`.
- Grava no PostgreSQL (JSONB) as respostas brutas do boleto, que chegam em `bills.completed`.
- **Reagenda** tentativas longas (ex.: próximo horário bancário) pelo `Scheduler` (mensagem com atraso no RabbitMQ).
- Trata o **chargeback** (contestação da compra pelo dono do cartão), recebido em `payment.status_changed`: registra no pedido, com log. A liquidação já feita não é desfeita.

Não faz:

- Antifraude, cobrança nos gateways, escolha do gateway, webhooks e pagamento ao banco (ficam no `payment-strategies`).
- Busca de boleto nos provedores (fica no `fetch-strategies`).
- Ações do backoffice: revisão manual do antifraude, estorno, liquidação manual e reprocessamento de item. Ficam para depois, junto com o backoffice (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).
- Escolha livre dos débitos e pagamento combinado (ex.: PIX + cartão): também ficam para depois.

## Comunicação

| Tipo | Com quem | O quê |
|---|---|---|
| HTTP (recebe) | `api-gateway` | Simular as opções de uma consulta (pelo protocolo), informar o gateway do cartão, criar pedido, pagar e acompanhar o pedido |
| HTTP (chama) | `debts-search-api` | Consulta e, de cada débito, o fetcher que o encontrou |
| HTTP (chama) | `payment-strategies` | Gateway do cartão, checkout e consulta de cobrança (`GET /internal/v1/checkout/{attempt_id}`, nunca cobra) |
| Publica | RabbitMQ | `bills.requested` (com a família do fetcher da consulta) e `settlement.requested` (chave de roteamento = protocolo; um item por vez em cada pedido), sempre pelo outbox |
| Consome | RabbitMQ | `bills.completed`, `settlement.completed`, `payment.status_changed` e as internas `payments.item.retry`, `payments.order.expiry` e `payments.attempt.reconcile` |
| Agenda | `Scheduler` | `payments.item.retry` (nova tentativa de boleto ou liquidação), `payments.order.expiry` e `payments.attempt.reconcile` (consulta da cobrança incerta), gravadas no outbox com `deliver_at` (mensagem com atraso no RabbitMQ) |

Filas (uma por consumidor, `<serviço>.<exchange>`): `payments-api.bills.completed`, `payments-api.settlement.completed`, `payments-api.payment.status_changed`, `payments-api.payments.item.retry`, `payments-api.payments.order.expiry` e `payments-api.payments.attempt.reconcile`.

## Rotas HTTP

Todas sob `/api/v1`, chamadas pelo `api-gateway`. Erro padrão: `{"erro": {"codigo", "mensagem"}, "trace_id", "protocolo"}`. Mais `GET /health`.

| Rota | Resposta |
|---|---|
| `GET /consultas/{protocolo}/pagamentos` | 200 `{opcoes}`; 404; 409 se a consulta está pendente, com erro ou vencida |
| `GET /pagamentos/gateway-cartao?exclude=` | 200 `{gateway}`; 502 se o checkout não responde |
| `POST /pedidos` + `Idempotency-Key` | 201 `Pedido`; 409 (débito em outro pedido ou consulta vencida); 422 (opção, parcelas, gateway ou token inválidos; mesma chave com outro corpo) |
| `POST /pedidos/{id}/pagamentos` + `Idempotency-Key` | 200 `Pedido`; 404; 409 se o estado não permite ou há cobrança em andamento |
| `GET /pedidos/{id}` | 200 `Pedido`; 404 |

O `Pedido` mostra o motivo só em texto para o cliente (PT-BR): o código técnico (`snake_case`) fica no banco e no log, e `app/domain/reasons.py` faz a tradução. Um motivo novo é uma entrada nova nesse arquivo.

Como o `GET /pedidos/{id}` mostra a cobrança de resultado incerto: com o pedido `AGUARDANDO_PAGAMENTO` e a tentativa mais recente `PENDENTE`, `confirmando_pagamento` é `true`, o `motivo` é "Estamos confirmando o pagamento. Acompanhe a situação por esta tela." (`payment_processing`), `proximo_gateway` é `null` e `pagamento.pix_copia_e_cola` é `null`: a tela mostra "confirmando pagamento" e continua o polling, sem oferecer pagar de novo (o `POST /pedidos/{id}/pagamentos` responde 409). Quando a consulta resolve, o pedido vira `EM_LIQUIDACAO` (pago), `RECUSADO` ou volta a esperar com `motivo` de uma tentativa sem cobrança (cobrança não encontrada: "Não houve cobrança na tentativa anterior. Você pode pagar novamente."; ou PIX pendente com `pagamento.pix_copia_e_cola`). Sem `PENDENTE`, `AGUARDANDO_PAGAMENTO` com `motivo` preenchido (tentativa `INDISPONIVEL`) ou sem `motivo` (tentativa `RECUSADA`/`EXPIRADA`) é o caso "pode pagar de novo".

## Pedido e checkout

```mermaid
stateDiagram-v2
    [*] --> AGUARDANDO_PAGAMENTO: pedido criado
    AGUARDANDO_PAGAMENTO --> RECUSADO: antifraude nega ou cartão recusado
    AGUARDANDO_PAGAMENTO --> EXPIRADO: 30 min sem confirmação
    AGUARDANDO_PAGAMENTO --> EM_LIQUIDACAO: pagamento confirmado
    EXPIRADO --> EM_LIQUIDACAO: PIX pago depois e débito livre
    EXPIRADO --> PENDENCIA_MANUAL: PIX pago depois e débito em outro pedido
    EM_LIQUIDACAO --> LIQUIDADO: todos os itens liquidados
    EM_LIQUIDACAO --> PENDENCIA_MANUAL: itens finais e ao menos um manual
```

- Cada tentativa de cobrança (`payment_attempts`) é gravada **antes** de chamar o checkout e a chamada nunca fica dentro de uma transação. O `id` da tentativa é o `attempt_id` (chave de idempotência do checkout). Estados da tentativa: `PENDENTE → APROVADA | RECUSADA | PIX_PENDENTE | INDISPONIVEL`; `PIX_PENDENTE → APROVADA | EXPIRADA`; `EXPIRADA → APROVADA`.
- A mesma `Idempotency-Key` devolve o mesmo pedido (422 se o corpo mudar). Timeout do checkout deixa a tentativa `PENDENTE`; o reenvio usa o mesmo `attempt_id`. No reenvio **qualquer** erro da chamada (inclusive os que dizem "não cobrou" na primeira) é resultado incerto: a tentativa continua `PENDENTE`, nunca `INDISPONIVEL`, para o cliente não pagar duas vezes. Pedido expirado ou que não aceita mais pagamento nunca recebe o POST que cobra: o reenvio só consulta. O token do cartão nunca é gravado nem logado.
- **Cobrança incerta se resolve sozinha.** A mesma transação que grava a tentativa grava no outbox `payments.attempt.reconcile` (`attempt_id`, `order_id`, `round`) com `deliver_at` em 60 s (maior que o máximo de ~15 s do checkout). O consumidor, se a tentativa ainda está `PENDENTE`, chama `GET /internal/v1/checkout/{attempt_id}?method=&gateway=` (só consulta, nunca cobra; `gateway` só para cartão) fora de qualquer transação e aplica a resposta como a do checkout normal (`CheckoutOutcomeApplier`): `APPROVED`, `DECLINED` e `PENDING_PIX` seguem o fluxo normal; `GATEWAY_UNAVAILABLE` com `charge_not_found` marca `INDISPONIVEL` (libera uma nova tentativa, sem `next_gateway`). `payment_outcome_unknown`, erro de chamada ou 422 reagendam com `reconcile.delays_seconds` (a última espera se repete; nunca desiste, cada rodada registra um aviso). `charge_not_found` é um motivo local (`ReasonCode.CHARGE_NOT_FOUND`).
- O débito é único por placa, tipo, vencimento e valor original enquanto o pedido está ativo ou pago (índice parcial `uq_order_items_active_debt`, coluna `holds_debt`): o 409 vale também em corrida. `RECUSADO` e `EXPIRADO` liberam o débito.
- A expiração é um `payments.order.expiry` agendado na criação do pedido, no mesmo commit. Se o pedido tem tentativa `PENDENTE` (resultado incerto, o cliente pode ter sido cobrado), a expiração é adiada em 60 s e reavaliada; um PIX `PIX_PENDENTE` esperando pagamento expira normalmente. PIX pago depois de expirar nunca é ignorado: retoma os débitos item a item (um savepoint por item) e vai para `EM_LIQUIDACAO`, ou para `PENDENCIA_MANUAL` se outro pedido já tem algum deles (RN-12, RN-13); só os débitos em conflito ficam liberados, os demais voltam a ser do pedido.
- Chargeback só grava `chargeback_at` e um log; não muda o estado nem desfaz a liquidação.
- Confirmar o pagamento (resposta `APPROVED` do checkout ou webhook `PAID`) passa sempre por `PaymentConfirmation`, que move o pedido para `EM_LIQUIDACAO` e avisa o `OrderPaidNotifier` na mesma transação.

## Boleto e liquidação dos itens

- **Um item por vez (RN-14).** Os itens seguem a ordem de `position` (vencimento mais antigo primeiro). O pedido tem a linha `FOR UPDATE` travada em toda mudança de item, e `OrderProgress` só começa o próximo item `PENDENTE` quando nenhum está em andamento (`GERANDO_BOLETO`, `PRONTO`, `LIQUIDANDO` ou `AGENDADO`). Assim `AGENDADO` segura a fila do pedido (decisão 15).
- **Início.** `OrderProgress` assina o `OrderPaidNotifier` (Observer dentro da transação): ao confirmar o pagamento, o primeiro item vai a `GERANDO_BOLETO` e `bills.requested` entra no outbox, tudo no mesmo commit. É idempotente: repetir a confirmação não inicia outro item.
- **Boleto.** Cada tentativa tem um `request_id` próprio (`<item_id>-bill-<n>`), guardado no item. `bills.completed`: `ISSUED` guarda código de barras, valor e fetcher e o item vai a `PRONTO` e logo a `LIQUIDANDO` (publica `settlement.requested`); `AMOUNT_CHANGED` e `ALREADY_PAID` vão a `MANUAL` com os motivos `bill_amount_changed` e `bill_already_paid`; `FAILED` reagenda. As respostas brutas (`raw_responses`) vão para `bill_raw_responses` (JSONB), sem duplicar numa reentrega, mesmo quando a resposta é de tentativa antiga.
- **Liquidação.** `settlement.requested` leva `settlement_id = item_id`: é a chave de idempotência do banco, então nenhuma nova tentativa cria chave nova, nem quando o resultado anterior é incerto (RN-16). O valor pago é o do boleto. `settlement.completed`: `SETTLED` → `LIQUIDADO` (banco e comprovante); `RESCHEDULE` → `AGENDADO` em `retry_at`; `MANUAL` → `MANUAL` com o motivo do worker.
- **Reagendamento e tentativas.** `ItemRescheduler` coloca o item em `AGENDADO` (`retry_step`, `retry_at`) e grava `payments.item.retry` no outbox com `deliver_at`. Sem horário na resposta (falha do boleto), a espera segue `retry.delays_seconds` (30 s, 2 min, 10 min, 30 min; a última se repete). Com `retry.max_attempts` (5) tentativas feitas na etapa, o item vai a `MANUAL` com `bill_attempts_exhausted` ou `settlement_attempts_exhausted` (se o último motivo for `payment_outcome_uncertain`, ele é mantido, porque uma pessoa precisa conferir se o banco pagou). O pagamento do cliente nunca é desfeito (RN-16).
- **Mensagem velha ou estado incompatível é ignorada.** Uma resposta só vale se o pedido está `EM_LIQUIDACAO`, o item está no estado esperado e o `request_id` (boleto), o `attempt` (liquidação ou retry) é o da tentativa atual. Uma resposta `SETTLED` ignorada gera um aviso no log (o banco pagou e o item não sabe).
- **Fechar o pedido.** Quando todos os itens são finais, `resolve_order_outcome` define `LIQUIDADO` (todos liquidados) ou `PENDENCIA_MANUAL` (ao menos um manual, motivo `items_need_review`).
- **Consumidores idempotentes.** Os três consumidores (`bills`, `settlement`, `item_retry`) gravam o `event_id` no inbox na mesma transação do efeito. Uma exceção desfaz tudo e o broker reentrega; depois de 5 entregas a mensagem vai para a DLQ.

## Estrutura do código

| Pasta | O que tem |
|---|---|
| `app/routes/` | Rotas finas e os formatos públicos (`order_schemas.py`) |
| `app/services/` | Um serviço por caso de uso (Facade): simular, criar pedido, pagar, consultar, processar cobrança (`CheckoutOutcomeApplier` aplica a resposta do checkout), conciliar cobrança incerta (`AttemptReconciliation`), expirar, confirmar pagamento, e os tratadores de resposta do boleto, da liquidação e do retry |
| `app/domain/` | Matrizes de estado (pedido, item, tentativa), opções e formas de pagamento, motivos |
| `app/commands/` | Passos reagendáveis do item: `GenerateBillCommand`, `SettleItemCommand` e `ItemRescheduler` |
| `app/consumers/` | Um consumidor por fila, com o fluxo comum em `item_consumer.py` |
| `app/clients/` | Chamadas HTTP ao `debts-search-api` e ao `checkout`, com timeout, retry e circuit breaker da biblioteca comum |
| `app/observers.py` | Observers: log após o commit e `OrderPaidNotifier` dentro da transação |
| `app/wiring.py` | Monta serviços e consumidores com as dependências injetadas |
| `app/repository.py`, `app/models.py` | Persistência (SQLAlchemy); o repositório nunca faz commit |

## Configuração

Variáveis de ambiente: `DATABASE_URL`, `DEBTS_SEARCH_URL`, `CHECKOUT_URL`, mais `RABBITMQ_URL`, `MESSAGE_BROKER` e `REFERENCE_DATE` lidas pela biblioteca comum. Os valores de negócio ficam na tabela `app_config` (com padrão no código, seção 9.5 do plano): `consultation.validity_seconds` (1800), `pix.discount` (0,05), `card.monthly_interest` (0,025), `card.max_installments` (12), `order.expiry_minutes` (30), `retry.max_attempts` (5), `retry.delays_seconds` (30, 120, 600, 1800) e `reconcile.delays_seconds` (60, 120, 300, 600).

## Simulação de pagamento

Regras dos requisitos principais ([task.pdf](https://github.com/TicoSmartSolutions/mcp/blob/main/docs/task.pdf)). A base de cálculo é sempre o **valor atualizado** (com juros). A simulação recebe o protocolo da consulta e busca os débitos na `debts-search-api`, para o cliente não conseguir alterar os valores. O `api-gateway` junta o resultado com a consulta.

O desconto do PIX, a taxa do cartão e o máximo de parcelas são configurados no PostgreSQL. Sem configuração, valem os valores padrão do código, que são os desta seção.

- **Opções:** `TOTAL` (todos os débitos), `SOMENTE_IPVA` e `SOMENTE_MULTAS`. Cada opção é uma Strategy; uma opção nova não muda as outras. A opção só aparece se a consulta tiver débito do tipo dela (ex.: sem multas, não há `SOMENTE_MULTAS`).
- **PIX:** 5% de desconto sobre o valor base.
- **Cartão de crédito:** de 1x a 12x, com juros compostos de 2,5% ao mês, inclusive em 1x:

  ```text
  valor_parcela = valor_base × (1 + 0,025)^n / n
  ```

  `n` é o número de parcelas. A potência é calculada em decimal e só o resultado final é arredondado.
- **Arredondamento:** decimal, 2 casas, "meio para cima".

Formato de cada opção em `pagamentos.opcoes[]`: `tipo`, `valor_base`, `pix.total_com_desconto` e `cartao_credito.parcelas[]` com `quantidade` e `valor_parcela`.

Valores calculados pela fórmula (casos de aceitação):

| Opção | Valor base | PIX | 1x | 6x | 12x |
|---|---|---|---|---|---|
| `TOTAL` | 2355,93 | 2238,13 | 2414,83 | 455,36 | 264,04 |
| `SOMENTE_IPVA` | 1800,00 | 1710,00 | 1845,00 | 347,91 | 201,73 |
| `SOMENTE_MULTAS` | 555,93 | 528,13 | 569,83 | 107,45 | 62,31 |

A saída de exemplo do teste mostra outros valores para o cartão (ex.: `TOTAL` 2355,93 em 1x, 417,81 em 6x e 233,07 em 12x). Eles não correspondem a 2,5% ao mês em nenhum modelo (composto, simples ou tabela Price), então vale a fórmula, que segue a regra escrita.

## Status de cada item na liquidação

```mermaid
stateDiagram-v2
    state "Gerando boleto" as Billing
    state "Pronto" as Ready
    state "Liquidando" as Settling
    state "Agendado" as Scheduled
    state "Liquidado" as Settled
    state "Manual" as Manual

    [*] --> Billing: pagamento do cliente confirmado
    Billing --> Ready: boleto gerado
    Billing --> Scheduled: provedor fora do ar
    Billing --> Manual: tentativas esgotadas ou débito mudou
    Ready --> Settling
    Settling --> Settled: banco confirmou
    Settling --> Scheduled: fora do horário, sem saldo ou erro temporário
    Settling --> Manual: erro definitivo ou tentativas esgotadas
    Scheduled --> Billing: chegou a hora marcada, sem boleto
    Scheduled --> Ready: chegou a hora marcada, com boleto
    Settled --> [*]
    Manual --> [*]
```

- O boleto é pedido com **reconsulta quente** (sem cache), para confirmar que o débito continua em aberto. Se o débito mudou de valor ou já foi pago, o item vai para manual.
- O pagamento do cliente não é desfeito quando a liquidação falha. O item fica em **manual**, com o motivo. Resolver esse item (reprocessar, pagar manualmente ou estornar o cliente) é melhoria futura, pelo backoffice.
- PIX confirma depois, pelo evento `payment.status_changed`. A liquidação só começa com o pagamento do cliente confirmado.
- Os itens de um mesmo pedido são liquidados um por vez.

## Dados

| Banco | O que guarda |
|---|---|
| PostgreSQL | Pedidos, itens, status, protocolo idempotente, `trace_id`, outbox, respostas brutas do boleto (JSONB) e configuração (validade da consulta, desconto do PIX, taxa do cartão e máximo de parcelas). |

Acesso ao banco pelo SQLAlchemy (ORM). A API cria o próprio schema e as tabelas na subida e grava a configuração padrão que faltar. Migrations ficam para depois (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).

## Padrões

| Problema | Padrão |
|---|---|
| Status do pedido e de cada item, com as transições permitidas | **State** |
| Simulação por forma de pagamento (PIX com desconto, cartão com juros compostos) | **Strategy** |
| Opções de pagamento (total, só IPVA, só multas) | **Strategy** |
| Um serviço por caso de uso (simular, criar pedido, pagar, acompanhar) | **Facade** |
| Boleto e liquidação que podem ser enfileirados e reagendados | **Command** (`GenerateBillCommand`, `SettleItemCommand`, escolhidos pela etapa do retry) |
| Evento e agendamento gravados na mesma transação do efeito | **Outbox** (com `deliver_at` para o que é agendado) |
| Iniciar o primeiro item quando o pedido é pago | **Observer** (`OrderProgress` no `OrderPaidNotifier`, dentro da transação) |
| Consumidores com o mesmo fluxo (validar, inbox, efeito, publicar) | **Template Method** (`ItemMessageConsumer`) |
| Mudança de status dispara logs | **Observer** |
| Configuração lida do PostgreSQL, com valor padrão no código | **Proxy** (configuração em memória) |

## Observabilidade

- Cada mudança de status do pedido e de cada item gera um log em JSON, com `trace_id`, `protocol_id`, item, status anterior, status novo e motivo.
- Métricas (aprovação do checkout, tempo até liquidar, itens por status e itens em manual) e o alerta de item pendente há muito tempo ficam para depois (ver [Melhorias futuras](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md#melhorias-futuras)).

## A validar

Nenhum ponto em aberto no momento.

## Relacionados

- [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md): visão global, eventos e padrões comuns.
- [README do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/README.md): como rodar, decisões técnicas, trade-offs e melhorias futuras.
- [payment-strategies](https://github.com/TicoSmartSolutions/payment-strategies/blob/main/AGENTS.md): checkout e liquidação.
- [debts-search-api](https://github.com/TicoSmartSolutions/debts-search-api/blob/main/AGENTS.md): consulta.
