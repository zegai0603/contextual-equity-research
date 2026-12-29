"""Source-scoped IFRS parent earnings from an annual filing and visible interim report."""

import json
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from typing import Any

from bs4 import BeautifulSoup
from pypdf import PdfReader

from quant_research.adapters.issuer_financials import ecb_reference_rate
from quant_research.domain.enums import SourceType
from quant_research.domain.financials import (
    CapitalClaim,
    CashStatus,
    EquityCurrencyTranslation,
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
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.inline_xbrl import (
    authenticated_primary_document,
    inline_primary_number,
    primary_contexts_and_units,
    primary_duration_rows,
    primary_hidden_element,
    primary_namespace,
    primary_proof,
)
from quant_research.processing.parent_earnings_forecast import parent_earnings_forecast

IFRS_PARENT_CONTRACT = "reported-ifrs-parent-forecast.v1"
MILLION = Decimal(1000000)


def equity_currency_translation(
    raw: RawDocument, cutoff: datetime, *, source_currency: str = "EUR"
) -> EquityCurrencyTranslation:
    day, rate = ecb_reference_rate(raw, source_currency=source_currency)
    document_id = raw.provider_metadata.get("supplementary_document_id")
    clocks = (raw.effective_at, raw.published_at, raw.first_seen_at, raw.retrieved_at)
    if (
        cutoff.utcoffset() is None
        or any(clock.utcoffset() is None for clock in clocks)
        or not raw.effective_at
        <= raw.published_at
        <= raw.first_seen_at
        <= raw.retrieved_at
        <= cutoff
        or not 0 <= (cutoff.astimezone(UTC).date() - day).days <= 5
        or not document_id
    ):
        raise ValueError("current equity FX source or freshness unavailable")
    observed = raw.retrieved_at
    proof = {
        "contract": "ecb-equity-currency-translation.v1",
        "document_id": str(document_id),
        "provider_id": raw.provider_id,
        "source_url": str(raw.canonical_url),
        "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
        "rate_date": day.isoformat(),
        "rate": str(rate),
        "direction": f"USD_per_{source_currency}",
        **{
            key: getattr(raw, key).isoformat()
            for key in ("published_at", "first_seen_at", "retrieved_at")
        },
    }
    if source_currency != "EUR":
        proof.update(
            contract="ecb-equity-currency-translation.v2",
            calculation=f"USD_per_EUR / {source_currency}_per_EUR",
        )
    return EquityCurrencyTranslation(
        source_currency=source_currency,
        target_currency="USD",
        rate=rate,
        rate_date=day,
        observed_at=observed,
        source=SourceReference(
            document=str(document_id),
            url=str(raw.canonical_url),
            location=json.dumps(proof, sort_keys=True),
        ),
    )


def _pdf_number(cell: str) -> Decimal:
    text = cell.strip().replace("\xa0", " ")
    if text == "—":
        return Decimal(0)
    if not re.fullmatch(r"\(?-?(?:\d{1,3}(?: \d{3})+|\d+)(?:\.\d+)?\)?", text):
        raise ValueError("visible financial table has an unsupported numeric cell")
    if text.startswith("(") != text.endswith(")") or text.startswith("(-"):
        raise ValueError("visible financial table sign is malformed")
    return Decimal(text.strip("()").replace(" ", "")) * (-1 if text.startswith("(") else 1)


def _pdf_row(page: str, label: str, columns: int) -> dict[str, Any]:
    matches = []
    for line_number, line in enumerate(page.splitlines(), 1):
        cells = re.split(r" {2,}", line.strip())
        if cells and cells[0] == label:
            # An optional note-number column is not a financial operand.
            values = cells[1:]
            if len(values) == columns + 1 and re.fullmatch(r"\d+(?:, \d+)*", values[0]):
                values = values[1:]
            if len(values) != columns:
                raise ValueError(f"visible financial column scope differs: {label}")
            matches.append(
                {
                    "label": label,
                    "line": line_number,
                    "raw_line": line,
                    "values": [str(_pdf_number(value)) for value in values],
                }
            )
    if len(matches) != 1:
        raise ValueError(f"visible financial row is missing or ambiguous: {label}")
    return matches[0]


def _rounding_identity(total: Decimal, parts: Iterable[Decimal]) -> None:
    operands = tuple(parts)
    # Each displayed EUR-million operand is rounded to the nearest million.
    if abs(total - sum(operands, Decimal(0))) > Decimal(len(operands) + 1) / 2:
        raise ValueError("displayed financial statement crossfoot exceeds rounding intervals")


def _visible_capital(pages: list[str], end: date, issuer_name: str) -> dict[str, Any]:
    matches = [
        (i + 1, p)
        for i, p in enumerate(pages)
        if "Consolidated statement of financial position (condensed)" in p
    ]
    if len(matches) != 1:
        raise ValueError("visible balance sheet is not unique")
    page, text = matches[0]
    header = next(
        (line for line in text.splitlines() if line.strip().startswith("EUR million")), ""
    )
    dates = re.findall(r"\d{1,2}[ \xa0]+[A-Za-z]+[ \xa0]+\d{4}", header)
    if dates != [
        end.strftime("%-d %B %Y"),
        end.replace(year=end.year - 1).strftime("%-d %B %Y"),
        f"31\xa0December {end.year - 1}",
    ]:
        raise ValueError("balance sheet current/comparative dates differ")
    labels = {
        "cash": "Cash and cash equivalents",
        "debt_noncurrent": "Long-term interest-bearing liabilities",
        "debt_current": "Short-term interest-bearing liabilities",
        "leases_noncurrent": "Long-term lease liabilities",
        "leases_current": "Short-term lease liabilities",
        "pension_liabilities": "Defined benefit pension and post-employment liabilities",
        "pension_assets": "Defined benefit pension assets",
        "nci": "Non-controlling interests",
        "parent_equity": "Total shareholders' equity",
        "equity": "Total equity",
        "assets": "Total assets",
        "liabilities": "Total liabilities",
        "noncurrent_liabilities": "Total non-current liabilities",
        "current_liabilities": "Total current liabilities",
        "disposal_liabilities": "Liabilities associated with assets held for sale",
        "current_assets": "Total current assets",
        "noncurrent_assets": "Total non-current assets",
        "disposal_assets": "Assets held for sale",
    }
    rows = {key: _pdf_row(text, label, 3) | {"page": page} for key, label in labels.items()}
    values = {key: Decimal(row["values"][0]) * MILLION for key, row in rows.items()}
    for total, parts in (
        ("equity", ("parent_equity", "nci")),
        ("assets", ("liabilities", "equity")),
        ("assets", ("current_assets", "noncurrent_assets", "disposal_assets")),
        ("liabilities", ("current_liabilities", "noncurrent_liabilities", "disposal_liabilities")),
    ):
        _rounding_identity(values[total] / MILLION, (values[k] / MILLION for k in parts))
    if any(v < 0 for k, v in values.items() if k not in {"parent_equity", "equity", "nci"}):
        raise ValueError("negative reported balance requires financial review")
    share_rows: list[dict[str, Any]] = []
    for i, source in enumerate(pages):
        lines = source.splitlines()
        for index, line in enumerate(lines):
            match = re.search(r" {2,}(Shares)\s*$", line)
            if match is None:
                continue
            right = " ".join(
                " ".join(row[match.start(1) :] for row in lines[index + 1 : index + 7]).split()
            )
            pattern = (
                r"The total number of (?P<name>[A-Za-z][A-Za-z ]*) shares on "
                r"(?P<date>\d{1,2} [A-Za-z]+ \d{4}) , equaled (?P<issued>[\d ]+)\. "
                r"On (?P<treasury_date>\d{1,2} [A-Za-z]+ \d{4}) , (?P=name) and its subsidiary "
                r"companies held (?P<treasury>[\d ]+) (?P=name) shares, representing "
                r"approximately \d+(?:\.\d+)?% of the total number of (?P=name) "
                r"shares and voting rights\."
            )
            assertion = re.fullmatch(pattern, right)
            if assertion is None or assertion["name"] != issuer_name:
                raise ValueError("current issued and treasury share assertion is incomplete")
            if any(
                datetime.strptime(assertion[k], "%d %B %Y").date() != end
                for k in ("date", "treasury_date")
            ):
                raise ValueError("issued and treasury share dates differ")
            issued = Decimal(assertion["issued"].replace(" ", ""))
            treasury = Decimal(assertion["treasury"].replace(" ", ""))
            if not issued > treasury >= 0:
                raise ValueError("issued and treasury shares are inconsistent")
            share_rows.append(
                {
                    "page": i + 1,
                    "assertion": right,
                    "issued": str(issued),
                    "treasury": str(treasury),
                    "ordinary_outstanding": str(issued - treasury),
                }
            )
    if len(share_rows) != 1:
        raise ValueError("current share assertion is not unique")
    shares = share_rows[0]
    rounded = _pdf_row(text, "Number of shares ('000 shares, excluding treasury shares)", 3)
    if abs(Decimal(rounded["values"][0]) * 1000 - Decimal(shares["ordinary_outstanding"])) > 500:
        raise ValueError("exact share operands conflict with displayed thousand-share precision")
    return {
        "period_end": end.isoformat(),
        "currency": "EUR",
        "values": {k: str(v) for k, v in values.items()},
        "rows": rows,
        "shares": shares | {"rounded_balance_row": rounded, "rounding_unit": "1000 shares"},
    }


def _funding_review(pages: list[str], source: dict[str, Any], end: date) -> dict[str, Any]:
    """Keep disclosed liquidity uses separate from parent-income valuation."""
    disclosures: list[dict[str, Any]] = []
    for heading in ("Dividend", "Nokia acquires further U.S. optical manufacturing capacity"):
        sections: list[dict[str, Any]] = []
        for page, text in enumerate(pages, 1):
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not line.rstrip().endswith(heading):
                    continue
                column = line.index(heading)
                sections.append(
                    {
                        "page": page,
                        "heading": heading,
                        "text": " ".join(
                            " ".join(row[column:] for row in lines[index : index + 22]).split()
                        ),
                    }
                )
        if len(sections) == 1:
            disclosures.append(sections[0])
    commitment_pages = [
        (i + 1, text)
        for i, text in enumerate(pages)
        if "10. COMMITMENTS, CONTINGENCIES AND LEGAL PROCEEDINGS" in text
    ]
    commitments = []
    if len(commitment_pages) == 1:
        page, text = commitment_pages[0]
        text = text.split("10. COMMITMENTS, CONTINGENCIES AND LEGAL PROCEEDINGS", 1)[1]
        header = next(
            (line for line in text.splitlines() if line.strip().startswith("EUR million")), ""
        )
        if " ".join(header.split()) == (
            f"EUR million {end.strftime('%-d %B %Y')} "
            f"{end.replace(year=end.year - 1).strftime('%-d %B %Y')} 31 December {end.year - 1}"
        ):
            for label in ("Customer finance commitments", "Investment commitments"):
                row = _pdf_row(text, label, 3)
                commitments.append(
                    {
                        "name": label,
                        "currency": "EUR",
                        "value": str(Decimal(row["values"][0]) * MILLION),
                        "page": page,
                        "row": row,
                        "incidence": (
                            "Disclosed principal; payment timing and overlap require "
                            "current funding review, not an earnings deduction."
                        ),
                    }
                )
    dividend = next((d["text"] for d in disclosures if d["heading"] == "Dividend"), "")
    match = re.search(
        r"On (\d{1,2} [A-Za-z]+ \d{4}), the Board resolved to distribute a dividend "
        r"of EUR (\d+\.\d+) per share\. The dividend record date is "
        r"(\d{1,2} [A-Za-z]+ \d{4}) and the dividend will be paid on "
        r"(\d{1,2} [A-Za-z]+ \d{4})\.",
        dividend,
    )
    if match:
        commitments.append(
            {
                "name": "Declared ordinary dividend",
                "currency": "EUR",
                "per_share": match[2],
                "declared_at": match[1],
                "record_date": match[3],
                "payment_date": match[4],
                "incidence": (
                    "Post-balance funding use; no deduction from parent earnings "
                    "or equity and no assumed current paid status."
                ),
            }
        )
    transaction = next((d["text"] for d in disclosures if d["heading"] != "Dividend"), "")
    # Preserve the frozen interpretation only for its exact report and disclosed section.
    known_funding_scope = (
        source.get("raw_sha256")
        == "6792b45b61c9512332f296bcd02e97704768a24e5153082586f282ad9771d505"
        and sha256(transaction.encode()).hexdigest()
        == "519ac7c8733caa53d42757cec7a867ade91fa13dd8d851d41e74feea389540b8"
    )
    return {
        "status": "required",
        "reason": (
            "mandatory_funding_terms_unresolved"
            if known_funding_scope
            else "current_funding_review_unsupported"
        ),
        "explanation": (
            "Signed NXP Chandler manufacturing lease begins in early 2027 and site acquisition "
            "is expected in Q1 2029; rent, purchase price and future expense/funding incidence "
            "are undisclosed in the selected report. Reconcile subsequent disposal closing "
            "payments and declared distributions before any approval; July evidence does not "
            "establish current settlement or complete subsequent payment terms."
            if known_funding_scope
            else "The selected report does not reproduce the supported funding disclosure. "
            "This model has not reconciled current mandatory payments, closing terms or "
            "declared distributions; source-backed funding review is required before approval."
        ),
        "source_proof": source,
        "observed_commitments": commitments,
        "visible_disclosures": disclosures,
        "scope": (
            "Historical reported liquidity only. Debt, leases, pensions and NCI stocks are "
            "not deducted again from parent income. No cash EV credit, investment-share gain "
            "or undisclosed funding amount is assumed."
        ),
    }


def visible_ifrs_interim(raw: RawDocument, issuer_cik: str, cutoff: datetime) -> dict[str, Any]:
    """Parse visible reported columns only; linked-original authentication is a caller gate."""
    if (
        raw.content_type != "application/pdf"
        or len(raw.raw_bytes) > 8 * 1024 * 1024
        or not raw.raw_bytes.startswith(b"%PDF-")
        or str(raw.provider_metadata.get("issuer_cik", "")).zfill(10) != issuer_cik.zfill(10)
        or any(
            t.tzinfo is None or t > cutoff
            for t in (raw.published_at, raw.first_seen_at, raw.retrieved_at)
        )
    ):
        raise ValueError("visible interim original identity or clock differs")
    reader = PdfReader(BytesIO(raw.raw_bytes))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("visible interim original cannot be read")
    if not 1 <= len(reader.pages) <= 80:
        raise ValueError("visible interim original page budget exceeded")
    pages = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    if sum(map(len, pages)) > 2_000_000:
        raise ValueError("visible interim text budget exceeded")
    candidates = [
        (i + 1, text)
        for i, text in enumerate(pages)
        if "Consolidated income statement (condensed)" in text
    ]
    if len(candidates) != 1:
        raise ValueError("visible reported income statement is not unique")
    page_number, statement = candidates[0]
    header = next((line for line in statement.splitlines() if "Q1-Q2" in line), "")
    headers = re.findall(r"Q(?:1-Q2|2)'\d{2}", header)
    if (
        len(headers) != 8
        or headers[:4] != headers[4:]
        or not re.search(r"Reported\s+Comparable", statement)
        or not header.strip().startswith("EUR million")
    ):
        raise ValueError("visible reported versus comparable columns are ambiguous")
    year = 2000 + int(headers[0][-2:])
    if headers[:4] != [
        f"Q2'{year % 100:02}",
        f"Q2'{(year - 1) % 100:02}",
        f"Q1-Q2'{year % 100:02}",
        f"Q1-Q2'{(year - 1) % 100:02}",
    ]:
        raise ValueError("visible interim comparative periods differ")
    end = date(year, 6, 30)
    title = " ".join(pages[0].split())
    if (
        not title.startswith(f"Report for Q2 and Half Year {year}")
        or end > raw.published_at.astimezone(UTC).date()
        or raw.provider_metadata.get("report_period_end") != end.isoformat()
    ):
        raise ValueError("visible interim period is not source bound")
    labels = {
        "parent": "Equity holders of the parent",
        "nci": "Non-controlling interests",
        "net": "Profit for the period",
        "continuing": "Profit from continuing operations",
        "discontinued": "Loss from discontinued operations",
        "finance": "Financial income and expenses",
        "other_operating": "Other operating income and expenses",
        "associates": "Share of results of associates and joint ventures",
        "operating": "Operating (loss)/profit",
        "pretax": "Profit before tax",
        "tax": "Income tax expense",
        "gross": "Gross profit",
        "rd": "Research and development expenses",
        "sga": "Selling, general and administrative expenses",
    }
    # EPS repeats 'Profit for the period'; it is outside the income statement table.
    table = statement.split("Earnings per share attributable", 1)[0]
    permitted_labels = set(labels.values()) | {"Net sales", "Cost of sales"}
    for line in table.splitlines():
        cells = re.split(r" {2,}", line.strip())
        if len(cells) < 2 or cells[0] in permitted_labels:
            continue
        if any(re.fullmatch(r"[()\d\s\xa0.−—-]+", cell) for cell in cells[1:]):
            raise ValueError("visible income statement contains an unbound numeric row")
    rows = {key: _pdf_row(table, label, 8) | {"page": page_number} for key, label in labels.items()}
    sales, cost = _pdf_row(table, "Net sales", 8), _pdf_row(table, "Cost of sales", 8)
    periods: list[dict[str, Any]] = []
    for column, period_year in ((2, year), (3, year - 1)):
        values = {key: Decimal(row["values"][column]) for key, row in rows.items()}
        _rounding_identity(
            values["gross"],
            (Decimal(sales["values"][column]), Decimal(cost["values"][column])),
        )
        for total, parts in (
            ("net", ("parent", "nci")),
            ("net", ("continuing", "discontinued")),
            ("continuing", ("pretax", "tax")),
            ("pretax", ("operating", "finance", "associates")),
            ("operating", ("gross", "rd", "sga", "other_operating")),
        ):
            _rounding_identity(values[total], (values[key] for key in parts))
        periods.append(
            {
                "start": f"{period_year}-01-01",
                "end": f"{period_year}-06-30",
                "reported_column": column,
                "values": {k: str(v * MILLION) for k, v in values.items()},
                "rows": rows,
                "accounting_signals": [],
            }
        )
    disposals = [
        (i + 1, text)
        for i, text in enumerate(pages)
        if "Results of discontinued operations" in text
    ]
    if len(disposals) != 1:
        raise ValueError("visible discontinued results are not unique")
    disposal_page, disposal_text = disposals[0]
    disposal_table = disposal_text.split("Results of discontinued operations", 1)[1].split(
        "Cash flows from discontinued operations", 1
    )[0]
    disposal_header = next((line for line in disposal_table.splitlines() if "Q1-Q2" in line), "")
    if (
        re.findall(r"Q(?:1-Q2|2)'\d{2}", disposal_header) != headers[:4]
        or not disposal_header.strip().startswith("EUR million")
        or "Reported" not in disposal_table.split(disposal_header, 1)[0]
    ):
        raise ValueError("discontinued result period, unit or reported column scope differs")
    if (
        "Loss from discontinued operations is attributable to the equity holders "
        "of the parent in its entirety."
    ) not in " ".join(disposal_table.split()):
        raise ValueError("discontinued parent attribution is unresolved")
    disposal_labels = (
        "Operating loss",
        "Impairment loss recognized on the remeasurement to fair value less costs to sell",
        "Gain on sale⁽¹⁾",
        "Loss from discontinued operations before tax",
        "Income tax benefit",
        "Loss from discontinued operations⁽²⁾",
    )
    disposal_rows = {
        label: _pdf_row(disposal_table, label, 4) | {"page": disposal_page}
        for label in disposal_labels
    }
    for column in (2, 3):
        v = {k: Decimal(row["values"][column]) for k, row in disposal_rows.items()}
        _rounding_identity(v[disposal_labels[3]], (v[k] for k in disposal_labels[:3]))
        _rounding_identity(v[disposal_labels[5]], (v[disposal_labels[3]], v[disposal_labels[4]]))
        if v[disposal_labels[5]] * MILLION != Decimal(
            periods[column - 2]["values"]["discontinued"]
        ):
            raise ValueError("discontinued income does not tie to the reported statement")
    gains = []
    for i, text in enumerate(pages):
        if (
            not text.startswith("Comparable to reported reconciliation")
            or "Gain on defined benefit plan amendment" not in text
        ):
            continue
        section = text.split(f"Q1-Q2'{year % 100:02}", 1)
        if len(section) != 2:
            continue
        marker = len(section[0])
        header_start = text.rfind("\n\n", 0, marker)
        header_end = text.find("\n  Comparable", marker)
        expected_header = (
            f"Selling, Other Financial Profit Q1-Q2'{year % 100:02} Research and general and "
            "operating income Income from Net Cost of development administrative income and "
            "Operating and tax continuing EUR million sales sales expenses expenses expenses "
            "profit expenses expense operations"
        )
        if header_end < 0 or " ".join(text[header_start:header_end].split()) != expected_header:
            raise ValueError("plan-amendment reported reconciliation columns differ")
        row = _pdf_row(section[1], "Gain on defined benefit plan amendment", 9)
        amounts = [Decimal(value) for value in row["values"]]
        _rounding_identity(amounts[5], amounts[:5])
        _rounding_identity(amounts[8], amounts[5:8])
        if amounts[4] != 0 or amounts[6] != 0 or amounts[5] < 0:
            raise ValueError("plan amendment overlaps a financial or other operating reserve")
        gains.append(row | {"page": i + 1})
    if len(gains) != 1:
        raise ValueError("visible plan-amendment income incidence is unresolved")
    return {
        "periods": periods,
        "pages": pages,
        "disposal_rows": disposal_rows,
        "plan_amendment": gains[0],
        "source_sha256": sha256(raw.raw_bytes).hexdigest(),
    }


def annual_ifrs_parent(raw: RawDocument, issuer_cik: str, cutoff: datetime) -> dict[str, Any]:

    issuer = issuer_cik.zfill(10)
    if not authenticated_primary_document(
        raw, {"cik": issuer}, accession=raw.provider_id, form="20-F"
    ) or any(
        t.tzinfo is None or t > cutoff
        for t in (raw.published_at, raw.first_seen_at, raw.retrieved_at)
    ):
        raise ValueError("annual IFRS original identity or clock differs")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        html = soup.find("html")
        contexts, units = primary_contexts_and_units(soup)
        periods = set()
        for context in soup.find_all("xbrli:context"):
            if contexts.get(str(context.get("id"))) != ("", issuer, True):
                continue
            identifier = context.find("xbrli:identifier")
            period_node = context.find("xbrli:period")
            if (
                identifier is None
                or identifier.get("scheme") != "http://www.sec.gov/CIK"
                or period_node is None
                or sorted(node.name for node in period_node.find_all(recursive=False))
                != ["xbrli:enddate", "xbrli:startdate"]
            ):
                continue
            start_node, end_node = context.find("xbrli:startdate"), context.find("xbrli:enddate")
            if start_node is None or end_node is None:
                continue
            try:
                a, b = (
                    date.fromisoformat(start_node.get_text()),
                    date.fromisoformat(end_node.get_text()),
                )
            except ValueError:
                continue
            if 350 <= (b - a).days <= 380 and b <= raw.published_at.astimezone(UTC).date():
                periods.add((a.isoformat(), b.isoformat()))
        if not periods:
            raise ValueError("annual IFRS period unavailable")
        start, end = max(periods, key=lambda p: p[1])
        selected, _ = primary_duration_rows(soup, {"start": start, "end": end}, issuer)
        for context_id in selected:
            selected_context = soup.find("xbrli:context", attrs={"id": context_id})
            identifier = (
                selected_context.find("xbrli:identifier") if selected_context is not None else None
            )
            period_node = (
                selected_context.find("xbrli:period") if selected_context is not None else None
            )
            if (
                identifier is None
                or identifier.get("scheme") != "http://www.sec.gov/CIK"
                or period_node is None
                or sorted(node.name for node in period_node.find_all(recursive=False))
                != ["xbrli:enddate", "xbrli:startdate"]
            ):
                raise ValueError("annual financial context identity or period shape differs")
        inventory = {}

        def read(concept: str) -> Decimal:
            entries = []
            for fact in soup.find_all("ix:nonfraction", attrs={"name": concept}):
                if fact.get("contextref") not in selected:
                    continue
                prefix = concept.partition(":")[0]
                namespace = primary_namespace(fact, prefix) or ""
                if (
                    units.get(str(fact.get("unitref"))) != "iso4217:EUR"
                    or (
                        prefix == "ifrs-full"
                        and not re.fullmatch(
                            r"https?://xbrl.ifrs.org/taxonomy/\d{4}-\d{2}-\d{2}/ifrs-full",
                            namespace,
                        )
                    )
                    or (
                        prefix != "ifrs-full"
                        and (html is None or namespace != html.get("xmlns:" + prefix))
                    )
                    or any(primary_hidden_element(node) for node in (fact, *fact.parents))
                ):
                    raise ValueError("annual IFRS fact namespace, unit or visibility differs")
                value = inline_primary_number(fact)
                if value is None:
                    raise ValueError("annual IFRS number is unsupported")
                entries.append(
                    {
                        "context": str(fact.get("contextref")),
                        "value": str(value),
                        "fact_id": str(fact.get("id")),
                        "namespace": namespace,
                        "displayed": fact.get_text(" ", strip=True),
                    }
                )
            if not entries or len({e["value"] for e in entries}) != 1:
                raise ValueError("annual IFRS fact is missing or conflicting: " + concept)
            inventory[concept] = entries
            return Decimal(entries[0]["value"])

        concepts = {
            "parent": "ProfitLossAttributableToOwnersOfParent",
            "nci": "ProfitLossAttributableToNoncontrollingInterests",
            "net": "ProfitLoss",
            "continuing": "ProfitLossFromContinuingOperations",
            "discontinued": "ProfitLossFromDiscontinuedOperations",
            "pretax": "ProfitLossBeforeTax",
            "tax": "IncomeTaxExpenseContinuingOperations",
            "finance_income": "FinanceIncome",
            "finance_expense": "FinanceCosts",
            "associates": (
                "ShareOfProfitLossOfAssociatesAndJointVenturesAccountedForUsingEquityMethod"
            ),
            "other_income": "OtherIncome",
            "other_expense": "OtherExpenseByFunction",
            "operating": "ProfitLossFromOperatingActivities",
            "gross": "GrossProfit",
            "rd": "ResearchAndDevelopmentExpense",
            "sga": "SellingGeneralAndAdministrativeExpense",
        }
        values = {key: read("ifrs-full:" + concept) for key, concept in concepts.items()}
        values["finance"] = values["finance_income"] - values["finance_expense"]
        values["other_operating"] = values["other_income"] - values["other_expense"]
        values["disposal_gain"] = read("nok:GainOnDisposalOfDiscontinuedOperationBeforeIncomeTax")
        values["discontinued_parent"] = read(
            "ifrs-full:ProfitLossFromDiscontinuedOperationsAttributableToOrdinaryEquityHoldersOfParentEntity"
        )
        if (
            values["disposal_gain"] != values["discontinued"]
            or values["discontinued_parent"] != values["discontinued"]
        ):
            raise ValueError("annual discontinued parent gain scope differs")
        if (
            values["parent"] + values["nci"] != values["net"]
            or values["continuing"] + values["discontinued"] != values["net"]
            or values["pretax"] - values["tax"] != values["continuing"]
            or values["operating"] + values["finance"] + values["associates"] != values["pretax"]
            or values["gross"] - values["rd"] - values["sga"] + values["other_operating"]
            != values["operating"]
        ):
            raise ValueError("annual IFRS income attribution or statement crossfoot differs")
        costs = {
            "interest": read(
                "ifrs-full:InterestExpenseForFinancialLiabilitiesNotAtFairValueThroughProfitOrLoss"
            ),
            "contract_financing": read("nok:InterestExpenseOnFinancingComponentsOfOtherContracts"),
            "lease_interest": read("ifrs-full:InterestExpenseOnLeaseLiabilities"),
            "negative_hedged_item": -read(
                "ifrs-full:GainLossOnChangeInFairValueOfHedgedItemUsedAsBasisFor"
                "RecognisingHedgeIneffectiveness"
            ),
            "other_finance_cost": read("ifrs-full:OtherFinanceCost"),
        }
        if any(v < 0 for v in costs.values()):
            raise ValueError("annual negative financing component scope changed")
        metric_rows: dict[str, Any] = {
            key: inventory["ifrs-full:" + concept] for key, concept in concepts.items()
        }
        metric_rows["finance"] = {k: metric_rows[k] for k in ("finance_income", "finance_expense")}
        metric_rows["other_operating"] = {
            k: metric_rows[k] for k in ("other_income", "other_expense")
        }
        metric_rows["disposal_gain"] = inventory[
            "nok:GainOnDisposalOfDiscontinuedOperationBeforeIncomeTax"
        ]
        entity_names = {
            fact.get_text(" ", strip=True)
            for fact in soup.find_all("ix:nonnumeric", attrs={"name": "dei:EntityRegistrantName"})
            if fact.get("contextref") in selected
            and re.fullmatch(
                r"https?://xbrl.sec.gov/dei/\d{4}", primary_namespace(fact, "dei") or ""
            )
            and not any(primary_hidden_element(node) for node in (fact, *fact.parents))
        }
        if len(entity_names) != 1:
            raise ValueError("annual registrant identity is ambiguous")
        entity = next(iter(entity_names))
        short_name = re.sub(r" (?:Corporation|Inc\.?|plc)$", "", entity)
        listing_rows, class_rows = [], []
        for string in soup.find_all(
            string=re.compile(r"ADSs, each representing|has one class of shares")
        ):
            if any(primary_hidden_element(node) for node in string.parents):
                raise ValueError("share entitlement assertion is hidden")
            assertion = " ".join(str(string).split())
            if "ADSs, each representing" in assertion:
                match = re.fullmatch(
                    r"ADSs, each representing one share, are traded on the NYSE "
                    r"under the symbol “([A-Z.]+)”. The ADSs are",
                    assertion,
                )
                if match is None:
                    raise ValueError("listed ADS entitlement is unsupported")
                listing_rows.append({"assertion": assertion, "ticker": match[1]})
            elif assertion == (
                f"{short_name} has one class of shares. Each {short_name} share entitles "
                "the holder to one vote at general meetings"
            ):
                class_rows.append(assertion)
            else:
                raise ValueError("annual common share class assertion differs")
        if len(listing_rows) != 1 or len(class_rows) != 1:
            raise ValueError("annual class or ADS entitlement is not unique")
        listing = {
            "status": "supported",
            "ordinary_per_ads": "1",
            "ticker": listing_rows[0]["ticker"],
            "issuer_cik": issuer,
            "source_proof": {
                "accession": raw.provider_id,
                "raw_sha256": sha256(raw.raw_bytes).hexdigest(),
                "canonical_url": str(raw.canonical_url),
                **{
                    key: getattr(raw, key).isoformat()
                    for key in ("published_at", "first_seen_at", "retrieved_at")
                },
            },
            "observed_at": max(raw.first_seen_at, raw.retrieved_at).isoformat(),
            "source_rows": {"listing": listing_rows[0], "class": class_rows[0]},
            "holder_incidence": (
                "Parent earnings are not a dividend. Depositary service/issuance/cancellation "
                "fees and dividend withholding apply to holder transactions/distributions; "
                "no zero-friction or tax-free distribution assumption."
            ),
        }
        return {
            "start": start,
            "end": end,
            "values": {k: str(v) for k, v in values.items()},
            "financing_cost_components": {k: str(v) for k, v in costs.items()},
            "financing_cost_rows": {
                key: inventory[concept]
                for key, concept in {
                    "interest": (
                        "ifrs-full:InterestExpenseForFinancialLiabilities"
                        "NotAtFairValueThroughProfitOrLoss"
                    ),
                    "contract_financing": (
                        "nok:InterestExpenseOnFinancingComponentsOfOtherContracts"
                    ),
                    "lease_interest": "ifrs-full:InterestExpenseOnLeaseLiabilities",
                    "negative_hedged_item": (
                        "ifrs-full:GainLossOnChangeInFairValueOfHedgedItemUsedAsBasisFor"
                        "RecognisingHedgeIneffectiveness"
                    ),
                    "other_finance_cost": "ifrs-full:OtherFinanceCost",
                }.items()
            },
            "rows": inventory,
            "metric_rows": metric_rows,
            "primary_proof": primary_proof(raw),
            "accounting_signals": [],
            "issuer_name": short_name,
            "depositary_receipt": listing,
        }
    finally:
        soup.decompose()


def primary_ifrs_parent_earnings(
    issuer_cik: str, as_of: datetime, documents: Iterable[RawDocument]
) -> dict[str, Any]:
    """Selected conservative forecast; neither reported LTM nor a cash/expense bound."""

    originals = tuple(documents)
    annuals = [raw for raw in originals if raw.provider_metadata.get("form") == "20-F"]
    reports = [
        raw
        for raw in originals
        if raw.content_type == "application/pdf"
        and raw.source_type == SourceType.ISSUER_IR
        and raw.provider_metadata.get("financial_source_role") == "issuer_report"
    ]
    if len(annuals) != 1 or len(reports) != 1:
        return {"status": "unsupported", "reason": "ifrs_parent_original_scope_unavailable"}
    annual_raw, report = annuals[0], reports[0]
    annual = annual_ifrs_parent(annual_raw, issuer_cik, as_of)
    interim = visible_ifrs_interim(report, issuer_cik, as_of)
    model_as_of = max(
        clock
        for raw in (annual_raw, report)
        for clock in (raw.published_at, raw.first_seen_at, raw.retrieved_at)
    )
    current, prior = interim["periods"]
    if not (
        annual["end"][:4] == prior["end"][:4]
        and annual["start"] == prior["start"]
        and date.fromisoformat(annual["end"]) < date.fromisoformat(current["end"])
    ):
        raise ValueError("IFRS annual and interim rolling scope differs")
    sources = []
    values = []
    periods = [annual, current, prior]
    for index, period in enumerate(periods):
        raw = annual_raw if index == 0 else report
        amounts = {key: Decimal(value) for key, value in period["values"].items()}
        values.append(amounts)
        period["primary_proof"] = primary_proof(raw)
        for key, value in amounts.items():
            if key not in {
                "parent",
                "finance",
                "other_operating",
                "associates",
                "disposal_gain",
                "finance_income",
                "finance_expense",
                "other_income",
                "other_expense",
            }:
                continue
            components = (
                (
                    ("finance_income", "finance_expense")
                    if key == "finance"
                    else ("other_income", "other_expense")
                    if key == "other_operating"
                    else ()
                )
                if index == 0
                else ()
            )
            source = FinancialMetric(
                metric_id=f"{raw.provider_id}:{period['start']}:{period['end']}:{key}",
                metric_name=key,
                value=value,
                unit=MetricUnit.CURRENCY,
                currency="EUR",
                fiscal_period=period["start"] + "/" + period["end"],
                period_type=PeriodType.ANNUAL if index == 0 else PeriodType.YEAR_TO_DATE,
                as_of=model_as_of,
                status=MetricStatus.DERIVED
                if index == 0 and key in {"finance", "other_operating"}
                else MetricStatus.REPORTED,
                source_metric_ids=tuple(
                    f"{raw.provider_id}:{period['start']}:{period['end']}:{component}"
                    for component in components
                ),
                source=SourceReference(
                    document=raw.provider_id,
                    url=str(raw.canonical_url),
                    location=json.dumps(
                        {
                            "period": period["start"] + "/" + period["end"],
                            "row": period.get("metric_rows", period["rows"])[key],
                        },
                        sort_keys=True,
                    ),
                ),
                gaap_status=GAAPStatus.GAAP,
                capital_claim=CapitalClaim.EQUITY,
                leverage=LeverageStatus.LEVERED,
                cash_status=CashStatus.NON_CASH,
                sbc_treatment=SBCTreatment.INCLUDED,
                confidence=0.9,
            )
            sources.append(source)

    def operand(name: str) -> list[str]:
        return [metric.metric_id for metric in sources if metric.metric_name == name]

    def rolled(name: str) -> Decimal:
        return values[0][name] + values[1][name] - values[2][name]

    starting = rolled("parent")
    plan_gain = Decimal(interim["plan_amendment"]["values"][5]) * MILLION
    financing = sum((Decimal(v) for v in annual["financing_cost_components"].values()), Decimal(0))
    # The full annual gain is removed: the prior interim gain is not credited back.
    current_disposal = Decimal(interim["disposal_rows"]["Gain on sale⁽¹⁾"]["values"][2]) * MILLION
    if current_disposal < 0:
        raise ValueError("disposal gain sign/scope requires a new source review")
    separate_metrics = [
        ("plan_amendment_gain", plan_gain, report, interim["plan_amendment"]),
        (
            "annual_negative_financing_components",
            financing,
            annual_raw,
            annual["financing_cost_components"],
        ),
        ("current_disposal_gain", current_disposal, report, interim["disposal_rows"]),
    ]
    financing_ids = []
    for key, value in annual["financing_cost_components"].items():
        metric_id = f"{annual_raw.provider_id}:finance_cost:{key}"
        financing_ids.append(metric_id)
        sources.append(
            sources[0].model_copy(
                update={
                    "metric_id": metric_id,
                    "metric_name": key,
                    "value": Decimal(value),
                    "status": MetricStatus.REPORTED,
                    "source_metric_ids": (),
                    "source": SourceReference(
                        document=annual_raw.provider_id,
                        url=str(annual_raw.canonical_url),
                        location=json.dumps(
                            {
                                "annual_period": annual["end"],
                                "financing_component": key,
                                "value": value,
                                "source_rows": annual["financing_cost_rows"][key],
                            },
                            sort_keys=True,
                        ),
                    ),
                }
            )
        )
    # The hedged-item source is a signed loss; the forecast uses its positive cost magnitude.
    for index, metric in enumerate(sources):
        if metric.metric_name == "negative_hedged_item":
            reported = metric.model_copy(
                update={
                    "metric_id": metric.metric_id + ":reported",
                    "metric_name": "reported_hedged_item_loss",
                    "value": -metric.value,
                }
            )
            sources.append(reported)
            sources[index] = metric.model_copy(
                update={
                    "status": MetricStatus.DERIVED,
                    "source_metric_ids": (reported.metric_id,),
                }
            )
            break
    for key, value, raw, evidence in separate_metrics:
        sources.append(
            sources[0].model_copy(
                update={
                    "metric_id": f"{raw.provider_id}:{key}",
                    "metric_name": key,
                    "value": value,
                    "status": MetricStatus.DERIVED
                    if key == "annual_negative_financing_components"
                    else MetricStatus.REPORTED,
                    "source_metric_ids": tuple(financing_ids)
                    if key == "annual_negative_financing_components"
                    else (),
                    "period_type": PeriodType.ANNUAL
                    if raw is annual_raw
                    else PeriodType.YEAR_TO_DATE,
                    "fiscal_period": annual["start"] + "/" + annual["end"]
                    if raw is annual_raw
                    else current["start"] + "/" + current["end"],
                    "source": SourceReference(
                        document=raw.provider_id,
                        url=str(raw.canonical_url),
                        location=json.dumps(evidence, sort_keys=True),
                    ),
                }
            )
        )
    definitions = [
        (
            "discontinued_gain_reserve",
            max(values[0]["disposal_gain"], Decimal(0)) + current_disposal,
            operand("disposal_gain") + operand("current_disposal_gain"),
            (
                "Exclude full annual and current positive discontinued disposal gains; "
                "retain disclosed discontinued costs and prior-period subtraction."
            ),
        ),
        (
            "nonoperating_finance_reserve",
            max(rolled("finance"), Decimal(0)),
            operand("finance"),
            (
                "Replace observed positive net finance contribution with zero before the "
                "separate source-calibrated financing-cost forecast; no gross/cash claim."
            ),
        ),
        (
            "other_operating_income_reserve",
            max(rolled("other_operating"), Decimal(0)),
            operand("other_operating"),
            (
                "Exclude positive matched-scope rolling other-operating contribution; no "
                "tax credit or negative-component addback."
            ),
        ),
        (
            "associate_income_reserve",
            max(rolled("associates"), Decimal(0)),
            operand("associates"),
            (
                "Exclude positive rolling associate earnings without crediting losses or "
                "unreceived distributions."
            ),
        ),
        (
            "plan_amendment_reserve",
            plan_gain,
            operand("plan_amendment_gain"),
            (
                "Exclude the current pretax plan-amendment gain outside "
                "other-operating/finance rows; retain tax cost and legal dispute cost."
            ),
        ),
        (
            "financing_cost_forecast",
            financing,
            operand("annual_negative_financing_components"),
            (
                "Assume the prior annual disclosed negative financing components recur "
                "without positive offsets. This is a forecast, not an expense or cash bound."
            ),
        ),
    ]
    reserves: list[dict[str, Any]] = [
        {"name": name, "value": str(value), "source_metric_ids": ids, "assumption": label}
        for name, value, ids, label in definitions
    ]
    zero_net = starting - sum((Decimal(r["value"]) for r in reserves[:-1]), Decimal(0))
    policy = {
        "method": "full_reported_parent_with_source_calibrated_finance_cost",
        "selected_before_price": True,
        "selected_forecast": str(zero_net - financing),
        "zero_net_finance_sensitivity": str(zero_net),
        "current_disposal_rows": interim["disposal_rows"],
        "plan_amendment": interim["plan_amendment"],
        "financing_cost_components": annual["financing_cost_components"],
        "scope": (
            "Full reported parent income; no annual continuing-parent recast "
            "inference. Retain discontinued losses, financing costs, taxes, "
            "depreciation and SBC; no cash EV addition."
        ),
        "limitation": (
            "Historical cost components and negative operating/discontinued results "
            "are not bounds on future funding or earnings; current mandatory "
            "commitments require separate source-backed review."
        ),
    }
    result = parent_earnings_forecast(
        issuer_cik=issuer_cik.zfill(10),
        as_of=model_as_of,
        currency="EUR",
        contract=IFRS_PARENT_CONTRACT,
        periods=periods,
        source_documents=[
            primary_proof(raw)
            | {
                "provider_id": raw.provider_id,
                "form": raw.provider_metadata.get("form"),
                "content_type": raw.content_type,
            }
            for raw in (annual_raw, report)
        ],
        starting_value=starting,
        starting_assumption=(
            "Use the matched reported full-parent annual plus current interim "
            "less prior interim as a future annual forecast starting point; "
            "not reported LTM or continuing-only earnings."
        ),
        reserves=reserves,
        source_metrics=sources,
        forecast_policy=policy,
    )
    result["depositary_receipt"] = annual["depositary_receipt"]
    result["reported_capital"] = _visible_capital(
        interim["pages"], date.fromisoformat(current["end"]), annual["issuer_name"]
    )
    result["reported_capital"]["source_proof"] = {
        "provider_id": report.provider_id,
        "raw_sha256": sha256(report.raw_bytes).hexdigest(),
        "canonical_url": str(report.canonical_url),
        **{
            key: getattr(report, key).isoformat()
            for key in ("published_at", "first_seen_at", "retrieved_at")
        },
    }
    result["funding_review"] = _funding_review(
        interim["pages"],
        result["reported_capital"]["source_proof"],
        date.fromisoformat(current["end"]),
    )
    return result


def ifrs_parent_metrics(
    issuer: str, as_of: datetime, primary: Iterable[RawDocument], supplements: Iterable[RawDocument]
) -> dict[str, Any] | None:
    """Expose native originals and explicit USD display conversion for a parent-only model."""

    originals = tuple(primary) + tuple(supplements)
    rates = [raw for raw in originals if raw.source_name == "ecb_fx"]
    reports = [
        raw
        for raw in originals
        if raw.content_type == "application/pdf"
        and raw.source_type == SourceType.ISSUER_IR
        and raw.provider_metadata.get("financial_source_role") == "issuer_report"
    ]
    if len(rates) != 1 or len(reports) != 1:
        return None
    translation = equity_currency_translation(rates[0], as_of)
    coverage = primary_ifrs_parent_earnings(issuer, as_of, originals)
    if coverage.get("status") != "supported":
        return {"parent_common_earnings": coverage}
    report = reports[0]
    native = coverage["reported_capital"]
    balances = native["values"]
    base = {
        "accession": report.provider_id,
        "end": native["period_end"],
        "filed": report.published_at.astimezone(UTC).date().isoformat(),
        "form": "calculated",
        "primary_reconciliation": native["source_proof"],
    }
    metrics: dict[str, Any] = {
        "parent_common_earnings": coverage,
        "depositary_receipt": coverage["depositary_receipt"],
        "equity_currency_translation": translation.model_dump(mode="json"),
        "ifrs_reported_capital": native,
        "ifrs_funding_review": coverage["funding_review"],
    }
    for name, amount in (
        ("cash", Decimal(balances["cash"])),
        ("debt_total", Decimal(balances["debt_noncurrent"]) + Decimal(balances["debt_current"])),
    ):
        metrics[name] = typed_metric_payload(
            name,
            base
            | {
                "value": str(amount * translation.rate),
                "unit": "USD",
                "concept": "ReportedIFRSBalanceTranslatedToUSD",
                "components": {
                    "native_reported_balance": base
                    | {"value": str(amount), "unit": "EUR", "form": "6-K"},
                    "source_fx": {
                        "value": str(translation.rate),
                        "unit": "USD_per_EUR",
                        "accession": rates[0].provider_id,
                    },
                },
                "currency_translation": translation.model_dump(mode="json"),
            },
            as_of,
        )
    metrics["current_shares"] = typed_metric_payload(
        "current_shares",
        base
        | {
            "value": native["shares"]["ordinary_outstanding"],
            "unit": "shares",
            "concept": "IssuedOrdinarySharesLessTreasury",
            "components": {
                key: base | {"value": native["shares"][key], "unit": "shares", "form": "6-K"}
                for key in ("issued", "treasury")
            },
            "ordinary_share_reconciliation": native["shares"],
        },
        as_of,
    )
    metrics["share_count_quality"] = {"status": "ok", "basis": "source_exact_issued_less_treasury"}
    # This receipt grants denominator authority only. Subsequent funding is a separate gate.
    metrics["current_capital_reconciliation"] = {
        "contract": "ifrs-parent-capital.v1",
        "issuer_cik": issuer,
        "status": "reconciliation_required",
        "component_status": {
            "current_shares": "supported",
            "cash": "reconciliation_required",
            "debt_total": "reconciliation_required",
        },
        "reason": coverage["funding_review"]["reason"],
        "source_inventory": [
            native["source_proof"],
            coverage["depositary_receipt"]["source_proof"],
        ],
        "reported_capital": native,
        "currency_translation": translation.model_dump(mode="json"),
        "events": [],
        "unresolved": [coverage["funding_review"]["reason"]],
        "basis": (
            "Historical reported EUR balances translated for display only; "
            "never added or subtracted in parent-income equity valuation."
        ),
    }
    return metrics
