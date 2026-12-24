"""Consumer of ``payments.item.retry``: the scheduled retry of a bill or settlement (RF-17)."""

from vehicle_debts_common.contracts.events import ItemRetryData

from app.consumers.item_consumer import ItemMessageConsumer

CONSUMER_NAME = "payments-api.payments.item.retry"


class ItemRetryConsumer(ItemMessageConsumer[ItemRetryData]):
    """Consumer of ``payments-api.payments.item.retry`` (handler: ``ItemRetries``)."""

    consumer_name = CONSUMER_NAME
    data_model = ItemRetryData
