# payments-api

## Resumo

Dona do pedido. Simula o pagamento, valida a opção que o cliente escolheu pagar, chama a cobrança e acompanha cada débito até a liquidação (quando a empresa paga o órgão ou o banco pelo cliente).

Na primeira entrega, os gateways de pagamento, o antifraude e os bancos liquidantes são simulados (mocks) no `payment-strategies`.

Arquitetura **planejada**: o repositório ainda está vazio. A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md).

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
| HTTP (chama) | `payment-strategies` | Gateway do cartão e checkout |
| Publica | RabbitMQ | `bills.requested` (com a família do fetcher da consulta), `settlement.requested` (um item por vez por protocolo) |
| Consome | RabbitMQ | `bills.completed`, `settlement.completed`, `payment.status_changed` |
| Agenda | `Scheduler` | Nova tentativa de boleto ou liquidação na data e hora marcadas (mensagem com atraso no RabbitMQ) |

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
| Boleto e liquidação que podem ser enfileirados e reagendados | **Command** |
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
