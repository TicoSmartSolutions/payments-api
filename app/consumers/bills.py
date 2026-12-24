"""Consumer of ``bills.completed``: the bill (or the failure) of the current item (RF-17)."""

from vehicle_debts_common.contracts.events import BillsCompletedData

from app.consumers.item_consumer import ItemMessageConsumer

CONSUMER_NAME = "payments-api.bills.completed"


class BillsCompletedConsumer(ItemMessageConsumer[BillsCompletedData]):
    """Consumer of ``payments-api.bills.completed`` (handler: ``BillResults``)."""

    consumer_name = CONSUMER_NAME
    data_model = BillsCompletedData
