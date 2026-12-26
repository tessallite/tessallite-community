"""Locale reference codes for the regional settings (Bug-7189, Bug-6660).

Static data, no dependency: ISO 4217 currency codes and ISO 3166-1 alpha-2
country codes. Time zones are validated with the standard library
(``zoneinfo``), so they need no list here.

``CURRENCIES`` maps each active ISO 4217 code to the symbol and number of
decimals the web app shows for it. The web app formats with the browser's
``Intl.NumberFormat("en-US", {style: "currency"})``; this table holds what that
formatter produces, so Excel (XMLA FORMAT_STRING) and the web app show the same
symbol and decimals for a model's currency.
"""
from __future__ import annotations

#: Built-in defaults of the regional settings group, used when neither the
#: model nor its project sets a value (owner, 2026-10-02).
DEFAULT_CURRENCY = "USD"
DEFAULT_TIMEZONE = "GMT"
DEFAULT_COUNTRY = "US"

#: ISO 4217 code -> (symbol, decimals), as shown by en-US Intl.NumberFormat.
CURRENCIES: dict[str, tuple[str, int]] = {
    "AED": ("AED", 2),
    "AFN": ("AFN", 0),
    "ALL": ("ALL", 0),
    "AMD": ("AMD", 2),
    "ANG": ("ANG", 2),
    "AOA": ("AOA", 2),
    "ARS": ("ARS", 2),
    "AUD": ("A$", 2),
    "AWG": ("AWG", 2),
    "AZN": ("AZN", 2),
    "BAM": ("BAM", 2),
    "BBD": ("BBD", 2),
    "BDT": ("BDT", 2),
    "BGN": ("BGN", 2),
    "BHD": ("BHD", 3),
    "BIF": ("BIF", 0),
    "BMD": ("BMD", 2),
    "BND": ("BND", 2),
    "BOB": ("BOB", 2),
    "BRL": ("R$", 2),
    "BSD": ("BSD", 2),
    "BTN": ("BTN", 2),
    "BWP": ("BWP", 2),
    "BYN": ("BYN", 2),
    "BZD": ("BZD", 2),
    "CAD": ("CA$", 2),
    "CDF": ("CDF", 2),
    "CHF": ("CHF", 2),
    "CLP": ("CLP", 0),
    "CNY": ("CN¥", 2),
    "COP": ("COP", 2),
    "CRC": ("CRC", 2),
    "CUP": ("CUP", 2),
    "CVE": ("CVE", 2),
    "CZK": ("CZK", 2),
    "DJF": ("DJF", 0),
    "DKK": ("DKK", 2),
    "DOP": ("DOP", 2),
    "DZD": ("DZD", 2),
    "EGP": ("EGP", 2),
    "ERN": ("ERN", 2),
    "ETB": ("ETB", 2),
    "EUR": ("€", 2),
    "FJD": ("FJD", 2),
    "FKP": ("FKP", 2),
    "GBP": ("£", 2),
    "GEL": ("GEL", 2),
    "GHS": ("GHS", 2),
    "GIP": ("GIP", 2),
    "GMD": ("GMD", 2),
    "GNF": ("GNF", 0),
    "GTQ": ("GTQ", 2),
    "GYD": ("GYD", 2),
    "HKD": ("HK$", 2),
    "HNL": ("HNL", 2),
    "HTG": ("HTG", 2),
    "HUF": ("HUF", 2),
    "IDR": ("IDR", 2),
    "ILS": ("₪", 2),
    "INR": ("₹", 2),
    "IQD": ("IQD", 0),
    "IRR": ("IRR", 0),
    "ISK": ("ISK", 0),
    "JMD": ("JMD", 2),
    "JOD": ("JOD", 3),
    "JPY": ("¥", 0),
    "KES": ("KES", 2),
    "KGS": ("KGS", 2),
    "KHR": ("KHR", 2),
    "KMF": ("KMF", 0),
    "KPW": ("KPW", 0),
    "KRW": ("₩", 0),
    "KWD": ("KWD", 3),
    "KYD": ("KYD", 2),
    "KZT": ("KZT", 2),
    "LAK": ("LAK", 0),
    "LBP": ("LBP", 0),
    "LKR": ("LKR", 2),
    "LRD": ("LRD", 2),
    "LSL": ("LSL", 2),
    "LYD": ("LYD", 3),
    "MAD": ("MAD", 2),
    "MDL": ("MDL", 2),
    "MGA": ("MGA", 0),
    "MKD": ("MKD", 2),
    "MMK": ("MMK", 0),
    "MNT": ("MNT", 2),
    "MOP": ("MOP", 2),
    "MRU": ("MRU", 2),
    "MUR": ("MUR", 2),
    "MVR": ("MVR", 2),
    "MWK": ("MWK", 2),
    "MXN": ("MX$", 2),
    "MYR": ("MYR", 2),
    "MZN": ("MZN", 2),
    "NAD": ("NAD", 2),
    "NGN": ("NGN", 2),
    "NIO": ("NIO", 2),
    "NOK": ("NOK", 2),
    "NPR": ("NPR", 2),
    "NZD": ("NZ$", 2),
    "OMR": ("OMR", 3),
    "PAB": ("PAB", 2),
    "PEN": ("PEN", 2),
    "PGK": ("PGK", 2),
    "PHP": ("₱", 2),
    "PKR": ("PKR", 2),
    "PLN": ("PLN", 2),
    "PYG": ("PYG", 0),
    "QAR": ("QAR", 2),
    "RON": ("RON", 2),
    "RSD": ("RSD", 0),
    "RUB": ("RUB", 2),
    "RWF": ("RWF", 0),
    "SAR": ("SAR", 2),
    "SBD": ("SBD", 2),
    "SCR": ("SCR", 2),
    "SDG": ("SDG", 2),
    "SEK": ("SEK", 2),
    "SGD": ("SGD", 2),
    "SHP": ("SHP", 2),
    "SLE": ("SLE", 2),
    "SOS": ("SOS", 0),
    "SRD": ("SRD", 2),
    "SSP": ("SSP", 2),
    "STN": ("STN", 2),
    "SVC": ("SVC", 2),
    "SYP": ("SYP", 0),
    "SZL": ("SZL", 2),
    "THB": ("THB", 2),
    "TJS": ("TJS", 2),
    "TMT": ("TMT", 2),
    "TND": ("TND", 3),
    "TOP": ("TOP", 2),
    "TRY": ("TRY", 2),
    "TTD": ("TTD", 2),
    "TWD": ("NT$", 2),
    "TZS": ("TZS", 2),
    "UAH": ("UAH", 2),
    "UGX": ("UGX", 0),
    "USD": ("$", 2),
    "UYU": ("UYU", 2),
    "UZS": ("UZS", 2),
    "VES": ("VES", 2),
    "VND": ("₫", 0),
    "VUV": ("VUV", 0),
    "WST": ("WST", 2),
    "XAF": ("FCFA", 0),
    "XCD": ("EC$", 2),
    "XCG": ("Cg.", 2),
    "XOF": ("F\u202fCFA", 0),
    "XPF": ("CFPF", 0),
    "YER": ("YER", 0),
    "ZAR": ("ZAR", 2),
    "ZMW": ("ZMW", 2),
    "ZWG": ("ZWG", 2),

}

#: ISO 3166-1 alpha-2 country codes.
COUNTRIES: frozenset[str] = frozenset({
    "AD", "AE", "AF", "AG", "AI", "AL", "AM", "AO", "AQ", "AR", "AS", "AT",
    "AU", "AW", "AX", "AZ", "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI",
    "BJ", "BL", "BM", "BN", "BO", "BQ", "BR", "BS", "BT", "BV", "BW", "BY",
    "BZ", "CA", "CC", "CD", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CR", "CU", "CV", "CW", "CX", "CY", "CZ", "DE", "DJ", "DK", "DM",
    "DO", "DZ", "EC", "EE", "EG", "EH", "ER", "ES", "ET", "FI", "FJ", "FK",
    "FM", "FO", "FR", "GA", "GB", "GD", "GE", "GF", "GG", "GH", "GI", "GL",
    "GM", "GN", "GP", "GQ", "GR", "GS", "GT", "GU", "GW", "GY", "HK", "HM",
    "HN", "HR", "HT", "HU", "ID", "IE", "IL", "IM", "IN", "IO", "IQ", "IR",
    "IS", "IT", "JE", "JM", "JO", "JP", "KE", "KG", "KH", "KI", "KM", "KN",
    "KP", "KR", "KW", "KY", "KZ", "LA", "LB", "LC", "LI", "LK", "LR", "LS",
    "LT", "LU", "LV", "LY", "MA", "MC", "MD", "ME", "MF", "MG", "MH", "MK",
    "ML", "MM", "MN", "MO", "MP", "MQ", "MR", "MS", "MT", "MU", "MV", "MW",
    "MX", "MY", "MZ", "NA", "NC", "NE", "NF", "NG", "NI", "NL", "NO", "NP",
    "NR", "NU", "NZ", "OM", "PA", "PE", "PF", "PG", "PH", "PK", "PL", "PM",
    "PN", "PR", "PS", "PT", "PW", "PY", "QA", "RE", "RO", "RS", "RU", "RW",
    "SA", "SB", "SC", "SD", "SE", "SG", "SH", "SI", "SJ", "SK", "SL", "SM",
    "SN", "SO", "SR", "SS", "ST", "SV", "SX", "SY", "SZ", "TC", "TD", "TF",
    "TG", "TH", "TJ", "TK", "TL", "TM", "TN", "TO", "TR", "TT", "TV", "TW",
    "TZ", "UA", "UG", "UM", "US", "UY", "UZ", "VA", "VC", "VE", "VG", "VI",
    "VN", "VU", "WF", "WS", "YE", "YT", "ZA", "ZM", "ZW",
})


def currency_format_string(code: str | None) -> str:
    """The Excel / SSAS number format for amounts in ``code``.

    The US dollar keeps the classic ``$#,##0.00``. Every other currency puts
    its symbol in quotes before the number, with a space after a letter
    symbol (``"€"#,##0.00``, ``"CHF "#,##0.00``, ``"¥"#,##0``). An unknown or
    empty code falls back to the built-in default currency.
    """
    prefix, decimals = currency_prefix(code)
    number = "#,##0" + ("." + "0" * decimals if decimals else "")
    if prefix == "$":
        return "$" + number
    return '"' + prefix + '"' + number


def currency_prefix(code: str | None) -> tuple[str, int]:
    """The text written before an amount in ``code`` and its decimal places.

    A letter symbol is followed by a space (``"CHF "``); ``("€", 2)``,
    ``("¥", 0)``. An unknown or empty code falls back to the built-in default
    currency. Shared by the XMLA format string above and the KPI formatter.
    """
    symbol, decimals = CURRENCIES.get(
        (code or "").strip().upper(), CURRENCIES[DEFAULT_CURRENCY],
    )
    if symbol[-1:].isalpha():
        symbol += " "
    return symbol, decimals
