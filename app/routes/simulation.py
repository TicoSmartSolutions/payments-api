"""Payment simulation route: ``GET /api/v1/consultas/{protocolo}/pagamentos`` (RF-11)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel
from vehicle_debts_common.contracts.enums import PaymentForm, PaymentOption
from vehicle_debts_common.money import PublicMoney

from app.domain.methods import CardSimulation, PixSimulation
from app.services.simulation import SimulatedOption, SimulationFacade

MAX_PROTOCOL_LENGTH = 64

router = APIRouter(prefix="/api/v1", tags=["simulation"])


class PixOut(BaseModel):
    """PIX price of an option."""

    total_com_desconto: PublicMoney


class InstallmentOut(BaseModel):
    """One card installment option."""

    quantidade: int
    valor_parcela: PublicMoney


class CardOut(BaseModel):
    """Card installments of an option."""

    parcelas: list[InstallmentOut]


class OptionOut(BaseModel):
    """One payment option: ``{tipo, valor_base, pix, cartao_credito}``."""

    tipo: PaymentOption
    valor_base: PublicMoney
    pix: PixOut
    cartao_credito: CardOut


class SimulationOut(BaseModel):
    """Body of the simulation: ``{opcoes}``."""

    opcoes: list[OptionOut]


def get_simulation_facade(request: Request) -> SimulationFacade:
    """Dependency: the facade created on startup."""

    return request.app.state.simulation_facade


def to_option_out(simulated: SimulatedOption) -> OptionOut:
    """Maps a simulated option to the public format."""

    pix = simulated.methods[PaymentForm.PIX]
    card = simulated.methods[PaymentForm.CARTAO_CREDITO]
    if not isinstance(pix, PixSimulation) or not isinstance(card, CardSimulation):
        raise TypeError("PIX and card simulations are required by the public contract.")

    return OptionOut(
        tipo=simulated.option,
        valor_base=simulated.base_amount,
        pix=PixOut(total_com_desconto=pix.total_with_discount),
        cartao_credito=CardOut(
            parcelas=[
                InstallmentOut(quantidade=item.quantity, valor_parcela=item.amount)
                for item in card.installments
            ]
        ),
    )


@router.get("/consultas/{protocolo}/pagamentos", response_model=SimulationOut)
async def simulate_payment(
    protocolo: Annotated[str, Path(min_length=1, max_length=MAX_PROTOCOL_LENGTH)],
    facade: Annotated[SimulationFacade, Depends(get_simulation_facade)],
) -> SimulationOut:
    """Returns the payment options of a search: 404 unknown; 409 pending, failed or expired."""

    simulated = await facade.simulate(protocolo)

    return SimulationOut(opcoes=[to_option_out(item) for item in simulated])
