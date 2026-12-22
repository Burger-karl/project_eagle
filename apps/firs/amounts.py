"""
Invoice amounts, computed the way NRS/DigiTax computes them.

DigiTax does not take a VAT amount on POST /invoices: it computes each line as
quantity x unit price and the VAT per tax category from the rate. To make sure
NRS records exactly the amount on Eagle's invoice, every mapper finishes with
`finalise_amounts()`, which:

    1. moves legacy VAT rates (5%, before Feb 2020) to the current 7.5%
    2. applies an invoice-level discount to the lines
    3. reconciles the lines to the invoice's own net total (rounding goes on the
       last line; a real difference is refused, never sent)
    4. computes VAT per category on the summed net, rounded half-up to the kobo,
       and sets net / VAT / gross / payable on the invoice from that

Line VAT amounts are informational and add up exactly to the invoice VAT.
`nrs_totals()` runs the same arithmetic on a DigiTax payload, so the adapter
can check a payload before sending it.
"""

from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, Iterable, List, Optional, Tuple

STANDARD_VAT_RATE = Decimal("7.5")
LEGACY_VAT_RATES = {Decimal("5")}           # percent; replaced by STANDARD_VAT_RATE
RECONCILE_TOLERANCE = Decimal("1.00")       # naira: more than this is a real difference
KOBO = Decimal("0.01")


class AmountMismatch(ValueError):
    """The lines do not add up to the invoice, so it must not be sent."""


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(KOBO, rounding=ROUND_HALF_UP)


def vat_on(net, rate_percent) -> Decimal:
    """VAT the NRS way: on the net, rounded half-up to the kobo."""
    return (Decimal(str(net)) * Decimal(str(rate_percent)) / 100).quantize(KOBO, rounding=ROUND_HALF_UP)


def normalise_vat_rate(rate) -> Decimal:
    """Percent. None/blank -> 7.5; legacy 5% -> 7.5%."""
    if rate is None or rate == "":
        return STANDARD_VAT_RATE
    rate = Decimal(str(rate))
    if 0 < rate <= 1:          # given as a fraction (0.075)
        rate = rate * 100
    return STANDARD_VAT_RATE if rate in LEGACY_VAT_RATES else rate


def category_for(rate: Decimal, current: str = "") -> str:
    if current == "E":
        return "E"
    return "S" if rate > 0 else "Z"


def finalise_amounts(mapped: Dict, *, invoice_net=None, discount_percent=0) -> Dict:
    """
    Make `mapped` internally consistent and NRS-exact. Changes it in place and returns it.

    invoice_net:      the source document's net total (after any discount), the amount the
                      lines must add up to. None = trust the lines.
    discount_percent: invoice-level discount to spread over the lines (Sage InvNum.InvDisc).
    """
    lines: List[Dict] = mapped.get("lines") or []
    if not lines:
        raise AmountMismatch("Invoice has no lines")

    factor = 1 - Decimal(str(discount_percent or 0)) / 100
    for line in lines:
        rate = normalise_vat_rate(line.get("vat_rate"))
        line["vat_rate"] = float(rate)
        line["tax_category"] = category_for(rate, str(line.get("tax_category") or ""))
        net = Decimal(str(line.get("line_net_amount") or 0))
        line["line_net_amount"] = money(net * factor)

    total = sum((Decimal(str(l["line_net_amount"])) for l in lines), Decimal("0"))
    if invoice_net is not None:
        target = money(invoice_net)
        diff = target - total
        if abs(diff) > RECONCILE_TOLERANCE:
            raise AmountMismatch(
                f"Lines add up to {total:,.2f} but the invoice net is {target:,.2f}. "
                "Not sent, so NRS cannot record a different amount; check the invoice lines."
            )
        if diff:
            _last_nonzero(lines)["line_net_amount"] += diff
            total = target

    # VAT per (category, rate) on the summed net, then shared out over the lines
    groups: "OrderedDict[Tuple[str, Decimal], List[Dict]]" = OrderedDict()
    for line in lines:
        groups.setdefault((line["tax_category"], Decimal(str(line["vat_rate"]))), []).append(line)
    vat_total = Decimal("0")
    for (category, rate), group in groups.items():
        group_net = sum((l["line_net_amount"] for l in group), Decimal("0"))
        group_vat = vat_on(group_net, rate) if category != "E" else Decimal("0")
        vat_total += group_vat
        allocated = Decimal("0")
        for i, line in enumerate(group):
            share = group_vat - allocated if i == len(group) - 1 else vat_on(line["line_net_amount"], rate)
            if category == "E":
                share = Decimal("0")
            line["vat_amount"] = share
            allocated += share

    for line in lines:
        qty = Decimal(str(line.get("quantity") or 1)) or Decimal("1")
        line["unit_price"] = float((line["line_net_amount"] / qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        line["line_net_amount"] = float(line["line_net_amount"])
        line["vat_amount"] = float(line["vat_amount"])

    mapped["net_amount"] = money(total)
    mapped["vat_amount"] = money(vat_total)
    mapped["gross_amount"] = money(total + vat_total)
    mapped["payable_amount"] = mapped["gross_amount"]
    return mapped


def _last_nonzero(lines: List[Dict]) -> Dict:
    for line in reversed(lines):
        if line["line_net_amount"]:
            return line
    return lines[-1]


def nrs_totals(items: Iterable[Dict]) -> Dict[str, Decimal]:
    """
    Totals DigiTax will compute for payload items (tax_rate as a 0-1 fraction):
    line = quantity x unit price (to the kobo); VAT per category on the summed net.
    """
    net = Decimal("0")
    by_cat: "OrderedDict[Tuple[str, Decimal], Decimal]" = OrderedDict()
    for item in items:
        line = money(Decimal(str(item.get("quantity", 0))) * Decimal(str(item.get("unit_price", 0))))
        net += line
        key = (str(item.get("tax_category_code")), Decimal(str(item.get("tax_rate", 0))))
        by_cat[key] = by_cat.get(key, Decimal("0")) + line
    vat = sum((vat_on(n, rate * 100) for (_, rate), n in by_cat.items()), Decimal("0"))
    return {"net": net, "vat": vat, "payable": net + vat}


def exact_quantity_and_price(quantity, line_net) -> Optional[Tuple[float, float]]:
    """(quantity, unit price to the kobo) whose product is exactly line_net, or None."""
    qty = Decimal(str(quantity or 1)) or Decimal("1")
    net = money(line_net)
    price = (net / qty).quantize(KOBO, rounding=ROUND_HALF_UP)
    if money(qty * price) == net:
        return float(qty), float(price)
    return None
