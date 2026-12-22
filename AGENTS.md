# payments-api

## Resumo

Dona do pedido. Simula o pagamento, valida o que o cliente escolheu pagar, chama a cobrança e acompanha cada débito até a liquidação (quando a empresa paga o órgão ou o banco pelo cliente).

Arquitetura **planejada**: o repositório ainda está vazio. A visão global está no [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md).

## Responsabilidades

Faz:

- **Simula** o pagamento: desconto no PIX e parcelas no cartão, com juros compostos em até 12x.
- Oferece as **opções de pagamento** (total, só IPVA, só multas), sempre respeitando as regras de seleção da consulta.
- **Valida a seleção** com a consulta e as regras buscadas na `debts-search-api`. Só aceita consulta dentro da validade configurada no Firestore, contada a partir de quando a fonte respondeu; se venceu, o app precisa consultar de novo.
- Cobra pelas formas de pagamento do `payment-strategies` (cartão, PIX e outras). O cliente não paga por boleto: boleto, aqui, é só o do débito, pago na liquidação.
- Cobra também os **serviços do veículo** (ex.: CRLV) da `vehicle-service-api`, como itens do pedido. Busca lá os dados, o valor e, se houver taxa a pagar ao órgão, a família do fetcher que gera o boleto dela. Avisa quando o pagamento é confirmado (com taxa, só depois de liquidá-la).
- Cria o pedido e chama o **checkout** do `payment-strategies`, com chave de idempotência.
- Controla o **status do pedido e de cada item**. Quando o antifraude pede revisão manual, o pedido fica **em revisão**, com o cartão só autorizado, até o backoffice aprovar (pede a captura ao `payment-strategies`) ou recusar (pede o cancelamento).
- Coordena a **geração de boleto** e a **liquidação** de cada item, na ordem das dependências. O boleto é pedido pela UF e pela família do fetcher que encontrou o débito, recebida da `debts-search-api` (na taxa de um serviço do veículo, recebida da `vehicle-service-api`). Se a consulta já trouxe o código de barras (ex.: SC) ou o débito é pago pelo RENAVAM, sem boleto (ex.: Banco do Brasil em MS), o item não passa pela geração do boleto.
- Grava no GCS (pasta local no ambiente local) as respostas brutas do boleto, que chegam em `bills.completed`, pelo `FileStorage`.
- **Reagenda** tentativas longas (ex.: próximo horário bancário) pelo `Scheduler` (Cloud Tasks em produção, mensagem com atraso no RabbitMQ no ambiente local).
- Executa as ações do backoffice: decisão da revisão manual do antifraude, estorno (pelo `payment-strategies`), liquidação manual e reprocessamento de item, registrando quem fez.

Não faz:

- Antifraude, cobrança e estorno nos gateways, webhooks e pagamento ao banco (ficam no `payment-strategies`).
- Busca de boleto nas fontes (fica no `fetch-strategies`).

## Comunicação

| Tipo | Com quem | O quê |
|---|---|---|
| HTTP (recebe) | `api-gateway` | Simular as opções de uma consulta (pelo protocolo), criar pedido e pagar |
| HTTP (recebe) | `backoffice-api` | Aprovação ou recusa da revisão manual do antifraude, estorno, liquidação manual e reprocessamento |
| HTTP (chama) | `debts-search-api` | Consulta, regras de seleção e, de cada débito, o fetcher e, quando houver, o código de barras ou o pagamento pelo RENAVAM |
| HTTP (chama) | `vehicle-service-api` | Dados e valor do serviço do veículo e, se houver taxa ao órgão, a família do fetcher do boleto |
| HTTP (chama) | `payment-strategies` | Checkout, captura ou cancelamento após a revisão manual e estorno |
| Publica | Pub/Sub | `bills.requested` (atributo `uf`, com a família do fetcher da consulta), `settlement.requested` (ordering key = protocolo), `vehicle.service.payment_confirmed` |
| Consome | Pub/Sub | `bills.completed`, `settlement.completed`, `payment.status_changed` |
| Agenda | `Scheduler` | Nova tentativa de boleto ou liquidação na data e hora marcadas (Cloud Tasks em produção, RabbitMQ no ambiente local) |

## Simulação de pagamento

Regras dos requisitos principais ([task.pdf](https://github.com/TicoSmartSolutions/mcp/blob/main/docs/task.pdf)). A base de cálculo é sempre o **valor atualizado** (com juros). A simulação recebe o protocolo da consulta e busca os débitos e as regras de seleção na `debts-search-api`, para o cliente não conseguir alterar os valores. O `api-gateway` junta o resultado com a consulta.

O desconto do PIX, a taxa do cartão e o máximo de parcelas são configurados no Firestore. Sem configuração, valem os valores padrão do código, que são os desta seção.

- **Opções:** `TOTAL` (todos os débitos), `SOMENTE_IPVA` e `SOMENTE_MULTAS`. Cada opção é uma Strategy; uma opção nova não muda as outras. A opção só aparece se respeitar as regras de seleção da consulta.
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
    state "Aguardando dependências" as Waiting
    state "Gerando boleto" as Billing
    state "Pronto" as Ready
    state "Liquidando" as Settling
    state "Agendado" as Scheduled
    state "Liquidado" as Settled
    state "Manual" as Manual
    state "Estornado" as Refunded

    [*] --> Waiting: pagamento do cliente confirmado
    Waiting --> Billing: dependências liquidadas, sem boleto
    Waiting --> Ready: dependências liquidadas, com boleto ou pago pelo RENAVAM
    Waiting --> Manual: item do qual depende foi para manual
    Billing --> Ready: boleto gerado
    Billing --> Scheduled: fonte fora do ar
    Billing --> Manual: tentativas esgotadas ou débito mudou
    Ready --> Settling
    Settling --> Settled: banco confirmou
    Settling --> Scheduled: fora do horário, sem saldo ou erro temporário
    Settling --> Manual: erro definitivo ou tentativas esgotadas
    Scheduled --> Waiting: chegou a hora marcada
    Manual --> Waiting: time corrigiu e reprocessou
    Manual --> Settled: time pagou manualmente
    Manual --> Refunded: time estornou o cliente
    Settled --> [*]
    Refunded --> [*]
```

- O boleto é pedido com **reconsulta quente** (sem cache), para confirmar que o débito continua em aberto. Se o débito mudou de valor ou já foi pago, o item vai para manual, para ajuste ou estorno.
- O pagamento do cliente não é desfeito quando a liquidação falha. O item fica em manual até o time resolver.
- PIX confirma depois, pelo evento `payment.status_changed`. A liquidação só começa com o pagamento do cliente confirmado (no cartão em revisão, só depois da captura).
- O reprocessamento descarta o boleto gerado antes e volta o item para **aguardando dependências**. Assim, um item que foi para manual porque o boleto falhou ou o débito mudou gera um boleto novo. O código de barras que veio na consulta e o pagamento pelo RENAVAM continuam valendo.
- **Itens de serviço do veículo** (ex.: CRLV): se o serviço não tem taxa a pagar ao órgão, o item fica **concluído** quando o pagamento é confirmado, não passa pela liquidação, e a `payments-api` publica `vehicle.service.payment_confirmed` na hora. Se tem, a taxa segue os mesmos status de um débito, com o boleto pedido à família de fetcher informada pela `vehicle-service-api`, e o evento só é publicado quando a taxa fica **liquidada**, porque o órgão só emite o serviço com a taxa paga. Se a execução do serviço falhar de vez, quem trata é a `vehicle-service-api`, pela fila manual do backoffice, com estorno pela `payments-api`.

## Dados

| Banco | O que guarda |
|---|---|
| PostgreSQL | Pedidos, itens, status, protocolo idempotente, `trace_id` e outbox. |
| Firestore (MongoDB no local) | Caminho (path) do arquivo de cada resposta bruta do boleto e logs de negócio. Grava os avisos de status para o `frontend-web` (no local, no emulador do Firestore). Lê a validade da consulta e os parâmetros da simulação (desconto do PIX, taxa do cartão e máximo de parcelas). |
| GCS (pasta local no ambiente local) | Respostas brutas das fontes na geração do boleto, em arquivos JSON. |

## Padrões

| Problema | Padrão |
|---|---|
| Status do pedido e de cada item, com as transições permitidas | **State** |
| Simulação por forma de pagamento (PIX com desconto, cartão com juros compostos) | **Strategy** |
| Opções de pagamento (total, só IPVA, só multas) respeitando as regras de seleção | **Strategy** |
| Um serviço por caso de uso (simular, criar pedido, pagar, decidir a revisão manual, estornar) | **Facade** |
| Boleto e liquidação que podem ser enfileirados, reagendados ou reprocessados | **Command** |
| Mudança de status dispara aviso em tempo real (Firestore), push (`PushSender`: FCM em produção, log no local), e-mail, métricas e auditoria | **Observer** |

## Observabilidade

- Métricas: aprovação do checkout, tempo até liquidar, itens por status e itens em manual.
- Alerta: item pendente de liquidação há muito tempo.

## A validar

Nenhum ponto em aberto no momento.

## Relacionados

- [AGENTS.md do mcp](https://github.com/TicoSmartSolutions/mcp/blob/main/AGENTS.md): visão global, eventos e padrões comuns.
- [payment-strategies](https://github.com/TicoSmartSolutions/payment-strategies/blob/main/AGENTS.md): checkout e liquidação.
- [debts-search-api](https://github.com/TicoSmartSolutions/debts-search-api/blob/main/AGENTS.md): consulta e regras de seleção.
- [debitos-veiculares.md](https://github.com/TicoSmartSolutions/mcp/blob/main/docs/debitos-veiculares.md): regras de seleção e de liquidação.
