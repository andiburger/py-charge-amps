"""CSV and printable A4 PDF billing statement generators (zero external PDF dependencies)."""

import csv
from datetime import datetime
from io import BytesIO, StringIO

from chargeampsdata import ChargingSession
from utils.i18n import normalize_language, translate
from utils.utils import get_app_timezone, parse_price_value, resolve_price_for_date, to_local_naive
from xlsxresultwriter import _sanitize_spreadsheet_text, format_rfid_with_alias


class CsvResult:
    """Generates a UTF-8-BOM CSV file of charging sessions and cost totals."""

    def gen_output_file(
        self,
        charge_sessions: list[ChargingSession],
        kwh_price: float | str,
        lang: str = "de",
        rfid_aliases: dict[str, str] | None = None,
        price_history: list[dict] | None = None,
    ) -> BytesIO:
        lang_code = normalize_language(lang)
        price_cents = parse_price_value(kwh_price)
        if price_cents is None or price_cents < 0:
            raise ValueError(translate("err_invalid_price", lang_code))

        delimiter = ";" if lang_code in ("de", "sv") else ","
        text_buf = StringIO()
        writer = csv.writer(text_buf, delimiter=delimiter, lineterminator="\r\n")

        writer.writerow([
            translate("xlsx_col_no", lang_code),
            translate("xlsx_col_start", lang_code),
            translate("xlsx_col_end", lang_code),
            translate("xlsx_col_rfid", lang_code),
            translate("xlsx_col_kwh", lang_code),
            translate("xlsx_col_price", lang_code),
            translate("xlsx_col_cost", lang_code),
        ])

        active_label = translate("status_active_session", lang_code)
        total_kwh = 0.0
        total_cost = 0.0
        for idx, s in enumerate(charge_sessions, start=1):
            kwh = float(s.total_consumption_kwh or 0.0)
            row_price = resolve_price_for_date(s.start_time, price_cents, price_history)
            total_kwh += kwh
            cost_eur = (kwh * row_price) / 100.0
            total_cost += cost_eur
            local_start = to_local_naive(s.start_time)
            local_end = to_local_naive(s.end_time)
            start_str = local_start.strftime("%Y-%m-%d %H:%M") if local_start else "-"
            end_str = local_end.strftime("%Y-%m-%d %H:%M") if local_end else active_label
            display_rfid = _sanitize_spreadsheet_text(
                format_rfid_with_alias(s.rfid, rfid_aliases)
            )
            writer.writerow([
                idx,
                start_str,
                end_str,
                display_rfid,
                f"{kwh:.3f}",
                f"{row_price:.2f}",
                f"{cost_eur:.2f}",
            ])

        writer.writerow([
            "",
            "",
            "",
            translate("xlsx_total", lang_code),
            f"{total_kwh:.3f}",
            "",
            f"{total_cost:.2f}",
        ])

        encoded = ("\ufeff" + text_buf.getvalue()).encode("utf-8")
        return BytesIO(encoded)


def _pdf_escape_bytes(text: str) -> bytes:
    """Encode string to WinAnsi (`cp1252`) and escape PDF string literal metacharacters."""
    win_bytes = text.encode("cp1252", errors="replace")
    escaped = (
        win_bytes.replace(b"\\", b"\\\\")
        .replace(b"(", b"\\(")
        .replace(b")", b"\\)")
    )
    return b"(" + escaped + b")"


class PdfResult:
    """Pure-Python A4 PDF billing receipt generator using Type1 Helvetica (WinAnsiEncoding)."""

    PAGE_W = 595.28
    PAGE_H = 841.89
    MARGIN = 42.0
    ROWS_FIRST_PAGE = 22
    ROWS_NEXT_PAGE = 28

    def gen_output_file(
        self,
        charge_sessions: list[ChargingSession],
        kwh_price: float | str,
        lang: str = "de",
        rfid_aliases: dict[str, str] | None = None,
        period_start: datetime | None = None,
        period_end: datetime | None = None,
        station_name: str | None = None,
        rfid_filter: str | None = None,
        price_history: list[dict] | None = None,
    ) -> BytesIO:
        lang_code = normalize_language(lang)
        price_cents = parse_price_value(kwh_price)
        if price_cents is None or price_cents < 0:
            raise ValueError(translate("err_invalid_price", lang_code))

        row_prices = [
            resolve_price_for_date(s.start_time, price_cents, price_history)
            for s in charge_sessions
        ]
        total_kwh = sum(float(s.total_consumption_kwh or 0.0) for s in charge_sessions)
        total_cost = sum(
            (float(s.total_consumption_kwh or 0.0) * p) / 100.0
            for s, p in zip(charge_sessions, row_prices)
        )
        distinct_prices = sorted({round(p, 4) for p in row_prices}) if row_prices else [round(price_cents, 4)]

        # Split rows across pages
        pages_rows: list[list[tuple[int, ChargingSession, float]]] = []
        indexed = [
            (idx, sess, row_price)
            for idx, (sess, row_price) in enumerate(zip(charge_sessions, row_prices), start=1)
        ]
        if not indexed:
            pages_rows.append([])
        else:
            pages_rows.append(indexed[: self.ROWS_FIRST_PAGE])
            rem = indexed[self.ROWS_FIRST_PAGE :]
            while rem:
                pages_rows.append(rem[: self.ROWS_NEXT_PAGE])
                rem = rem[self.ROWS_NEXT_PAGE :]

        total_pages = len(pages_rows)
        page_streams: list[bytes] = []

        for page_idx, rows_chunk in enumerate(pages_rows, start=1):
            is_first = page_idx == 1
            is_last = page_idx == total_pages
            stream = self._render_page_stream(
                rows_chunk=rows_chunk,
                page_idx=page_idx,
                total_pages=total_pages,
                is_first=is_first,
                is_last=is_last,
                total_count=len(charge_sessions),
                total_kwh=total_kwh,
                total_cost=total_cost,
                distinct_prices=distinct_prices,
                lang_code=lang_code,
                rfid_aliases=rfid_aliases,
                period_start=period_start,
                period_end=period_end,
                station_name=station_name,
                rfid_filter=rfid_filter,
            )
            page_streams.append(stream)

        return BytesIO(self._assemble_pdf(page_streams))

    def _render_page_stream(
        self,
        rows_chunk: list[tuple[int, ChargingSession, float]],
        page_idx: int,
        total_pages: int,
        is_first: bool,
        is_last: bool,
        total_count: int,
        total_kwh: float,
        total_cost: float,
        distinct_prices: list[float],
        lang_code: str,
        rfid_aliases: dict[str, str] | None,
        period_start: datetime | None,
        period_end: datetime | None,
        station_name: str | None,
        rfid_filter: str | None,
    ) -> bytes:
        cmds: list[bytes] = []
        m = self.MARGIN
        content_w = self.PAGE_W - 2 * m

        def draw_rect(x: float, y: float, w: float, h: float, rgb_fill=None, rgb_stroke=None):
            if rgb_fill:
                cmds.append(f"{rgb_fill[0]:.3f} {rgb_fill[1]:.3f} {rgb_fill[2]:.3f} rg".encode())
            if rgb_stroke:
                cmds.append(f"{rgb_stroke[0]:.3f} {rgb_stroke[1]:.3f} {rgb_stroke[2]:.3f} RG 0.6 w".encode())
            op = "B" if (rgb_fill and rgb_stroke) else ("f" if rgb_fill else "S")
            cmds.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {op}".encode())

        def draw_text(x: float, y: float, text: str, font: str = "F1", size: float = 9.5, rgb=(0.06, 0.09, 0.16)):
            cmds.append(
                b"BT "
                + f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg /{font} {size:.1f} Tf {x:.2f} {y:.2f} Td ".encode()
                + _pdf_escape_bytes(text)
                + b" Tj ET"
            )

        y = self.PAGE_H - m

        # Top header bar
        draw_rect(m, y - 46, content_w, 46, rgb_fill=(0.059, 0.463, 0.431))
        draw_text(m + 14, y - 22, translate("pdf_title", lang_code), font="F2", size=15, rgb=(1, 1, 1))
        draw_text(m + 14, y - 37, "Charge Amps Extractor", font="F1", size=9, rgb=(0.82, 0.98, 0.95))

        gen_str = f"{translate('pdf_generated', lang_code)}: {datetime.now(get_app_timezone()).strftime('%Y-%m-%d %H:%M')}"
        draw_text(self.PAGE_W - m - 165, y - 22, gen_str, font="F1", size=8.5, rgb=(0.9, 0.99, 0.97))
        if period_start and period_end:
            p_str = f"{period_start.strftime('%Y-%m-%d')} – {period_end.strftime('%Y-%m-%d')}"
            draw_text(self.PAGE_W - m - 165, y - 36, p_str, font="F2", size=9, rgb=(1, 1, 1))

        y -= 60

        if is_first:
            # Metadata line
            if len(distinct_prices) > 1:
                tariff_label = translate(
                    "pdf_tariff_historic",
                    lang_code,
                    min=f"{distinct_prices[0]:.2f}",
                    max=f"{distinct_prices[-1]:.2f}",
                )
            else:
                single_rate = distinct_prices[0]
                tariff_label = f"{translate('pdf_tariff', lang_code)}: {single_rate:.2f} ct/kWh ({single_rate/100:.4f} €/kWh)"
            meta_parts = [tariff_label]
            if station_name:
                meta_parts.append(f"{translate('pdf_station', lang_code)}: {station_name}")
            if rfid_filter and rfid_filter.lower() != "all":
                meta_parts.append(
                    f"{translate('pdf_filter_rfid', lang_code)}: {format_rfid_with_alias(rfid_filter, rfid_aliases)}"
                )
            draw_text(m, y, "   |   ".join(meta_parts), font="F1", size=8.5, rgb=(0.35, 0.42, 0.50))
            y -= 16

            # 3 KPI summary cards
            box_gap = 10.0
            box_w = (content_w - 2 * box_gap) / 3.0
            box_h = 46.0
            box_y = y - box_h

            draw_rect(m, box_y, box_w, box_h, rgb_fill=(0.973, 0.980, 0.988), rgb_stroke=(0.886, 0.910, 0.941))
            draw_text(m + 10, box_y + 30, translate("kpi_sessions", lang_code).upper(), font="F2", size=7.5, rgb=(0.39, 0.45, 0.55))
            draw_text(m + 10, box_y + 11, str(total_count), font="F2", size=13.5)

            x2 = m + box_w + box_gap
            draw_rect(x2, box_y, box_w, box_h, rgb_fill=(0.973, 0.980, 0.988), rgb_stroke=(0.886, 0.910, 0.941))
            draw_text(x2 + 10, box_y + 30, translate("kpi_consumption", lang_code).upper(), font="F2", size=7.5, rgb=(0.39, 0.45, 0.55))
            draw_text(x2 + 10, box_y + 11, f"{total_kwh:.3f} kWh", font="F2", size=13.5)

            x3 = x2 + box_w + box_gap
            draw_rect(x3, box_y, box_w, box_h, rgb_fill=(0.941, 0.992, 0.980), rgb_stroke=(0.600, 0.965, 0.894))
            draw_text(x3 + 10, box_y + 30, translate("kpi_cost", lang_code).upper(), font="F2", size=7.5, rgb=(0.059, 0.463, 0.431))
            draw_text(x3 + 10, box_y + 11, f"{total_cost:.2f} €", font="F2", size=13.5, rgb=(0.059, 0.463, 0.431))

            y = box_y - 18

        # Table header
        col_x = [m + 6, m + 34, m + 124, m + 214, m + 362, m + 422, m + 468]
        header_h = 20.0
        draw_rect(m, y - header_h, content_w, header_h, rgb_fill=(0.933, 0.949, 0.965), rgb_stroke=(0.80, 0.84, 0.88))
        headers = [
            translate("col_no", lang_code),
            translate("col_start", lang_code),
            translate("col_end", lang_code),
            translate("col_rfid", lang_code),
            "kWh",
            "ct/kWh",
            "EUR",
        ]
        for cx, h_text in zip(col_x, headers):
            draw_text(cx, y - 13.5, h_text, font="F2", size=8.2, rgb=(0.20, 0.25, 0.33))
        y -= header_h

        row_h = 18.5
        active_label = translate("status_active_session", lang_code)

        if not rows_chunk:
            draw_rect(m, y - 28, content_w, 28, rgb_stroke=(0.88, 0.91, 0.94))
            draw_text(m + 12, y - 18, translate("empty_no_results_title", lang_code), font="F1", size=9, rgb=(0.4, 0.45, 0.52))
            y -= 28
        else:
            for idx, sess, row_price in rows_chunk:
                bg = (0.980, 0.986, 0.992) if idx % 2 == 0 else (1.0, 1.0, 1.0)
                draw_rect(m, y - row_h, content_w, row_h, rgb_fill=bg, rgb_stroke=(0.91, 0.93, 0.96))

                kwh = float(sess.total_consumption_kwh or 0.0)
                cost = (kwh * row_price) / 100.0
                local_start = to_local_naive(sess.start_time)
                local_end = to_local_naive(sess.end_time)
                start_s = local_start.strftime("%Y-%m-%d %H:%M") if local_start else "-"
                end_s = local_end.strftime("%Y-%m-%d %H:%M") if local_end else active_label
                rfid_s = format_rfid_with_alias(sess.rfid, rfid_aliases)[:28]

                vals = [
                    str(idx),
                    start_s,
                    end_s,
                    rfid_s,
                    f"{kwh:.3f}",
                    f"{row_price:.2f}",
                    f"{cost:.2f} €",
                ]
                for c_i, (cx, val) in enumerate(zip(col_x, vals)):
                    fnt = "F2" if c_i == 6 else "F1"
                    draw_text(cx, y - 12.8, val, font=fnt, size=8.2)
                y -= row_h

        if is_last:
            draw_rect(m, y - 21, content_w, 21, rgb_fill=(0.941, 0.992, 0.980), rgb_stroke=(0.600, 0.965, 0.894))
            draw_text(col_x[3], y - 14, translate("xlsx_total", lang_code), font="F2", size=8.8)
            draw_text(col_x[4], y - 14, f"{total_kwh:.3f}", font="F2", size=8.8)
            draw_text(col_x[6], y - 14, f"{total_cost:.2f} €", font="F2", size=8.8, rgb=(0.059, 0.463, 0.431))

        # Page footer
        page_label = translate("pdf_page_of", lang_code, page=page_idx, total=total_pages)
        draw_text(self.PAGE_W - m - 70, 24, page_label, font="F1", size=8, rgb=(0.45, 0.50, 0.58))

        return b"\n".join(cmds)

    def _assemble_pdf(self, page_streams: list[bytes]) -> bytes:
        """Assemble a valid PDF 1.4 document with exact xref byte offsets."""
        objects: list[bytes] = []

        # 1: Catalog, 2: Pages, 3: Helvetica, 4: Helvetica-Bold
        num_pages = len(page_streams)
        first_page_obj_id = 5
        kids_refs = " ".join(f"{first_page_obj_id + i * 2} 0 R" for i in range(num_pages))

        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Kids [{kids_refs}] /Count {num_pages} >>".encode())
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

        for i, stream in enumerate(page_streams):
            content_obj_id = first_page_obj_id + i * 2 + 1
            page_dict = (
                f"<< /Type /Page /Parent 2 0 R "
                f"/MediaBox [0 0 {self.PAGE_W:.2f} {self.PAGE_H:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                f"/Contents {content_obj_id} 0 R >>"
            ).encode()
            content_obj = (
                f"<< /Length {len(stream)} >>\nstream\n".encode()
                + stream
                + b"\nendstream"
            )
            objects.append(page_dict)
            objects.append(content_obj)

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for obj_id, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_id} 0 obj\n".encode())
            out.extend(body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode())

        out.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
        )
        return bytes(out)
