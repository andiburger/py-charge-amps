from io import BytesIO
import xlsxwriter
from chargeampsdata import ChargingSession


class XlsxResult:
    """Class to generate an xlsx file with charging sessions data."""

    def __init__(self):
        return None

    def gen_output_file(
        self, charge_sessions: list[ChargingSession], kwh_price: float | str
    ) -> BytesIO:
        """
        Generates an xlsx file with the charging sessions data.
        :param charge_sessions: List of ChargingSession objects
        :param kwh_price: Price per kWh in cents
        :return: BytesIO object containing the xlsx file
        """
        price_cents = float(str(kwh_price).replace(",", "."))
        output = BytesIO()

        workbook = xlsxwriter.Workbook(output, {"in_memory": True})
        worksheet = workbook.add_worksheet("Charging Summary")

        # Column widths for clean readability
        worksheet.set_column(0, 0, 10)
        worksheet.set_column(1, 2, 20)
        worksheet.set_column(3, 3, 20)
        worksheet.set_column(4, 4, 14)
        worksheet.set_column(5, 5, 14)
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
            "num_format": "#,##0.00",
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
            "Nr.",
            "Start",
            "Ende",
            "RFID Tag",
            "Verbrauch (kWh)",
            "Preis (ct/kWh)",
            "Kosten (€)",
        ]
        for col, title in enumerate(headers):
            worksheet.write(0, col, title, header_format)

        row = 1
        for idx, csession in enumerate(charge_sessions, start=1):
            worksheet.write_number(row, 0, idx, cell_format)
            if csession.start_time:
                naive_start = csession.start_time.replace(tzinfo=None)
                worksheet.write_datetime(row, 1, naive_start, date_format)
            else:
                worksheet.write_string(row, 1, "-", cell_format)

            if csession.end_time:
                naive_end = csession.end_time.replace(tzinfo=None)
                worksheet.write_datetime(row, 2, naive_end, date_format)
            else:
                worksheet.write_string(row, 2, "Aktiv", cell_format)

            worksheet.write_string(row, 3, csession.rfid or "-", cell_format)
            worksheet.write_number(
                row, 4, float(csession.total_consumption_kwh or 0.0), kwh_format
            )
            worksheet.write_number(row, 5, price_cents, cents_format)
            excel_row = row + 1
            worksheet.write_formula(
                row, 6, f"=E{excel_row}*F{excel_row}/100", euros
            )
            row += 1

        worksheet.write_string(row, 3, "Gesamt", summary_label_format)
        if row > 1:
            last_excel_row = row  # 0-based `row` equals 1-based last data row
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
