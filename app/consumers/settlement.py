"""Consumer of ``settlement.completed``: the bank result of the current item (RF-17, RN-16)."""

from vehicle_debts_common.contracts.events import SettlementCompletedData

from app.consumers.item_consumer import ItemMessageConsumer

CONSUMER_NAME = "payments-api.settlement.completed"


class SettlementCompletedConsumer(ItemMessageConsumer[SettlementCompletedData]):
    """Consumer of ``payments-api.settlement.completed`` (handler: ``SettlementResults``)."""

    consumer_name = CONSUMER_NAME
    data_model = SettlementCompletedData
