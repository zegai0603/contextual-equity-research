"""Source-scoped earnings forecast after an issuer separates a discontinued business."""

import json
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup

from quant_research.adapters.sec import sec_submission_header
from quant_research.domain.financials import (
    CapitalClaim,
    CashStatus,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    PeriodType,
    SBCTreatment,
    SourceReference,
)
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    authenticated_sec_submission_document,
    inline_primary_number,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_earnings_has_fact,
    primary_earnings_namespace,
    primary_earnings_other_income_ambiguous,
    primary_earnings_row,
    primary_hidden_element,
    primary_proof,
    treasury_duration_context,
)
from quant_research.processing.normalize import _html_to_text, sec_submission_documents
from quant_research.processing.parent_earnings_forecast import parent_earnings_forecast

CONTINUING_PARENT_CONTRACT = "separated-continuing-parent-earnings.v1"


def primary_continuing_parent_earnings(
    issuer_cik: str, as_of: datetime, documents: Iterable[RawDocument]
) -> dict[str, Any]:

    soups = []
    issuer = issuer_cik.zfill(10)
    facts = {"cik": issuer}
    sources: list[FinancialMetric] = []

    def metric(
        name: str,
        value: Decimal,
        raw: RawDocument,
        evidence: Any,
        bounds: tuple[str, str],
        *,
        adjusted: bool = False,
        instant: bool = False,
    ) -> FinancialMetric:
        result = FinancialMetric(
            metric_id=f"{raw.provider_id}:{name}:{bounds[0]}:{bounds[1]}",
            metric_name=name,
            value=value,
            unit=MetricUnit.CURRENCY,
            currency="USD",
            fiscal_period="/".join(bounds),
            period_type=PeriodType.INSTANT
            if instant
            else PeriodType.ANNUAL
            if (date.fromisoformat(bounds[1]) - date.fromisoformat(bounds[0])).days >= 350
            else PeriodType.YEAR_TO_DATE,
            as_of=max(
                raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at
            ).astimezone(UTC),
            status=MetricStatus.REPORTED,
            source=SourceReference(
                document=raw.provider_id,
                url=str(raw.canonical_url),
                location=json.dumps(evidence, sort_keys=True),
            ),
            gaap_status=GAAPStatus.NON_GAAP if adjusted else GAAPStatus.GAAP,
            capital_claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            cash_status=CashStatus.NON_CASH,
            sbc_treatment=SBCTreatment.INCLUDED,
            confidence=0.9,
        )
        sources.append(result)
        return result

    def numbers(line: str) -> list[Decimal]:
        cells = [c.strip().replace(" ", "").replace(",", "") for c in line.split("|")[1:]]
        return [
            Decimal(c.strip("()")) * (-1 if c.startswith("(") else 1)
            if c not in {"—", "–", "-"}
            else Decimal(0)
            for c in cells
            if re.fullmatch(r"\(?-?\d+(?:\.\d+)?\)?|[—–-]", c)
        ]

    def period(
        raw: RawDocument,
        soup: Any,
        bounds: tuple[str, str],
        *,
        forecast_operand: bool = True,
    ) -> dict[str, Any]:
        selected, units = primary_duration_rows(
            soup, {"start": bounds[0], "end": bounds[1]}, issuer
        )
        income = [
            t
            for t in soup.find_all("table")
            if all(
                primary_earnings_has_fact(t, name, selected)
                for name in ("OperatingIncomeLoss", "IncomeTaxExpenseBenefit", "NetIncomeLoss")
            )
        ]
        if len(income) != 1:
            raise ValueError("continuing income statement unavailable")
        statement = _html_to_text(str(income[0]).encode())[0]
        if re.search(r"non.?controlling|preferred|participating securit", statement, re.I):
            raise ValueError("continuing common ownership attribution unavailable")
        for row in income[0].find_all("tr"):
            line = _html_to_text(str(row).encode())[0]
            if line.partition("|")[0].strip() and numbers(line):
                bound = [
                    fact
                    for fact in row.find_all("ix:nonfraction")
                    if treasury_duration_context(
                        soup.find("xbrli:context", attrs={"id": fact.get("contextref")}), issuer
                    )
                    == bounds
                    and primary_earnings_namespace(fact)
                    and inline_primary_number(fact) is not None
                    and not any(primary_hidden_element(node) for node in (fact, *fact.parents))
                ]
                if not bound:
                    raise ValueError("unbound income statement operand")
        rows = [
            r
            for tr in income[0].find_all("tr")
            if (r := primary_earnings_row(tr, issuer, selected, units)) is not None
        ]
        values = {r["concept"]: Decimal(r["value"]) for r in rows}
        if len(values) != len(rows):
            raise ValueError("duplicate income statement operands")
        if forecast_operand and primary_earnings_other_income_ambiguous(statement, rows):
            raise ValueError("continuing other income incidence unresolved")
        pretax = values[
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"
        ]
        continuing = values.get("IncomeLossFromContinuingOperations", values["NetIncomeLoss"])
        if (
            values["Revenues"] - values["CostsAndExpenses"] != values["OperatingIncomeLoss"]
            or values["OperatingIncomeLoss"]
            - values["PensionExpense"]
            + values["InterestIncomeExpenseNet"]
            != pretax
        ):
            raise ValueError("operating/pretax income crossfoot differs")
        if pretax - values["IncomeTaxExpenseBenefit"] != continuing:
            raise ValueError("continuing income tax crossfoot differs")
        if "IncomeLossFromContinuingOperations" in values and (
            continuing
            + values["IncomeLossFromDiscontinuedOperationsNetOfTaxAttributableToReportingEntity"]
            != values["NetIncomeLoss"]
        ):
            raise ValueError("continuing/discontinued income scope differs")
        signals = []
        for line in _html_to_text(raw.raw_bytes)[0].splitlines():
            if not re.search(r"capitaliz", line, re.I):
                continue
            historical_fee = re.search(
                r"Additionally, in connection with the (\d{4}) Notes, the Company capitalized",
                line,
            )
            if historical_fee and (
                int(historical_fee[1]) >= date.fromisoformat(bounds[0]).year
                or not any(
                    f"Series {historical_fee[1]}-" in table.get_text()
                    and "Total debt" in table.get_text()
                    for table in soup.find_all("table")
                )
            ):
                raise ValueError("historical issuance fee instrument/period differs")
            remaining = re.sub(
                r"(?:Additionally, in connection with the \d{4} Notes, the Company |"
                r"In connection with the \d{4} Class A-2 Notes, the Company )capitalized "
                r"\$\s*[\d.]+ million of debt issuance costs, which are being amortized "
                r"(?:into interest expense over the Anticipated Repayment Dates, utilizing "
                r"the effective interest rate method|as interest expense utilizing the "
                r"effective interest rate method through the [A-Za-z]+ \d{4} "
                r"Anticipated Repayment Date)\.",
                "",
                line,
            )
            if re.search(r"capitaliz", remaining, re.I) and re.search(
                r"interest|(?:stock|share).{0,20}compensation", remaining, re.I
            ):
                raise ValueError("capitalized interest or compensation incidence unresolved")
            if remaining != line:
                signals.append(line)
        for fact in soup.find_all("ix:nonfraction"):
            name = str(fact.get("name", ""))
            if re.search(r"capitaliz", name, re.I) and re.search(
                r"interest|(?:stock|share).*compensation", name, re.I
            ):
                value = inline_primary_number(fact)
                if value is None or value != 0:
                    raise ValueError("capitalized financing or compensation fact unresolved")
        return {
            "primary_proof": primary_proof(raw),
            "start": bounds[0],
            "end": bounds[1],
            "accounting_signals": signals,
            "income_rows": rows,
            "income": str(continuing),
            "statement": statement,
        }

    def tagged(
        soup: Any,
        bounds: tuple[str, str],
        local: str,
        *,
        caption: str,
        discontinued_service: bool = False,
    ) -> dict[str, Any]:
        contexts, units = primary_contexts_and_units(soup)
        found = []
        for tag in soup.find_all(
            "ix:nonfraction", attrs={"name": re.compile(r"[^:]+:" + local + r"$")}
        ):
            context = soup.find("xbrli:context", attrs={"id": tag.get("contextref")})
            if treasury_duration_context(context, issuer) != bounds:
                continue
            if contexts.get(str(tag.get("contextref"))) != ("", issuer, True):
                members = {
                    member.get("dimension"): member.get_text(strip=True)
                    for member in context.find_all("xbrldi:explicitmember")
                }
                if (
                    not discontinued_service
                    or len(members) != 2
                    or members.get("us-gaap:DisposalGroupClassificationAxis")
                    != "us-gaap:DiscontinuedOperationsDisposedOfBySaleMember"
                    or not members.get(
                        "us-gaap:IncomeStatementBalanceSheetAndAdditionalDisclosuresByDisposalGroupsIncludingDiscontinuedOperationsAxis"
                    )
                ):
                    raise ValueError("continuing forecast source scope differs")
            container = tag.find_parent("tr") or tag.find_parent("div") or tag.find_parent("p")
            text = _html_to_text(str(container).encode())[0]
            if not re.search(caption, text, re.I):
                continue
            value = inline_primary_number(tag)
            if (
                value is None
                or units.get(str(tag.get("unitref"))) != "iso4217:USD"
                or str(tag.get("contextref")) not in contexts
                or not primary_earnings_namespace(tag)
                or any(primary_hidden_element(n) for n in (tag, *tag.parents))
            ):
                raise ValueError("invalid continuing forecast source fact")
            found.append(
                {
                    "value": str(value),
                    "source_text": text,
                    "fact": str(tag),
                    "context": str(context),
                }
            )
        if not found or len({Decimal(row["value"]) for row in found}) != 1:
            raise ValueError("continuing forecast source fact missing or conflicting")
        return {"value": found[0]["value"], "observations": found}

    def interest_income(
        soup: Any, bounds: tuple[str, str], comparative_end: str | None = None
    ) -> dict[str, Any]:
        tables = []
        for table in soup.find_all("table"):
            text = _html_to_text(str(table).encode())[0]
            lines = text.splitlines()
            selected = [line for line in lines if line.startswith("Interest income |")]
            if len(selected) == 1 and any(line.startswith("Interest expense |") for line in lines):
                tables.append((table, text, selected[0]))
        if len(tables) != 1:
            raise ValueError("interest income source table unavailable")
        table, text, line = tables[0]
        current = comparative_end is not None
        end = date.fromisoformat(bounds[1])
        headers = [
            [cell.strip() for cell in row.split("|") if cell.strip()]
            for row in text.splitlines()
            if row.startswith("|") and row.strip("| ")
        ]
        expected_headers = [[str(end.year), str(end.year - 1)]]
        if comparative_end is not None:
            prior = date.fromisoformat(comparative_end)
            dates = [f"{day.strftime('%B')} {day.day}, {day.year}" for day in (end, prior)]
            expected_headers = [["Quarter", "Year-to-date"], dates * 2]
        ancestors = {id(parent) for parent in table.parents}
        caption = next(
            (node for node in table.find_all_previous(["div", "p"]) if id(node) not in ancestors),
            None,
        )
        unit_caption = _html_to_text(str(caption).encode())[0]
        if headers != expected_headers or not re.search(r"\bin thousands\b", unit_caption, re.I):
            raise ValueError("interest income source column/unit differs")
        values = numbers(line)
        if (
            len(values) != (4 if current else 2)
            or str(date.fromisoformat(bounds[1]).year) not in text
        ):
            raise ValueError("interest income source period differs")
        return {"value": str(-values[2 if current else 0] * 1000), "source_text": text}

    def financing_reserves(
        raw: RawDocument, soup: Any, bounds: tuple[str, str], annual_end: str
    ) -> list[dict[str, Any]]:
        tables = [
            table
            for table in soup.find_all("table")
            if "Total debt |" in _html_to_text(str(table).encode())[0]
            and "Variable Funding Notes" in table.get_text()
        ]
        if len(tables) != 1:
            raise ValueError("current financing source inventory unavailable")
        node = tables[0]
        table = _html_to_text(str(node).encode())[0]
        end = date.fromisoformat(bounds[1])
        prior_end = date.fromisoformat(annual_end)
        headers = [
            [cell.strip() for cell in row.split("|") if cell.strip()]
            for row in table.splitlines()
            if row.startswith("|") and row.strip("| ")
        ]
        ancestors = {id(parent) for parent in node.parents}
        caption = next(
            (p for p in node.find_all_previous(["p", "div"]) if id(p) not in ancestors), None
        )
        if headers != [
            [f"{d.strftime('%B')} {d.day}, {d.year}" for d in (end, prior_end)]
        ] or not re.search(
            r"Long-term debt obligations consist of the following.*in thousands",
            _html_to_text(str(caption).encode())[0],
        ):
            raise ValueError("financing source column date differs")
        fixed = {}
        inventory = {}
        for line in table.splitlines():
            if line.partition("|")[0].strip() and "|" in line:
                label = line.partition("|")[0].strip()
                amounts = numbers(line)
                if label in inventory or len(amounts) != 2:
                    raise ValueError("financing source inventory differs")
                inventory[label] = amounts
            match = re.match(
                r"Series (\d{4}-\d) ([\d.]+) % Fixed Rate Class (A-\d(?:-[IVX]+)?) Notes \|", line
            )
            if match:
                values = numbers(line)
                if len(values) != 2:
                    raise ValueError("financing principal columns differ")
                identity = (match[1], match[3])
                if identity in fixed:
                    raise ValueError("duplicate financing source tranche")
                fixed[identity] = (Decimal(match[2]) / 100, values, line)
        new = [(key, value) for key, value in fixed.items() if value[1][0] > 0 and value[1][1] == 0]
        variable = [
            line
            for line in table.splitlines()
            if line.startswith("Series ") and "Variable Funding Notes" in line
        ]
        if len(new) != 1 or len(variable) != 1:
            raise ValueError("refinancing tranche inventory differs")
        key, (coupon, balances, new_line) = new[0]
        variable_rate = re.search(
            rf"variable interest rate of ([\d.]+) % at {end.strftime('%B')} "
            rf"{end.day}, {end.year} \|",
            variable[0],
        )
        draw = numbers(variable[0])
        if (
            not variable_rate
            or len(draw) != 2
            or draw[1] != 0
            or not variable[0].startswith(f"Series {key[0]} ")
        ):
            raise ValueError("current draw source scope differs")
        summary_labels = (
            "Finance lease obligations and other debt",
            "Total debt",
            "Less current maturities of long-term debt",
            "Less unamortized debt issuance costs",
            "Long-term debt",
        )
        expected_labels = {value[2].partition("|")[0].strip() for value in fixed.values()}
        expected_labels.update((variable[0].partition("|")[0].strip(), *summary_labels))
        if set(inventory) != expected_labels:
            raise ValueError("unbound financing source row")
        contexts, units = primary_contexts_and_units(soup)
        for index, report_end in enumerate((bounds[1], annual_end)):
            principal = sum(value[1][index] for value in fixed.values()) + draw[index]
            principal += inventory[summary_labels[0]][index]
            carrying = principal + sum(inventory[label][index] for label in summary_labels[2:4])
            if (
                principal != inventory["Total debt"][index]
                or carrying != inventory["Long-term debt"][index]
            ):
                raise ValueError("financing debt crossfoot differs")
            reported = {
                inline_primary_number(fact)
                for fact in soup.find_all(
                    "ix:nonfraction",
                    attrs={"name": "us-gaap:LongTermDebtAndCapitalLeaseObligations"},
                )
                if contexts.get(str(fact.get("contextref"))) == (report_end, issuer, True)
                and units.get(str(fact.get("unitref"))) == "iso4217:USD"
                and primary_earnings_namespace(fact)
                and not any(primary_hidden_element(n) for n in (fact, *fact.parents))
            }
            if reported != {carrying * 1000}:
                raise ValueError("financing debt balance sheet tie differs")
        new_subject = f"{key[0].split('-')[0]} Class {key[1]} Notes"
        lines = _html_to_text(raw.raw_bytes)[0].splitlines()
        repayments = []
        for line in lines:
            if line.startswith("Net proceeds from the sale of the "):
                reported_payments = re.findall(
                    r"(?:repay in full the remaining|paid) \$\s*([\d.]+) million "
                    r"(?:in aggregate outstanding principal amount of the Company’s|of its) "
                    r"Series (\d{4}-\d) Class (A-\d(?:-[IVX]+)?) Notes",
                    line,
                )
                if reported_payments:
                    if not line.startswith(f"Net proceeds from the sale of the {new_subject} "):
                        raise ValueError("repayment source instrument differs")
                    repayments.append((reported_payments, line))
        if not repayments or any(payments != repayments[0][0] for payments, _ in repayments):
            raise ValueError("refinancing repayment source differs")
        ids = []

        def operand(name: str, amount: Decimal, evidence: str) -> Decimal:
            value = metric(
                name,
                amount,
                raw,
                evidence,
                bounds,
                instant=True,
            )
            ids.append(value.metric_id)
            return amount

        burden = operand("new_note_principal", balances[0] * 1000, new_line) * coupon
        for n, (amount, series, tranche) in enumerate(repayments[0][0]):
            old_rate, _, old_line = fixed[(series, tranche)]
            burden -= (
                operand(
                    f"repaid_note_{n}_principal",
                    Decimal(amount) * 1_000_000,
                    repayments[0][1] + "\n" + old_line,
                )
                * old_rate
            )
        burden += operand("current_draw_principal", draw[0] * 1000, variable[0]) * (
            Decimal(variable_rate[1]) / 100
        )
        if burden < 0:
            raise ValueError("refinancing benefit is not a conservative earnings reserve")
        coupon_ids = list(ids)
        fees = []
        for line in lines:
            if not line.startswith("In connection with the ") or "Company capitalized" not in line:
                continue
            match = re.search(
                r"capitalized \$\s*([\d.]+) million of debt issuance costs.*"
                r"effective interest rate method through the ([A-Za-z]+ \d{4}).*"
                r"also \$\s*([\d.]+) million of debt issuance costs.*"
                r"straight-line method through ([A-Za-z]+ \d{4})",
                line,
            )
            if match:
                if (
                    not line.startswith(f"In connection with the {new_subject}, ")
                    or "debt issuance costs related to our Variable Funding Notes" not in line
                    or match[2] != match[4]
                    or (datetime.strptime(match[2], "%B %Y").date() - end).days < 4 * 366
                ):
                    raise ValueError("financing fee amortization horizon differs")
                fees.append((Decimal(match[1]) * 1_000_000, Decimal(match[3]) * 1_000_000, line))
        if not fees or len({(one, two) for one, two, _ in fees}) != 1:
            raise ValueError("financing fee source unavailable or conflicting")
        fee_one = operand("new_note_capitalized_issuance_cost", fees[0][0], fees[0][2])
        fee_two = operand("draw_capitalized_issuance_cost", fees[0][1], fees[0][2])
        return [
            {
                "name": "forward_financing_reserve",
                "value": burden,
                "source_metric_ids": coupon_ids,
                "assumption": (
                    "Full annual exchanged-tranche coupon increase and current variable draw cost; "
                    "no tax, principal-prepayment or partial-year expense credit; "
                    "rate remains an assumption"
                ),
            },
            {
                "name": "financing_fee_allowance",
                "value": (fee_one + fee_two) / 4,
                "source_metric_ids": ids[len(coupon_ids) :],
                "assumption": (
                    "All new issuance costs over four years as adverse annual allowance; "
                    "source note uses effective-interest amortization and facility uses "
                    "straight-line through stated maturity; existing amortization retained, "
                    "overlap intentionally adverse, not an exact EIR or cost bound"
                ),
            },
        ]

    try:
        if as_of.utcoffset() is None:
            raise ValueError("continuing forecast cutoff is unknown")
        annuals: list[tuple[RawDocument, Any, set[tuple[str, str]]]] = []
        quarters: list[tuple[RawDocument, Any, set[tuple[str, str]]]] = []
        supplements: list[tuple[RawDocument, str]] = []
        for raw in documents:
            form = str(raw.provider_metadata.get("form", ""))
            if max(raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at) > as_of:
                continue
            if form in {"10-K", "10-K/A", "10-Q", "10-Q/A"} and authenticated_primary_document(
                raw, facts, accession=raw.provider_id, form=form
            ):
                soup = BeautifulSoup(raw.raw_bytes, "lxml")
                soups.append(soup)
                contexts, _ = primary_contexts_and_units(soup)
                bounds = set()
                for node in soup.find_all("xbrli:context"):
                    if contexts.get(str(node.get("id"))) != ("", issuer, True):
                        continue
                    pair = treasury_duration_context(node, issuer)
                    if pair and date.fromisoformat(pair[1]) <= as_of.date():
                        days = (date.fromisoformat(pair[1]) - date.fromisoformat(pair[0])).days
                        if 350 <= days <= 380 if form.startswith("10-K") else 180 <= days <= 300:
                            bounds.add(pair)
                if bounds:
                    (annuals if form.startswith("10-K") else quarters).append((raw, soup, bounds))
            elif form in {"8-K", "8-K/A"} and authenticated_sec_submission_document(
                raw, facts, accession=raw.provider_id, form=form
            ):
                header = sec_submission_header(raw.raw_bytes)
                if (
                    header
                    and header.cik.zfill(10) == issuer
                    and header.accession == raw.provider_id
                    and header.form == form
                ):
                    parts = [
                        part
                        for part in sec_submission_documents(raw.raw_bytes)
                        if part.document_type in {form, "EX-99.1"}
                    ]
                    primary = [part for part in parts if part.document_type == form]
                    exhibit = [part for part in parts if part.document_type == "EX-99.1"]
                    if len(primary) == len(exhibit) == 1:
                        primary_text = _html_to_text(primary[0].content)[0]
                        if (
                            "pro forma financial information" in primary_text
                            and "Exhibit 99.1" in primary_text
                            and exhibit[0].filename.encode() in primary[0].content
                        ):
                            supplements.append((raw, _html_to_text(exhibit[0].content)[0]))
        if not annuals or not quarters or not supplements:
            raise ValueError("missing_source_continuing_separation_periods")
        current_raw, current_soup, pairs = max(quarters, key=lambda x: max(p[1] for p in x[2]))
        current = max(pairs, key=lambda p: (p[1], -date.fromisoformat(p[0]).toordinal()))
        prior = [
            p
            for p in pairs
            if 350 <= (date.fromisoformat(current[1]) - date.fromisoformat(p[1])).days <= 380
            and abs(
                (date.fromisoformat(current[1]) - date.fromisoformat(current[0])).days
                - (date.fromisoformat(p[1]) - date.fromisoformat(p[0])).days
            )
            <= 7
        ]
        annual_raw, annual_soup, annual_pairs = max(annuals, key=lambda x: max(p[1] for p in x[2]))
        annual = max(annual_pairs, key=lambda p: p[1])
        if (
            len(prior) != 1
            or not 0 < (date.fromisoformat(current[0]) - date.fromisoformat(annual[1])).days <= 7
        ):
            raise ValueError("continuing annual/comparative periods differ")
        current_period, prior_period = (
            period(current_raw, current_soup, current),
            period(current_raw, current_soup, prior[0]),
        )
        # The same source statement's quarter columns must also reconcile.
        contexts, _ = primary_contexts_and_units(current_soup)
        for context in current_soup.find_all("xbrli:context"):
            if contexts.get(str(context.get("id"))) != ("", issuer, True):
                continue
            quarter_bounds = treasury_duration_context(context, issuer)
            if (
                quarter_bounds
                and quarter_bounds[1] in {current[1], prior[0][1]}
                and 28
                <= (
                    date.fromisoformat(quarter_bounds[1]) - date.fromisoformat(quarter_bounds[0])
                ).days
                < 180
            ):
                period(current_raw, current_soup, quarter_bounds, forecast_operand=False)
        annual_period = period(annual_raw, annual_soup, annual)
        if "IncomeLossFromContinuingOperations" not in {
            r["concept"] for r in current_period["income_rows"]
        }:
            raise ValueError("current statement has no separated continuing scope")
        end = date.fromisoformat(annual[1])
        heading = f"For the 52-weeks Ended {end.strftime('%B')} {end.day}, {end.year}"
        separated = []
        for raw, text in supplements:
            if text.count(heading) != 1:
                continue
            block = text.split(heading, 1)[1].split("See accompanying notes", 1)[0]
            if (
                not block.startswith("\n(In thousands, except per share data)")
                or "Historical" not in block
                or "Separation (A)" not in block
                or "Transaction Accounting Adjustments" not in block
                or "Pro Forma Financials" not in block
                or "ASC 205-20" not in text
                or "preliminary and subject to change" not in text
            ):
                continue
            lines = block.splitlines()
            columns = [
                [cell.strip() for cell in line.split("|") if cell.strip()]
                for line in lines
                if "Historical" in line
            ]
            if (
                len(columns) != 1
                or len(columns[0]) != 4
                or columns[0][0] != "Historical"
                or not columns[0][1].endswith(" Separation (A)")
                or columns[0][2:] != ["Transaction Accounting Adjustments", "Pro Forma Financials"]
            ):
                raise ValueError("separation source column order differs")

            def source_row(pattern: str, lines: list[str] = lines) -> list[Decimal]:
                rows = [line for line in lines if re.match(pattern + r" \|", line)]
                values = numbers(rows[0]) if len(rows) == 1 else []
                if len(values) != 4 or sum(values[:3]) != values[3]:
                    raise ValueError("separation source columns do not crossfoot")
                return [value * 1000 for value in values]

            net = source_row(r"Net \(loss\) earnings")
            pretax = source_row(r"\(Loss\) earnings before income taxes")
            taxes = source_row(r"Income tax \(benefit\) expense")
            if any(p - t != n for p, t, n in zip(pretax, taxes, net, strict=True)) or net[
                0
            ] != Decimal(annual_period["income"]):
                raise ValueError("separation annual income/tax source differs")
            separated.append((raw, net, block))
        if len(separated) != 1:
            raise ValueError("annual separation source unavailable or ambiguous")
        separation_raw, net, block = separated[0]
        historical = metric("historical_annual_income", net[0], annual_raw, annual_period, annual)
        separation = metric(
            "discontinued_separation_adjustment",
            net[1],
            separation_raw,
            block,
            annual,
            adjusted=True,
        )
        current_metric = metric(
            "current_continuing_income",
            Decimal(current_period["income"]),
            current_raw,
            current_period,
            current,
        )
        prior_metric = metric(
            "comparative_continuing_income",
            Decimal(prior_period["income"]),
            current_raw,
            prior_period,
            prior[0],
        )
        starting = historical.value + separation.value + current_metric.value - prior_metric.value
        observations = {
            "annual_coli": (
                annual_raw,
                annual,
                tagged(
                    annual_soup,
                    annual,
                    r"(?:LossesGains|GainsLosses)OnCashSurrenderValueOfCompanyOwnedLifeInsurance",
                    caption=r"Gains on cash surrender",
                ),
            ),
            "current_coli": (
                current_raw,
                current,
                tagged(
                    current_soup,
                    current,
                    r"(?:LossesGains|GainsLosses)OnCashSurrenderValueOfCompanyOwnedLifeInsurance",
                    caption=r"Gains on cash surrender",
                ),
            ),
            "property_gain": (
                current_raw,
                current,
                tagged(
                    current_soup,
                    current,
                    "ProfitLossFromRealEstateOperations",
                    caption=r"gains on the sale of real estate.*year-to-date",
                ),
            ),
            "tsa": (
                current_raw,
                current,
                tagged(
                    current_soup,
                    current,
                    "ContractuallySpecifiedServicingFeesAmount",
                    caption=r"TSA.*reduction of selling, general and administrative expenses",
                    discontinued_service=True,
                ),
            ),
            "annual_interest": (annual_raw, annual, interest_income(annual_soup, annual)),
            "current_interest": (
                current_raw,
                current,
                interest_income(current_soup, current, prior[0][1]),
            ),
        }
        operands = {
            name: metric(name, Decimal(receipt["value"]), raw, receipt, bounds)
            for name, (raw, bounds, receipt) in observations.items()
        }
        reserves = []
        for name, selected, assumption in (
            (
                "insurance_gain_reserve",
                ("annual_coli", "current_coli"),
                "Maximum observed annual/current gross insurance gain; mixed scopes, "
                "adverse annual forecast reserve, no second net-gain deduction",
            ),
            (
                "property_gain_reserve",
                ("property_gain",),
                "Current gross real-estate gain as adverse annual forecast burden; "
                "no second net-disposal-gain deduction",
            ),
            (
                "temporary_services_reserve",
                ("tsa",),
                "Full temporary transition-service income removed; no tax benefit",
            ),
            (
                "interest_income_reserve",
                ("annual_interest", "current_interest"),
                "Maximum observed annual/current interest income as annual forecast reserve; "
                "interest expense retained",
            ),
        ):
            reserves.append(
                {
                    "name": name,
                    "value": max(operands[key].value for key in selected),
                    "source_metric_ids": [operands[key].metric_id for key in selected],
                    "assumption": assumption,
                }
            )
        annual_period["separation_source"] = primary_proof(separation_raw)
        reserves.extend(financing_reserves(current_raw, current_soup, current, annual[1]))
        return parent_earnings_forecast(
            issuer_cik=issuer,
            as_of=max(
                max(raw.published_at, raw.effective_at, raw.first_seen_at, raw.retrieved_at)
                for raw in (annual_raw, current_raw, separation_raw)
            ).astimezone(UTC),
            currency="USD",
            contract=CONTINUING_PARENT_CONTRACT,
            periods=[annual_period, current_period, prior_period],
            source_documents=[
                primary_proof(raw)
                | {"provider_id": raw.provider_id, "form": raw.provider_metadata["form"]}
                for raw in (annual_raw, current_raw, separation_raw)
            ],
            starting_value=starting,
            starting_assumption=(
                "Preliminary annual separation plus current continuing income less comparative "
                "continuing income; modeled future annual earnings, not reported LTM or cash flow; "
                "transaction forecast benefits excluded"
            ),
            reserves=reserves,
            source_metrics=sources,
            forecast_policy={
                "formula": (
                    "historical annual + separation adjustment + current continuing "
                    "- comparative continuing"
                ),
                "excluded_transaction_adjustment": str(net[2]),
                "retained_costs": (
                    "Reported interest, tax, depreciation, SBC, impairment and losses; "
                    "full forward exchanged-note/current-draw coupon reserve and adverse "
                    "four-year issuance-cost allowance; no addbacks or cash credit"
                ),
                "scope_limit": (
                    "Preliminary issuer annual separation; gain reserves mix annual consolidated/"
                    "current continuing source periods and are assumptions"
                ),
                "sensitivity": (
                    "Weaker operating earnings, preliminary separation revisions and higher "
                    "refinancing costs can invalidate the forecast; the standard downside "
                    "is not a loss bound"
                ),
            },
        )
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        return {"status": "unsupported", "reason": str(error)}
    finally:
        for soup in soups:
            soup.decompose()
