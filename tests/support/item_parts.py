"""The item services of the settlement, built by hand for tests that call one of them directly.

``build_order_flow`` only exposes the consumers; a test of one command, of the retry policy or of
the queue of the order builds the same collaborators here, over the real database.
"""

from dataclasses import dataclass

from app.commands.generate_bill import GenerateBillCommand
from app.commands.reschedule import ItemRescheduler
from app.commands.settle_item import SettleItemCommand
from app.domain.item_state import ItemStateMachine
from app.domain.order_state import OrderStateMachine
from app.models import outbox_table
from app.services.bill_results import BillResults
from app.services.item_retries import ItemRetries
from app.services.order_progress import OrderProgress
from app.services.settlement_results import SettlementResults
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.outbox import OutboxWriter


@dataclass(frozen=True, slots=True)
class ItemParts:
    """The commands, the retry policy and the handlers of the item messages."""

    items: ItemStateMachine
    generate_bill: GenerateBillCommand
    settle_item: SettleItemCommand
    rescheduler: ItemRescheduler
    progress: OrderProgress
    bill_results: BillResults
    settlement_results: SettlementResults
    item_retries: ItemRetries


def build_item_parts(clock: Clock, config: ConfigProxy) -> ItemParts:
    """Builds the item services with the same collaborators as ``build_order_flow``."""

    writer = OutboxWriter(outbox_table, clock)
    items = ItemStateMachine(clock)
    generate_bill = GenerateBillCommand(writer, items, clock)
    settle_item = SettleItemCommand(writer, items, clock)
    rescheduler = ItemRescheduler(writer, items, config, clock)
    progress = OrderProgress(OrderStateMachine(clock), generate_bill)

    return ItemParts(
        items=items,
        generate_bill=generate_bill,
        settle_item=settle_item,
        rescheduler=rescheduler,
        progress=progress,
        bill_results=BillResults(items, settle_item, rescheduler, progress),
        settlement_results=SettlementResults(items, rescheduler, progress),
        item_retries=ItemRetries(
            {generate_bill.step: generate_bill, settle_item.step: settle_item}
        ),
    )
