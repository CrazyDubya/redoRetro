"""Data-driven autonomous adjudication for the first living-world slice.

The runtime advances canonical time and lets registered schedules, needs,
recipes, contracts, and social opportunities produce actions.  The fixture
only supplies those data declarations; it does not call meal, shopping,
production, or rumor commands itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from .enterprise import advance_shipments, compete, create_contract, dispatch_contract
from .bank import advance_finance
from .employment import charge_household_expense, pay_wages
from .living import meet, produce, propagate_information, recollect, revise_belief, witness_event
from .insurance import advance_claims
from .merchant import evaluate_merchant_route
from .ocean import book_ocean_trade
from .market import buy, quote, refresh_market
from .households import advance_household_support, fund_household_shopper, household_food_evidence, refund_household_shopper
from .model import Actor, World, require_finite
from .realestate import advance_rents
from .simulation import _start_next_leg, route_path, tick
from .transport import advance_asset_services, advance_failed_cargo_recovery, advance_services, dispatch_freight, settle_operating_cost


@dataclass(frozen=True)
class DockIncident:
    at: datetime
    proposition: str = "dock-incident"
    description: str = "a cargo seal was broken at the dock"


def _record_working_day(world: World, actor: Actor) -> bool:
    return bool(actor.work_hours_by_day.get(world.now.date().isoformat(), 0.0))


def _bounded_encounters(world: World, location_id: str) -> tuple[tuple[str, str], ...]:
    patrons = [actor for actor in world.actors.values() if actor.location_id == location_id and actor.traveling_to is None]
    world.random.shuffle(patrons)
    # A social opportunity produces a small number of encounters.  It is not
    # a complete graph and it does not create knowledge by itself.
    encounters = tuple((first.id, second.id) for first, second in zip(patrons[::2], patrons[1::2]))
    for first_id, second_id in encounters:
        first, second = world.actors[first_id], world.actors[second_id]
        meet(world, first.id, second.id, location_id=location_id)
    return encounters


def _has_near_term_obligation(world: World, actor: Actor) -> bool:
    if actor.current_activity and (actor.current_activity.startswith("work") or actor.current_activity.startswith("inspect")):
        return True
    if actor.schedule_override_until is not None and world.now < actor.schedule_override_until:
        return True
    hour = world.now.hour
    return any(
        entry.activity.startswith(("work", "inspect"))
        and hour <= entry.start_hour <= hour + 2
        for entry in actor.schedule
    )


def _food_trip_conflicts_with_work(world: World, actor: Actor, shop_id: str) -> bool:
    hour = world.now.hour
    starts = [
        (entry.start_hour - hour) % 24 or 24
        for entry in actor.schedule
        if entry.activity.startswith(("work", "inspect")) and entry.start_hour != hour
    ]
    if not starts:
        return False
    residence_id = world.households[actor.household_id].residence_id if actor.household_id else actor.location_id
    to_shop = route_path(world, actor.location_id, shop_id)
    home_path = route_path(world, shop_id, residence_id)
    travel_hours = sum(max(1.0, route.travel_days * 24.0) for route in [*to_shop, *home_path])
    return travel_hours + 1 >= min(starts)


def _adjudicate_food_need(world: World) -> None:
    shop_id = world.runtime.get("food_market_place", "shop")
    player_actor_id = world.runtime.get("player_actor_id")
    for household in world.households.values():
        members = [world.actors[actor_id] for actor_id in household.members]
        desired = max(1.0, len(members) * 1.5)
        held = world.quantity_held(household.id, "bread")
        need = max(0.0, desired - held)
        for actor in members:
            actor.needs["food"] = need
        if need <= 0 or any(actor.active_task in {"acquire food", "return with food"} for actor in members):
            continue
        shopper = next(
            (
                actor
                for actor in members
                if actor.id != player_actor_id
                if actor.traveling_to is None
                and actor.active_task is None
                and not _has_near_term_obligation(world, actor)
                and not _food_trip_conflicts_with_work(world, actor, shop_id)
            ),
            None,
        )
        if shopper is None:
            continue
        if household.arrangement != "unspecified":
            cost = quote(world, world.runtime.get("food_market_id", "shop-market"), "bread", 1, side="buy").total
            if not fund_household_shopper(world, shopper.id, cost):
                continue
        shopper.active_task = "acquire food"
        shopper.task_target_location_id = shop_id
        shopper.current_activity = shopper.intention = "acquire food"
        if shopper.location_id != shop_id:
            _start_next_leg(world, shopper, shop_id)
        else:
            world.record("intention_eligible", f"{shopper.id} can acquire household food", actors=[shopper.id], entities=[household.id])


def _complete_food_task(world: World, actor: Actor) -> None:
    if actor.id == world.runtime.get("player_actor_id"):
        return
    if actor.active_task not in {"acquire food", "return with food"} or actor.traveling_to is not None:
        return
    household = world.households.get(actor.household_id or "")
    if household is None:
        actor.active_task = None
        return
    if actor.location_id == world.runtime.get("food_market_place", "shop"):
        market_id = world.runtime.get("food_market_id", "shop-market")
        if household.arrangement != "unspecified" and actor.active_task == "acquire food":
            cost = quote(world, market_id, "bread", 1, side="buy").total
            fund_household_shopper(world, actor.id, cost)
        if actor.money > 0:
            try:
                buy(world, actor.id, market_id, "bread", 1, causes=world.runtime.get("_household_shopping_causes", {}).get(actor.id, ()))
                world.runtime.get("_household_shopping_causes", {}).pop(actor.id, None)
                actor.active_task = "return with food"
                actor.task_target_location_id = household.residence_id
                actor.current_activity = actor.intention = "return with food"
                _start_next_leg(world, actor, household.residence_id)
            except ValueError:
                if household.arrangement != "unspecified":
                    refund_household_shopper(world, actor.id)
                world.record("need_unmet", f"{actor.id} could not afford or find household food", actors=[actor.id], entities=[household.id])
                actor.active_task = "return with food"
                actor.task_target_location_id = household.residence_id
                actor.current_activity = actor.intention = "return with food"
                _start_next_leg(world, actor, household.residence_id)
        else:
            world.record("need_unmet", f"{actor.id} had no cash for household food", actors=[actor.id], entities=[household.id])
        return
    if actor.active_task == "return with food" and actor.location_id == household.residence_id:
        if world.quantity_held(actor.id, "bread") >= 1:
            purchase_causes = household_food_evidence(world, actor.id, 1)[1] if household.arrangement != "unspecified" else ()
            world.transfer_goods(
                "bread",
                1,
                from_holder=actor.id,
                to_holder=household.id,
                to_owner=household.id,
                reason="shopper delivered food home",
                causes=purchase_causes,
            )
        else:
            world.record("need_unmet", f"{actor.id} returned without household food", actors=[actor.id], entities=[household.id])
        actor.active_task = None
        actor.task_target_location_id = None
        actor.current_activity = actor.intention = "at home"
        world.record("need_satisfied", f"{household.id} received food at home", actors=[actor.id], entities=[household.id])


def _consume_meal(world: World, actor: Actor) -> None:
    if actor.id == world.runtime.get("player_actor_id"):
        return
    if actor.current_activity != "eat" or actor.traveling_to is not None:
        return
    household = world.households.get(actor.household_id or "")
    if household is None or actor.location_id != household.residence_id:
        return
    if household.arrangement != "unspecified":
        if world.quantity_held(household.id, "bread") >= 1:
            lot_ids, delivery_causes = household_food_evidence(world, household.id, 1)
            world.consume_goods(household.id, "bread", 1, lot_ids=lot_ids, causes=delivery_causes, reason="household member consumed food")
            actor.health = min(1.0, actor.health + 0.01)
            world.record("meal", f"{actor.id} ate household food", actors=[actor.id], entities=[household.id],
                         causes=[world.events[-1].id])
        else:
            actor.health = max(0.2, actor.health - 0.02)
            world.record("hunger", f"{actor.id} missed a meal", actors=[actor.id], entities=[household.id])
        return
    if world.quantity_held(household.id, "bread") >= 1:
        consumed = world.consume_goods(household.id, "bread", 1, reason="household consumed food")
        for member_id in household.members:
            member = world.actors[member_id]
            member.needs["food"] = max(0.0, member.needs.get("food", 0.0) - 1.0)
            member.health = min(1.0, member.health + 0.01)
        world.record("meal", f"{household.id} ate a meal", actors=household.members, entities=[household.id, *consumed])
    else:
        for member_id in household.members:
            member = world.actors[member_id]
            member.health = max(0.2, member.health - 0.02)
        world.record("hunger", f"{household.id} missed a meal", actors=household.members, entities=[household.id])


def _has_open_flow(world: World, seller_id: str, buyer_id: str, good_id: str) -> bool:
    return any(
        contract.seller_id == seller_id and contract.buyer_id == buyer_id and contract.good_type_id == good_id
        and contract.status in {"open", "allocated", "in_transit"}
        for contract in world.contracts.values()
    )


def _matching_transport_services(world: World, contract) -> list[tuple]:
    services = tuple(world.runtime.get("transport_services", ()))
    return [
        service for service in services
        if len(service) >= 3
        and world.transport_facilities.get(service[1]) is not None
        and world.transport_facilities.get(service[2]) is not None
        and world.transport_facilities[service[1]].place_id == contract.origin_id
        and world.transport_facilities[service[2]].place_id == contract.destination_id
    ]


def _matching_freight_plans(world: World, contract) -> list[dict]:
    return [
        plan for plan in world.runtime.get("freight_plans", ())
        if plan.get("origin_id") == contract.origin_id
        and plan.get("destination_id") == contract.destination_id
        and (not plan.get("good_type_ids") or contract.good_type_id in plan["good_type_ids"])
    ]


def _record_contract_dispatch_deferred(world: World, contract_id: str, reason: str) -> None:
    """Make a pending commercial dispatch observable without event flooding."""
    deferred = world.runtime.setdefault("_contract_dispatch_deferred", {})
    if deferred.get(contract_id) == reason:
        return
    deferred[contract_id] = reason
    contract = world.contracts[contract_id]
    world.record(
        "contract_dispatch_deferred",
        f"{contract.id} dispatch deferred",
        actors=[contract.seller_id, contract.buyer_id],
        entities=[contract.id, contract.good_type_id],
        data={"reason": reason},
    )


def _clear_contract_dispatch_deferred(world: World, contract_id: str) -> None:
    world.runtime.get("_contract_dispatch_deferred", {}).pop(contract_id, None)


def _dispatch_commercial_contract(world: World, contract_id: str) -> bool:
    """Let declared carrier services compete for an economic obligation.

    The fixture declares which facilities participate in a recurring service;
    availability, capacity, route conditions and assignment conflicts remain
    canonical transport decisions.  If no service is configured for a flow,
    the existing non-carrier shipment path remains the compatible default.
    """
    contract = world.contracts[contract_id]
    last_error: str | None = None
    for plan in _matching_freight_plans(world, contract):
        try:
            dispatch_freight(
                world,
                contract_id,
                carrier_id=plan["carrier_plan"][0],
                origin_facility_id=plan["origin_facility_id"],
                destination_facility_id=plan["destination_facility_id"],
                loading_hours=float(plan.get("loading_hours", 1.0)),
                unloading_hours=float(plan.get("unloading_hours", 1.0)),
                carrier_plan=tuple(plan["carrier_plan"]),
                relay_leg_counts=tuple(plan["relay_leg_counts"]),
                route_ids=tuple(plan["route_ids"]),
            )
            _clear_contract_dispatch_deferred(world, contract.id)
            return True
        except (KeyError, ValueError) as exc:
            last_error = str(exc)
            continue
    if _matching_freight_plans(world, contract):
        # A declared multimodal plan is authoritative.  Do not fall back to
        # the legacy shipment engine when its physical carriers are busy or
        # under-supplied; that would bypass the transfer yard and create a
        # second topology for the same commercial flow.
        _record_contract_dispatch_deferred(world, contract.id, last_error or "no eligible multimodal carrier")
        return False
    matching = _matching_transport_services(world, contract)
    if not matching:
        dispatch_contract(world, contract_id)
        _clear_contract_dispatch_deferred(world, contract.id)
        return True
    for carrier_id, origin_facility_id, destination_facility_id, *handling in matching:
        try:
            dispatch_freight(
                world,
                contract_id,
                carrier_id=carrier_id,
                origin_facility_id=origin_facility_id,
                destination_facility_id=destination_facility_id,
                loading_hours=float(handling[0]) if handling else 1.0,
                unloading_hours=float(handling[1]) if len(handling) > 1 else 1.0,
            )
            _clear_contract_dispatch_deferred(world, contract.id)
            return True
        except (KeyError, ValueError) as exc:
            # A unavailable carrier leaves the contract open/allocated for a
            # later adjudication rather than creating a teleporting fallback.
            last_error = str(exc)
            continue
    _record_contract_dispatch_deferred(world, contract.id, last_error or "no eligible carrier")
    return False


def _adjudicate_businesses(world: World) -> None:
    # Input and output flows are data registered by the fixture.  The runtime
    # does not know that one of them is a mill or a bakery.
    for contract in list(world.contracts.values()):
        if contract.status == "open" and (_matching_transport_services(world, contract) or _matching_freight_plans(world, contract)):
            _dispatch_commercial_contract(world, contract.id)
    for seller_id, buyer_id, good_id, quantity, price in world.runtime.get("input_flows", ()):
        if world.quantity_held(buyer_id, good_id) >= quantity or world.quantity_held(seller_id, good_id) < quantity or _has_open_flow(world, seller_id, buyer_id, good_id):
            continue
        contract = create_contract(
            world, seller_id, buyer_id, good_id, quantity, price,
            origin_id=world.businesses[seller_id].location_id,
            destination_id=world.businesses[buyer_id].location_id,
            due_days=1,
        )
        if contract.status == "open":
            _dispatch_commercial_contract(world, contract.id)

    for business_id, recipes in world.recipes.items():
        business = world.businesses[business_id]
        if not any(_record_working_day(world, world.actors[actor_id]) for actor_id in business.employees):
            continue
        for recipe in recipes:
            target = business.inventory_targets.get(recipe.output_good_id, recipe.output_quantity)
            if world.quantity_held(business.id, recipe.output_good_id) >= target:
                continue
            capacity = business.production_capacity.get(recipe.id, 1.0)
            needed_output = max(0.0, target - world.quantity_held(business.id, recipe.output_good_id))
            batches = min(capacity, needed_output / recipe.output_quantity)
            for good_id, quantity in recipe.inputs.items():
                if quantity > 0:
                    batches = min(batches, world.quantity_held(business.id, good_id) / quantity)
            if batches > 1e-9:
                produce(world, business.id, recipe, scale=batches)
    for seller_id, buyer_id, good_id, quantity, price in world.runtime.get("business_flows", ()):
        seller = world.businesses[seller_id]
        buyer = world.businesses[buyer_id]
        if world.quantity_held(seller.id, good_id) < quantity or _has_open_flow(world, seller_id, buyer_id, good_id):
            continue
        contract = create_contract(
            world, seller_id, buyer_id, good_id, quantity, price,
            origin_id=seller.location_id, destination_id=buyer.location_id, due_days=1,
        )
        if contract.status == "open":
            _dispatch_commercial_contract(world, contract.id)


def _adjudicate_merchant_routes(world: World) -> None:
    """Let registered merchant services act on current physical price spreads.

    A route plan is declarative configuration: it names the service, markets,
    eligible goods and trading parties.  The quote, stock reservation,
    carrier assignment and settlement remain the canonical Ocean Trader and
    freight transitions.
    """
    for plan in world.runtime.get("merchant_route_plans", ()):
        service_id = plan["service_id"]
        service = world.transport_services.get(service_id)
        if service is None or service.status not in {"ready", "waiting_asset"}:
            continue
        if service.asset_id in {
            shipment.carrier_id
            for shipment in world.shipments.values()
            if shipment.status not in {"delivered", "failed"} and shipment.carrier_id is not None
        }:
            continue
        parties = plan["parties"]
        try:
            legs = evaluate_merchant_route(
                world,
                service_id,
                tuple(plan["market_ids"]),
                tuple(plan["good_type_ids"]),
                fuel_price=float(plan.get("fuel_price", 0.0)),
                seller_by_market={market_id: parties[market_id][0] for market_id in plan["market_ids"]},
            )
        except (KeyError, ValueError):
            continue
        for leg in legs:
            seller_id = parties[leg.origin_market_id][0]
            buyer_id = parties[leg.destination_market_id][1]
            facility_by_market = plan.get("facility_by_market", {})
            origin_facility_id = facility_by_market.get(
                leg.origin_market_id,
                plan.get("origin_facility_id"),
            )
            destination_facility_id = facility_by_market.get(
                leg.destination_market_id,
                plan.get("destination_facility_id"),
            )
            if origin_facility_id is None or destination_facility_id is None:
                continue
            try:
                book_ocean_trade(
                    world,
                    leg.trade,
                    seller_id=seller_id,
                    buyer_id=buyer_id,
                    origin_facility_id=origin_facility_id,
                    destination_facility_id=destination_facility_id,
                    due_days=int(plan.get("due_days", 4)),
                    loading_hours=float(plan.get("loading_hours", 1.0)),
                    unloading_hours=float(plan.get("unloading_hours", 1.0)),
                    service_id=service_id,
                )
            except (KeyError, ValueError):
                continue
            break
def _settle_day(world: World) -> None:
    for business_id in world.businesses:
        pay_wages(world, business_id)
    for household in world.households.values():
        if household.daily_expenses > 0 and household.members:
            charge_household_expense(world, household.members[0], household.daily_expenses, expense="household costs", payee_id=world.runtime.get("expense_payee"))
    advance_claims(world)
    advance_rents(world)
    _adjudicate_businesses(world)
    for market_id in world.markets:
        refresh_market(world, market_id)
    for market_id, good_id in world.runtime.get("competition_markets", ()):
        compete(world, market_id, good_id)


def _inject_external_event(world: World, incident: DockIncident) -> None:
    seen = world.runtime.setdefault("external_events", set())
    if incident.proposition in seen:
        return
    if world.now != incident.at:
        return
    event = world.record("incident", incident.description, entities=["dock", "warehouse"])
    witnesses = [actor.id for actor in world.actors.values() if actor.location_id == "dock" and actor.traveling_to is None]
    observations = witness_event(world, event_id=event.id, content="I saw a cargo seal broken", witnesses=witnesses)
    for index, observation in enumerate(observations):
        if index == 0:
            recollect(world, observation.id, content="I saw someone near the cargo seal", confidence=0.45)
        actor = world.actors[observation.witness_id]
        actor.knowledge[incident.proposition] = observation.id
        revise_belief(
            world,
            actor.id,
            incident.proposition,
            world.observations[observation.id].recollection or observation.content,
            truthful=True,
            source_kind="observation",
            source_id=observation.id,
        )
    seen.add(incident.proposition)


def adjudicate_hour(world: World, *, external_events: Iterable[DockIncident] = ()) -> None:
    advance_household_support(world)
    _adjudicate_food_need(world)
    for incident in external_events:
        _inject_external_event(world, incident)
    for actor in world.actors.values():
        _complete_food_task(world, actor)
        _consume_meal(world, actor)
    encounter_pairs: list[tuple[str, str]] = []
    encounter_locations = {
        actor.location_id
        for actor in world.actors.values()
        if actor.current_activity == "visit tavern" and actor.location_id == "tavern" and actor.traveling_to is None
    }
    for location_id in sorted(encounter_locations):
        encounter_pairs.extend(_bounded_encounters(world, location_id))
    world.runtime["active_encounters"] = tuple(encounter_pairs)
    world.runtime["active_encounter_at"] = world.now
    if 18 <= world.now.hour < 22:
        patrons = [actor for actor in world.actors.values() if actor.location_id == "tavern" and actor.traveling_to is None]
        if patrons:
            propositions = {proposition for actor in patrons for proposition in actor.beliefs}
            for proposition in propositions:
                propagate_information(
                    world,
                    proposition=proposition,
                    location_id="tavern",
                    encounter_pairs=world.runtime.get("active_encounters", ()),
                )
    if world.now.hour == 17:
        _adjudicate_businesses(world)
    _adjudicate_merchant_routes(world)


def advance_world(world: World, hours: float = 1, *, external_events: Iterable[DockIncident] = ()) -> None:
    require_finite(hours, "world time")
    if hours < 0:
        raise ValueError("time cannot move backwards")
    incidents = tuple(external_events)
    remaining = float(hours)
    while remaining > 1e-9:
        step = min(1.0, remaining)
        if world.now.hour == 23:
            _settle_day(world)
        tick(world, step)
        advance_failed_cargo_recovery(world)
        advance_shipments(world, step)
        freight_assets = set(world.runtime.pop("_freight_advanced_assets", set()))
        # A service that has just reached a stop can accept a profitable
        # cargo decision before its empty timetable leg departs.  This keeps
        # service scheduling and commercial booking on the same clock boundary
        # instead of letting the timetable move the asset past the stop first.
        _adjudicate_merchant_routes(world)
        # Ordered carrier services are part of the normal world clock.  Tests
        # may advance them directly, but a registered service must also run
        # autonomously during ordinary simulation.  A service-backed carrier
        # gets one shared hour, never one hour in freight plus another hour in
        # its timetable service during the same world tick.
        advance_services(world, step, excluded_asset_ids=freight_assets)
        for asset in world.transport_assets.values():
            if asset.operating_cost_due > 1e-9:
                settle_operating_cost(world, asset.id)
        advance_asset_services(world)
        # Financial obligations are ordinary world-clock participants.  The
        # kernels remain callable for focused operations, while live accounts
        # and loans accrue without a scenario script having to remember them.
        advance_finance(world)
        adjudicate_hour(world, external_events=incidents)
        remaining -= step


def run(world: World, days: int, *, external_events: Iterable[DockIncident] = ()) -> World:
    for _ in range(days * 24):
        advance_world(world, 1, external_events=external_events)
    return world
