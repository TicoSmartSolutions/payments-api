# payments-api

Dona do pedido: simula o pagamento, cria o pedido, cobra pelo `checkout` do `payment-strategies` e acompanha cada débito até a liquidação (boleto gerado e pago ao órgão ou ao banco). Gateways, antifraude e bancos são simulados na primeira entrega.

As regras, os estados e as mensagens estão no [AGENTS.md](AGENTS.md). Este arquivo diz como rodar e onde está cada parte.

## Como funciona

1. `POST /api/v1/pedidos` valida a opção escolhida com a consulta guardada, grava o pedido e a primeira tentativa de cobrança e chama o checkout.
2. Com o pagamento confirmado (resposta do checkout ou `payment.status_changed`), o pedido vai a `EM_LIQUIDACAO` e o primeiro item (vencimento mais antigo) começa: `bills.requested` sai pelo outbox.
3. `bills.completed` traz o boleto: o item publica `settlement.requested`. Boleto com valor diferente ou já pago manda o item para `MANUAL`.
4. `settlement.completed` liquida o item, reagenda (`payments.item.retry` com `deliver_at`) ou manda para `MANUAL`.
5. Com o item final, o próximo começa. Quando todos são finais, o pedido fecha em `LIQUIDADO` ou `PENDENCIA_MANUAL`.

Cobrança com resultado incerto (timeout, erro de rede, 5xx, `payment_outcome_unknown`, qualquer erro de um reenvio) deixa a tentativa `PENDENTE` e se resolve sozinha: cada tentativa grava no outbox, na mesma transação, um `payments.attempt.reconcile` com atraso (60 s), que consulta o checkout sem cobrar (`GET /internal/v1/checkout/{attempt_id}?method=&gateway=`) e aplica a resposta como a cobrança normal; `charge_not_found` libera uma nova tentativa; sem resposta conclusiva, reagenda com espera crescente (60 s, 2 min, 5 min, 10 min; a última se repete). O pedido com tentativa `PENDENTE` não expira. Um reenvio de pedido expirado só consulta, nunca cobra.

Nunca há dois itens do mesmo pedido em andamento ao mesmo tempo, e o pagamento do cliente nunca é desfeito.

## Rodar

Pré-requisitos: Python 3.13+, PostgreSQL e RabbitMQ (ver `infrastructure` para o ambiente local).

```bash
python -m venv .venv
.venv/bin/pip install -e ../vehicle-debts-common -e '.[dev]'
DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/payments \
RABBITMQ_URL=amqp://guest:guest@localhost:5672/ \
DEBTS_SEARCH_URL=<url da debts-search-api> \
CHECKOUT_URL=<url do payment-strategies> \
.venv/bin/uvicorn app.main:app --port 8002
```

Docker (a biblioteca comum entra como contexto nomeado):

```bash
docker build --build-context common=../vehicle-debts-common -t payments-api .
```

## Variáveis de ambiente

| Variável | Para quê |
|---|---|
| `DATABASE_URL` | PostgreSQL (SQLAlchemy async) |
| `RABBITMQ_URL`, `MESSAGE_BROKER` | Broker das mensagens (lidos pela biblioteca comum) |
| `REFERENCE_DATE` | Data de referência dos vencimentos (biblioteca comum) |
| `DEBTS_SEARCH_URL` | `debts-search-api` |
| `CHECKOUT_URL` | `payment-strategies` (gateway do cartão e checkout) |

Os valores de negócio ficam na tabela `app_config` (padrão no código): `consultation.validity_seconds`, `pix.discount`, `card.monthly_interest`, `card.max_installments`, `order.expiry_minutes`, `retry.max_attempts` (5), `retry.delays_seconds` (30, 120, 600, 1800) e `reconcile.delays_seconds` (60, 120, 300, 600).

## Filas

| Fila | O que faz |
|---|---|
| `payments-api.bills.completed` | Aplica o boleto e pede a liquidação |
| `payments-api.settlement.completed` | Liquida, reagenda ou manda para manual |
| `payments-api.payments.item.retry` | Repete o boleto ou a liquidação na hora marcada |
| `payments-api.payment.status_changed` | Confirma PIX, recusa e chargeback |
| `payments-api.payments.order.expiry` | Expira pedido sem pagamento (adia se há tentativa `PENDENTE`) |
| `payments-api.payments.attempt.reconcile` | Consulta o checkout (sem cobrar) para resolver tentativa `PENDENTE` |

A exchange `payments.attempt.reconcile`, a fila `payments-api.payments.attempt.reconcile` e a DLQ precisam existir no RabbitMQ (topologia do `infrastructure`).

Cada consumidor grava o `event_id` no inbox na mesma transação do efeito; resposta de tentativa antiga ou em estado incompatível é ignorada.

## Estrutura

```
app/
  routes/      rotas HTTP e formatos públicos
  services/    casos de uso e tratadores das respostas (boleto, liquidação, retry)
  commands/    GenerateBillCommand, SettleItemCommand, ItemRescheduler
  consumers/   um consumidor por fila
  domain/      matrizes de estado, opções de pagamento, motivos
  clients/     HTTP para debts-search-api e checkout
  wiring.py    composição das dependências
```

## Verificação

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/python -c "import app.main"
```

## Testes

Os testes de integração usam o PostgreSQL real da stack local (banco `payments_test`, separado dos demais); o checkout e a `debts-search-api` são simulados com `httpx.MockTransport` e o broker é o `InMemoryMessageBus`. Não há outra chamada de rede.

1. Suba o PostgreSQL da stack (em `infrastructure/`). Se a porta 5432 do host estiver ocupada, defina `POSTGRES_HOST_PORT`:

   ```bash
   cd ../infrastructure && POSTGRES_HOST_PORT=5440 docker compose -f local/docker-compose.yml \
     -f local/docker-compose.host-ports.yml up -d --wait postgres
   ```

2. Crie o banco de testes (uma vez; o schema `payments` é recriado a cada execução):

   ```bash
   docker exec <container do postgres> psql -U vehicle_debts -c "CREATE DATABASE payments_test"
   ```

3. Instale as dependências (a biblioteca comum, sem `-e`, e o serviço com as de desenvolvimento):

   ```bash
   python3.13 -m venv .venv && .venv/bin/pip install ../vehicle-debts-common
   .venv/bin/pip install -e '.[dev]'
   ```

4. Rode, apontando para o banco (`PAYMENTS_TEST_DATABASE_URL`; o padrão é a porta 5432 do host, banco `payments_test`, usuário `vehicle_debts`):

   ```bash
   export PAYMENTS_TEST_DATABASE_URL=postgresql+asyncpg://vehicle_debts:<senha>@127.0.0.1:5440/payments_test
   .venv/bin/pytest -q                                              # suíte inteira
   .venv/bin/pytest -q --cov=app --cov-branch --cov-report=term-missing   # com cobertura de linha e ramo
   ```

Cada teste começa com as tabelas vazias. Os apoios reutilizáveis (fakes do checkout, relógio controlável, `seed_order`, pipeline outbox → broker em memória) estão em `tests/support/` e nas fixtures de `tests/conftest.py`. Rode uma suíte de banco por vez: elas compartilham o mesmo banco.

## Dependências travadas

`requirements.lock` fixa, com hashes, as dependências de terceiros do serviço e da `vehicle-debts-common` (mais o `setuptools`, usado no build). O Dockerfile instala com `pip install --require-hashes`. Depois de mudar o `pyproject.toml` ou as dependências da biblioteca comum, regenere com o [uv](https://docs.astral.sh/uv/):

```bash
printf 'vehicle-debts-common @ file://%s/../vehicle-debts-common\nsetuptools>=68\n' "$PWD" \
  | uv pip compile - pyproject.toml --generate-hashes --universal --python-version 3.13 \
    --no-emit-package vehicle-debts-common --custom-compile-command "see README.md" -o requirements.lock
```
