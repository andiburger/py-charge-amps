from io import BytesIO
import xlsxwriter
from chargeampsdata import ChargingSession
from utils.i18n import normalize_language, translate
from utils.utils import parse_price_value, resolve_price_for_date, to_local_naive


def _sanitize_spreadsheet_text(value: str | None) -> str:
    """Prevent spreadsheet formula injection on untrusted string fields."""
    if value is None:
        return "-"
    text = str(value).strip()
    if not text:
        return "-"
    if text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def format_rfid_with_alias(rfid: str | None, aliases: dict[str, str] | None = None) -> str:
    """Format RFID tag alongside its configured alias if present."""
    raw = (rfid or "").strip()
    if not raw or raw == "-":
        return "-"
    if aliases:
        alias = aliases.get(raw.upper())
        if alias:
            return f"{alias} ({raw})"
    return raw


class XlsxResult:
    """Class to generate a localized xlsx file with charging sessions data."""

    def __init__(self):
        return None

    def gen_output_file(
        self,
        charge_sessions: list[ChargingSession],
        kwh_price: float | str,
        lang: str = "de",
        rfid_aliases: dict[str, str] | None = None,
        price_history: list[dict] | None = None,
    ) -> BytesIO:
        """
        Generates an xlsx file with the charging sessions data.
        :param charge_sessions: List of ChargingSession objects
        :param kwh_price: Price per kWh in cents
        :param lang: Language code ('de', 'en', 'sv')
        :return: BytesIO object containing the xlsx file
        """
        lang_code = normalize_language(lang)
        price_cents = parse_price_value(kwh_price)
        if price_cents is None or price_cents < 0:
            raise ValueError(translate("err_invalid_price", lang_code))

        output = BytesIO()

        workbook = xlsxwriter.Workbook(output, {"in_memory": True})
        sheet_title = translate("xlsx_sheet_name", lang_code)[:31]
        worksheet = workbook.add_worksheet(sheet_title)

        worksheet.set_column(0, 0, 10)
        worksheet.set_column(1, 2, 20)
        worksheet.set_column(3, 3, 28)
        worksheet.set_column(4, 4, 16)
        worksheet.set_column(5, 5, 16)
        worksheet.set_column(6, 6, 16)

        header_format = workbook.add_format({
            "align": "center",
            "valign": "vcenter",
            "bold": True,
            "bg_color": "#EEF2F6",
            "border": 1,
            "bottom": 2,
        })
        summary_label_format = workbook.add_format({
            "align": "right",
            "bold": True,
            "bg_color": "#F8FAFC",
            "border": 1,
            "top": 2,
        })
        summary_kwh_format = workbook.add_format({
            "align": "center",
            "num_format": "#,##0.000",
            "bold": True,
            "bg_color": "#F8FAFC",
            "border": 1,
            "top": 2,
        })
        header_format_euros = workbook.add_format({
            "align": "center",
            "num_format": "#,##0.00 €",
            "bold": True,
            "bg_color": "#ECFDF5",
            "border": 1,
            "top": 2,
        })
        cell_format = workbook.add_format({
            "align": "center",
            "border": 1,
        })
        kwh_format = workbook.add_format({
            "align": "center",
            "num_format": "#,##0.000",
            "border": 1,
        })
        cents_format = workbook.add_format({
            "align": "center",
            "num_format": "#,##0.00",
            "border": 1,
        })
        euros = workbook.add_format({
            "align": "center",
            "num_format": "#,##0.00 €",
            "border": 1,
        })
        date_format = workbook.add_format({
            "align": "center",
            "num_format": "yyyy-mm-dd hh:mm",
            "border": 1,
        })

        headers = [
            translate("xlsx_col_no", lang_code),
            translate("xlsx_col_start", lang_code),
            translate("xlsx_col_end", lang_code),
            translate("xlsx_col_rfid", lang_code),
            translate("xlsx_col_kwh", lang_code),
            translate("xlsx_col_price", lang_code),
            translate("xlsx_col_cost", lang_code),
        ]
        for col, title in enumerate(headers):
            worksheet.write(0, col, title, header_format)

        active_label = translate("status_active_session", lang_code)
        row = 1
        for idx, csession in enumerate(charge_sessions, start=1):
            worksheet.write_number(row, 0, idx, cell_format)
            if csession.start_time:
                naive_start = to_local_naive(csession.start_time)
                worksheet.write_datetime(row, 1, naive_start, date_format)
            else:
                worksheet.write_string(row, 1, "-", cell_format)

            if csession.end_time:
                naive_end = to_local_naive(csession.end_time)
                worksheet.write_datetime(row, 2, naive_end, date_format)
            else:
                worksheet.write_string(row, 2, active_label, cell_format)

            display_rfid = format_rfid_with_alias(csession.rfid, rfid_aliases)
            worksheet.write_string(
                row, 3, _sanitize_spreadsheet_text(display_rfid), cell_format
            )
            worksheet.write_number(
                row, 4, float(csession.total_consumption_kwh or 0.0), kwh_format
            )
            row_price = resolve_price_for_date(csession.start_time, price_cents, price_history)
            worksheet.write_number(row, 5, row_price, cents_format)
            excel_row = row + 1
            worksheet.write_formula(
                row, 6, f"=E{excel_row}*F{excel_row}/100", euros
            )
            row += 1

        worksheet.write_string(
            row, 3, translate("xlsx_total", lang_code), summary_label_format
        )
        if row > 1:
            last_excel_row = row
            worksheet.write_formula(
                row, 4, f"=SUM(E2:E{last_excel_row})", summary_kwh_format
            )
            worksheet.write_blank(row, 5, None, summary_label_format)
            worksheet.write_formula(
                row, 6, f"=SUM(G2:G{last_excel_row})", header_format_euros
            )
        else:
            worksheet.write_number(row, 4, 0.0, summary_kwh_format)
            worksheet.write_blank(row, 5, None, summary_label_format)
            worksheet.write_number(row, 6, 0.0, header_format_euros)

        workbook.close()
        output.seek(0)
        return output
