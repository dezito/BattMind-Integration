"""Charging history and battery level expenses (engine part)."""
from __future__ import annotations

import datetime
import logging

from ...const import CHARGING_HISTORY_COMBINE_AFTER
from ...utils.formatting import emoji_parse, emoji_text_format, short_month
from ...utils.helpers import days_between, month_first_day

from .imported import ImportedHistory, unknown_figures
from .queries import HistoryQueries
from .storage import HistoryStorage

_LOGGER = logging.getLogger(__name__)


class History(HistoryStorage, HistoryQueries, ImportedHistory):
    """Charging history, combined markdown history and battery level expenses."""

    def charging_history_combine_and_set(self, get_ending_byte_size: bool = False) -> None:
        t = self.t
        history: list[str] = []
        combined_db: dict = {}
        # the hours of an imported file (imported.py) are shown with the recorded ones, but never put into charging_history_db
        imported_db = self.imported_history()
        combined_imported: dict = {}

        if not self.charging_history_db and not imported_db:
            self.history_footer_bytes = 1000
            self.charging_history_total = {"charged_kwh": 0.0, "discharged_kwh": 0.0, "balance_kwh": 0.0}
            self._job_cache.pop("charging_loss", None)
            if not get_ending_byte_size:
                self.set_attr("charging_history", "history", self.t("ui.reason.no_charging_history"))
            return

        def _num(value, default=0.0) -> float:
            return float(value) if isinstance(value, (int, float)) else default

        def _round_or_none(value, decimals=3):
            return round(float(value), decimals) if isinstance(value, (int, float)) else None

        def _fmt(value, decimals=2, default="") -> str:
            return f"{value:.{decimals}f}" if isinstance(value, (int, float)) else default

        def _buy_color(text: str) -> str:
            return f"<font color='white'>{text}</font>"

        def _charge_color(text: str) -> str:
            return f"<font color='lightgreen'>{text}</font>"

        def _solar_color(text: str) -> str:
            return f"<font color='yellow'>{text}</font>"

        def _discharge_color(text: str) -> str:
            return f"<font color='darkorange'>{text}</font>"

        max_entity_attributes_bytes_size = 16384
        history_bytes_buffer = 0 if self.history_footer_bytes is None else self.history_footer_bytes
        max_history_bytes_size = max_entity_attributes_bytes_size - history_bytes_buffer
        current_history_bytes_size = 0

        def history_loop_append(line_or_lines):
            nonlocal current_history_bytes_size
            if isinstance(line_or_lines, list):
                lines = [str(x) for x in line_or_lines]
                history.extend(lines)
                current_history_bytes_size += len("\n".join(lines).encode("utf-8"))
            else:
                text = str(line_or_lines)
                history.append(text)
                current_history_bytes_size += len(text.encode("utf-8"))

        sorted_db = sorted(
            [(when, session, False) for when, session in self.charging_history_db.items()]
            + [(when, session, True) for when, session in imported_db.items()],
            key=lambda item: item[0], reverse=True,
        )
        sorted_db_len = len(sorted_db)

        length = 10
        sub_length = 50
        sub_details_count = 0
        details = False
        add_header = False
        history_too_big_announced = False
        current_history_counter = 0
        combined_block_counter = 0
        own_block_counter = 0  # the recorded blocks alone: imported hours never change which recorded hours are combined
        unknown_blocks = 0  # imported blocks with an amount that is not known (it is in no sum of money)

        charge_label = f"{emoji_parse({'charging': True})}{t('ui.common.price')}<br>{t('ui.common.valuta_kwh')}"
        discharge_label = f"{emoji_parse({'discharging': True})}{t('ui.common.price')}<br>{t('ui.common.valuta_kwh')}"
        savings_label = f"{emoji_parse({'profit': True})}<br>{t('ui.common.valuta_kwh')}"
        without_label = f"{emoji_parse({'without_solar_battery': True})}<br>{t('ui.common.valuta_kwh')}"
        header = (
            f"| {t('ui.common.time')} | %<br>({emoji_parse({'solar': True})}) | kWh<br>({emoji_parse({'solar': True})}) | "
            f"{_charge_color(charge_label)} | {_discharge_color(discharge_label)} | {savings_label} | {_buy_color(without_label)} |"
        )
        align = "|:---:|---:|---:|:---:|:---:|:---:|:---:|"

        history_loop_append("<center>\n")
        history_loop_append(header)
        history_loop_append(align)

        total_keys = (
            "home_consumption_kwh", "discharge_kwh", "solar_production_kwh", "home_consumption_without_solar_kwh",
            "grid_consumption_kwh", "charged_kwh", "charged_cost", "charged_local_kwh", "charged_grid_kwh",
            "charged_pct", "discharged_kwh", "discharged_cost", "discharged_pct", "savings",
            # the kWh whose amount is known: what an average price per kWh is made of (the kWh itself, except for imported hours)
            "charged_cost_kwh", "discharged_cost_kwh", "savings_kwh",
        )
        total = {key: {"total": 0.0} for key in total_keys}

        # per month the cost without solar and battery: [sum, the use it is for, an estimate in it, rows with a figure, imported rows without]
        bare_by_month: dict = {}
        # per amount and month (and "total"): [rows with the amount, imported rows with energy but without it]
        amounts: dict = {name: {} for name in ("charge_cost", "discharge_cost", "savings")}

        def _ensure_month(month):
            for key in total:
                total[key].setdefault(month, 0.0)

        def _level(block: dict, kwh: float) -> float:
            """The battery level the energy of a row is worth at the size in use now, calculated from its kWh (the stored percentage
            is on the scale of the last combine); without kWh, or with a size of 0, what was stored."""
            if kwh > 0.0:
                try:
                    return self.kwh_to_percentage(kwh)
                except ZeroDivisionError:
                    pass
            return _num(block.get("percentage", 0.0))

        def _read_session(session: dict):
            energy_summary = session.get("energy_summary", {}) if isinstance(session.get("energy_summary", {}), dict) else {}
            prices = session.get("prices", {}) if isinstance(session.get("prices", {}), dict) else {}
            charged = session.get("charged", {}) if isinstance(session.get("charged", {}), dict) else {}
            discharged = session.get("discharged", {}) if isinstance(session.get("discharged", {}), dict) else {}
            c_kwh = _num(charged.get("kWh", 0.0))
            c_local = _num(charged.get("kWh_from_local_energy", 0.0))
            savings = discharged.get("savings")
            bare = energy_summary.get("cost_without_solar_battery")  # None: not stored (an older entry) or an interval had no price
            exact = float(bare) if isinstance(bare, (int, float)) and not isinstance(bare, bool) else None
            # without the stored figure the cost is estimated from what the session does hold: the house's use of the hours at their
            # buy price (the same figure, with the average of the hour's price intervals); None when either is missing
            # the use the cost is for (without the ignored consumers); an older entry does not have it and its estimate is of the whole meter
            use_kwh = energy_summary.get("use_kwh")
            use_known = float(use_kwh) if isinstance(use_kwh, (int, float)) and not isinstance(use_kwh, bool) else None
            use, buy = (use_known if use_known is not None else energy_summary.get("home_consumption_kwh")), prices.get("buy_price")
            numeric = all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (use, buy))
            best = exact if exact is not None else (max(float(use), 0.0) * float(buy) if numeric else None)
            return (
                prices,
                c_kwh,
                _level(charged, c_kwh),
                _num(charged.get("cost", 0.0)),
                c_local,
                _num(charged.get("kWh_from_grid", max(c_kwh - c_local, 0.0))),
                _num(discharged.get("kWh", 0.0)),
                _level(discharged, _num(discharged.get("kWh", 0.0))),
                _num(discharged.get("cost", 0.0)),
                float(savings) if isinstance(savings, (int, float)) else 0.0,
                dict(session.get("rules", {})) if isinstance(session.get("rules", {}), dict) else {},
                _num(energy_summary.get("home_consumption_kwh", 0.0)),
                _num(energy_summary.get("solar_production_kwh", 0.0)),
                _num(energy_summary.get("home_consumption_without_solar_kwh", 0.0)),
                _num(energy_summary.get("grid_consumption_kwh", 0.0)),
                exact,
                best,
                use_known,
                use_known if use_known is not None else _num(energy_summary.get("home_consumption_kwh", 0.0)),
            )

        idx = 0
        while idx < sorted_db_len:
            when, session, is_imported = sorted_db[idx]
            if not isinstance(when, datetime.datetime) or not isinstance(session, dict):
                idx += 1
                continue

            (prices, c_kwh, c_pct, c_cost, c_local, c_grid, d_kwh, d_pct, d_cost, savings_num, rules,
             e_home, e_solar, e_home_without_solar, e_grid, e_bare, e_best, e_use, e_den) = _read_session(session)

            if c_kwh <= 0.0 and d_kwh <= 0.0 and c_pct <= 0.0 and d_pct <= 0.0 and savings_num == 0.0:
                idx += 1
                continue

            started = when
            unknown = unknown_figures(session) if is_imported else set()
            whole_day = is_imported and session.get("period") == "day"
            row_counter = combined_block_counter if is_imported else own_block_counter
            used_prices = prices
            total_prices = {k: [] for k in ("buy_price", "sell_price", "powerwall_kwh_price", "kwh_savings", "charge_price", "discharge_price")}

            if row_counter >= CHARGING_HISTORY_COMBINE_AFTER:
                whole_day = is_imported
                j = idx + 1
                while j < sorted_db_len:
                    next_when, next_session, next_imported = sorted_db[j]
                    if not isinstance(next_when, datetime.datetime) or not isinstance(next_session, dict):
                        break
                    if days_between(when, next_when) != 0 or next_imported != is_imported:
                        break
                    if is_imported:
                        unknown |= unknown_figures(next_session)
                    (n_prices, nc_kwh, nc_pct, nc_cost, nc_local, nc_grid, nd_kwh, nd_pct, nd_cost, nsavings, n_rules,
                     ne_home, ne_solar, ne_home_without_solar, ne_grid, ne_bare, ne_best, ne_use, ne_den) = _read_session(next_session)
                    for key in total_prices:
                        if n_prices.get(key):
                            total_prices[key].append(n_prices.get(key))
                    c_kwh += nc_kwh
                    c_pct += nc_pct
                    c_cost += nc_cost
                    c_local += nc_local
                    c_grid += nc_grid
                    d_kwh += nd_kwh
                    d_pct += nd_pct
                    d_cost += nd_cost
                    savings_num += nsavings
                    e_home += ne_home
                    e_solar += ne_solar
                    e_home_without_solar += ne_home_without_solar
                    e_grid += ne_grid
                    # a block with one hour without the figure has none: a part of the sum would look like the whole
                    e_bare = None if e_bare is None or ne_bare is None else e_bare + ne_bare
                    e_best = None if e_best is None or ne_best is None else e_best + ne_best  # (estimates where there is no figure)
                    e_use = None if e_use is None or ne_use is None else e_use + ne_use
                    e_den += ne_den
                    started = next_when
                    rules.update(n_rules)
                    j += 1
                idx = j
            else:
                idx += 1

            combined_block_counter += 1
            row_counter += 1
            own_block_counter += not is_imported
            if unknown:
                # a day with an hour that has no figure has none: a part of the sum would look like the whole (never 0)
                c_cost = 0.0 if "charge_cost" in unknown else c_cost
                d_cost = 0.0 if "discharge_cost" in unknown else d_cost
                savings_num = 0.0 if "savings" in unknown else savings_num
                c_local, c_grid = (0.0, 0.0) if "source" in unknown else (c_local, c_grid)
            missing = {name for name, kwh in (("charge_cost", c_kwh), ("discharge_cost", d_kwh), ("savings", d_kwh)) if name in unknown and kwh > 0.0}
            no_bare = is_imported and e_best is None
            unknown_blocks += bool(missing) or no_bare

            def _avg_price(key):
                values = total_prices[key]
                return _round_or_none(sum(values) / len(values) if values else used_prices.get(key), 3)

            combined = {
                "energy_summary": {
                    "home_consumption_kwh": round(e_home, 3),
                    "solar_production_kwh": round(e_solar, 3),
                    "home_consumption_without_solar_kwh": round(e_home_without_solar, 3),
                    "grid_consumption_kwh": round(e_grid, 3),
                    "cost_without_solar_battery": _round_or_none(e_bare, 3),
                    "use_kwh": _round_or_none(e_use, 3),
                },
                "prices": {key: _avg_price(key) for key in total_prices},
                "charged": {
                    "percentage": round(c_pct, 1),
                    "kWh": round(c_kwh, 3),
                    "kWh_from_grid": round(c_grid, 3),
                    "kWh_from_local_energy": round(c_local, 3),
                    "cost": round(c_cost, 3),
                    "price": _round_or_none(c_cost / c_kwh if c_kwh else None, 3),
                },
                "discharged": {
                    "percentage": round(d_pct, 1),
                    "kWh": round(d_kwh, 3),
                    "cost": round(d_cost, 3),
                    "price": _round_or_none(d_cost / d_kwh if d_kwh else None, 3),
                    "savings": _round_or_none(savings_num, 3),
                },
                "rules": rules,
            }
            if is_imported:
                combined_imported[started] = self.imported_entry(combined, unknown, whole_day)
            else:
                combined_db[started] = combined

            month = month_first_day(started)
            _ensure_month(month)
            for name, kwh in (("charge_cost", c_kwh), ("discharge_cost", d_kwh), ("savings", d_kwh)):
                if kwh > 0.0:
                    for period in (month, "total"):
                        amounts[name].setdefault(period, [0, 0])[name in missing] += 1
            figure = bare_by_month.setdefault(month, [0.0, 0.0, False, 0, 0])
            if no_bare:
                figure[4] += 1
            elif e_bare is None:
                figure[2] = True  # an estimate (or, without even that, a row that is not in the sum)
            if (e_bare if e_bare is not None else e_best) is not None:
                figure[0] += e_bare if e_bare is not None else e_best
                figure[1] += e_den
                figure[3] += 1
            for key, value in (
                ("home_consumption_kwh", e_home), ("solar_production_kwh", e_solar),
                ("home_consumption_without_solar_kwh", e_home_without_solar), ("grid_consumption_kwh", e_grid),
                ("charged_kwh", c_kwh), ("charged_cost", c_cost), ("charged_local_kwh", c_local),
                ("charged_grid_kwh", c_grid), ("charged_pct", c_pct), ("discharged_kwh", d_kwh),
                ("discharged_cost", d_cost), ("discharged_pct", d_pct), ("savings", savings_num),
                ("charged_cost_kwh", 0.0 if "charge_cost" in unknown else c_kwh),
                ("discharged_cost_kwh", 0.0 if "discharge_cost" in unknown else d_kwh),
                ("savings_kwh", 0.0 if "savings" in unknown else d_kwh),
            ):
                total[key][month] += value
                total[key]["total"] += value

            c_local_pct = c_pct * (c_local / c_kwh) if c_kwh > 0 else 0.0
            c_kwh_exact, d_kwh_exact = c_kwh, d_kwh  # the prices per kWh are not made from the rounded kWh shown
            c_kwh = round(c_kwh, 1)
            c_local = round(c_local, 1)
            c_local_pct = round(c_local_pct, 0)
            c_pct = round(c_pct, 0)
            d_kwh = round(d_kwh, 1)
            d_pct = round(d_pct, 0)

            if not history_too_big_announced:
                if current_history_bytes_size >= max_history_bytes_size:
                    history_too_big_announced = True
                    history_loop_append(f"##### {t('ui.charging_history_combine_and_set.too_big_warning')}\n")
                elif current_history_counter == length and not details:
                    details = True
                    history_loop_append(["<details>", f"<summary><b>{t('ui.charging_history_combine_and_set.more_history')}</b></summary>\n"])
                    add_header = True
                elif (
                    current_history_bytes_size < max_history_bytes_size - 1
                    and current_history_counter > length
                    and current_history_counter >= sub_length
                    and current_history_counter % sub_length == 0
                    and (sorted_db_len - idx) >= sub_length
                ):
                    history_loop_append(["\n", "<details>", f"<summary><b>{t('ui.charging_history_combine_and_set.more_history')}</b></summary>\n"])
                    sub_details_count += 1
                    add_header = True

            if current_history_bytes_size < max_history_bytes_size:
                if add_header:
                    add_header = False
                    history_loop_append([header, align])

                if row_counter > CHARGING_HISTORY_COMBINE_AFTER or whole_day:
                    time_str = f"**{started.strftime('%d/%m')}**"
                else:
                    time_str = f"**{started.strftime('%d/%m %H:%M')}**"

                rules_without_solar = dict(rules)
                rules_without_solar.pop("solar", None)
                emoji_str = f"<br>{emoji_text_format(emoji_parse(rules_without_solar), group_size=3)}" if rules else ""

                pct_lines = []
                if c_kwh > 0.0 or c_pct > 0.0:
                    pct_lines = [_charge_color(f"{int(c_pct)}")]
                    if c_local_pct > 0.0 and int(c_local_pct) == int(c_pct):
                        pct_lines = [_solar_color(f"{int(c_local_pct)}")]
                    elif c_local_pct > 0.0:
                        pct_lines.append(_solar_color(f"({int(c_local_pct)})"))
                if d_kwh > 0.0 or d_pct > 0.0:
                    pct_lines.append(_discharge_color(f"-{int(d_pct)}"))
                pct_str = "<br>".join(pct_lines)

                kwh_lines = []
                if c_kwh > 0.0:
                    c_line = _charge_color(_fmt(c_kwh, 1, "0.0"))
                    if c_local == c_kwh:
                        c_line = _solar_color(_fmt(c_local, 1, "0.0"))
                    elif c_local > 0.0:
                        c_line += f"<br>({_solar_color(_fmt(c_local, 1, '0.0'))})"
                    kwh_lines.append(c_line)
                if d_kwh > 0.0:
                    kwh_lines.append(_discharge_color(f"-{_fmt(d_kwh, 1, '0.0')}"))
                kwh_str = "<br>".join(kwh_lines)

                charge_price_unit = (c_cost / c_kwh_exact) if c_kwh > 0 else None
                charge_price_lines = []
                if row_counter < CHARGING_HISTORY_COMBINE_AFTER and not whole_day and d_kwh > 0.0 and not unknown & {"discharge_cost", "savings"}:
                    # what the delivered kWh would have cost without the battery, as the savings were booked: every price
                    # interval at its own price (not the hour's average price)
                    without_battery = savings_num + d_cost
                    charge_price_lines.append(
                        _buy_color(f"{emoji_parse({'without_battery': True})}{_fmt(without_battery, 2, '0.00')}<br>({_fmt(without_battery / d_kwh_exact, 2, '')})")
                    )
                if c_kwh > 0.0:
                    charge_price_lines.append("–" if "charge_cost" in unknown else f"{_fmt(c_cost, 2, '0.00')}<br>({_fmt(charge_price_unit, 2, '')})")
                charge_price_str = "<br>".join(charge_price_lines)

                discharge_price_unit = (d_cost / d_kwh_exact) if d_kwh > 0 else None
                discharge_price_str = (
                    f"{_fmt(d_cost, 2, '0.00')}<br>({_fmt(discharge_price_unit, 2, '')})" if d_kwh > 0.0 else ""
                )
                if "discharge_cost" in unknown and d_kwh > 0.0:
                    discharge_price_str = "–"

                sav_lines = []
                if savings_num != 0.0:
                    sav_lines.append(_fmt(savings_num, 2, "0.00"))
                    if row_counter < CHARGING_HISTORY_COMBINE_AFTER and not whole_day and d_kwh > 0.0:
                        sav_lines.append(f"({_fmt(savings_num / d_kwh_exact, 2, '0.00')})")
                sav_str = "<br>".join(sav_lines) if round(savings_num, 2) != 0.0 else ""
                if "savings" in unknown and d_kwh > 0.0:
                    sav_str = "–"

                # what the house's whole use of these hours would have cost with neither solar panels nor battery (all bought);
                # ≈ where it is estimated from the use and the buy price of the hours (an older entry), – where even that is missing
                shown, mark = (e_bare, "") if e_bare is not None else (e_best, "≈")
                if shown is None:
                    bare_str = "–"
                else:
                    bare_str = f"{mark}{_fmt(shown, 2, '0.00')}"
                    if e_den > 0.0:
                        bare_str += f"<br>({mark}{_fmt(shown / e_den, 2, '')})"
                bare_str = _buy_color(bare_str)

                if pct_str or kwh_str or charge_price_str or discharge_price_str:
                    history_loop_append(
                        f"| {time_str}{emoji_str} | {pct_str} | {kwh_str} | {_charge_color(charge_price_str)} | "
                        f"{_discharge_color(discharge_price_str)} | {sav_str} | {bare_str} |"
                    )
                current_history_counter += 1

            if current_history_counter > length and (sorted_db_len - idx) == 0:
                history_loop_append(["</details>", "\n"] * (sub_details_count + 1))

        if details:
            history.extend(["</details>", "\n"])

        ck_tot = total["charged_kwh"]["total"]
        dk_tot = total["discharged_kwh"]["total"]
        cc_tot = total["charged_cost"]["total"]
        dc_tot = total["discharged_cost"]["total"]

        def _missing(name: str, period) -> int:
            return amounts[name].get(period, (0, 0))[1]

        def _money(name: str, period, currency: str = "", per_kwh: bool = True) -> str:
            """The sum of an amount, with the average per kWh under it. Imported rows can lack the amount: – when none has it (never 0),
            "+ ?" behind a sum that does not have them all."""
            money = {"charge_cost": "charged_cost", "discharge_cost": "discharged_cost", "savings": "savings"}[name]
            if _missing(name, period) and not amounts[name][period][0]:
                return "–"
            kwh = total[f"{money}_kwh"][period]
            unit = f"<br>({_fmt(total[money][period] / kwh, 2, '')})" if per_kwh and kwh > 0 else ""
            return f"{total[money][period]:.2f}{currency}{' + ?' if _missing(name, period) else ''}{unit}"

        net_kwh = ck_tot - dk_tot
        # what is not known on one side would be read as a gain or a loss
        net_known = not _missing("charge_cost", "total") and not _missing("discharge_cost", "total")
        net_str = f"{cc_tot - dc_tot:.2f}{t('ui.common.valuta')}" if net_known else "–"
        self.charging_history_total = {"charged_kwh": ck_tot, "discharged_kwh": dk_tot, "balance_kwh": net_kwh}

        spacing_style = "display:inline-block; text-align:center;"
        col_charge = (
            f"<span style='{spacing_style}'>{emoji_parse({'charging': True})}{_fmt(ck_tot, 1, '0.0')}kWh&nbsp;&nbsp;&nbsp;"
            f"{_money('charge_cost', 'total', t('ui.common.valuta'), per_kwh=False)}<br></span>"
        )
        col_discharge = (
            f"<span style='{spacing_style}'>{emoji_parse({'discharging': True})}{_fmt(dk_tot, 1, '0.0')}kWh&nbsp;&nbsp;&nbsp;"
            f"{_money('discharge_cost', 'total', t('ui.common.valuta'), per_kwh=False)}<br></span>"
        )
        col_net = (
            f"<span style='{spacing_style}'>{emoji_parse({'balance': True})}{_fmt(net_kwh, 1, '0.0')}kWh&nbsp;&nbsp;&nbsp;"
            f"{net_str}<br></span>"
        )
        first_line = f"{t('ui.common.total')}: {_charge_color(col_charge)}{_discharge_color(col_discharge)}{col_net}"

        def _bare_text(figure) -> str:
            """The cost without solar and battery of a month or of everything: ≈ in front when a row of it is estimated or has no figure,
            the cost per kWh of the use under it; – without any figure, "+ ?" when imported rows have none."""
            if not figure[3]:
                return "–"
            mark = "≈" if figure[2] else ""
            per_kwh = f"<br>({mark}{_fmt(figure[0] / figure[1], 2, '')})" if figure[1] > 0.0 else ""
            return f"{mark}{figure[0]:.2f}{' + ?' if figure[4] else ''}{per_kwh}"

        bare_total = [sum(f[0] for f in bare_by_month.values()), sum(f[1] for f in bare_by_month.values()),
                      any(f[2] for f in bare_by_month.values()), sum(f[3] for f in bare_by_month.values()),
                      sum(f[4] for f in bare_by_month.values())]
        # a line of its own like the others of the total: the use of the house and what it would have cost without solar and battery
        bare_first = (
            f"<br><span style='{spacing_style}'>{emoji_parse({'without_solar_battery': True})}{'≈' if bare_total[2] else ''}"
            f"{_fmt(bare_total[1], 1, '0.0')}kWh&nbsp;&nbsp;&nbsp;{'≈' if bare_total[2] else ''}{bare_total[0]:.2f}{t('ui.common.valuta')}"
            f"{' + ?' if bare_total[4] else ''}</span>"
            if bare_total[3] else ""
        )

        savings_first = _money("savings", "total", t("ui.common.valuta"), per_kwh=False)
        history.append("---")
        history.append("<details>")
        history.append(f"\n<summary><b>{first_line}{emoji_parse({'profit': True})} {savings_first}{bare_first}</b></summary>\n")
        history.extend([
            f"| {t('ui.charging_history_combine_and_set.month')} | kWh<br>{emoji_parse({'charging': True})} | "
            f"kWh<br>{emoji_parse({'discharging': True})} | kWh<br>{emoji_parse({'balance': True})} | "
            f"{t('ui.common.price')}<br>{emoji_parse({'charging': True})} | {t('ui.common.price')}<br>{emoji_parse({'discharging': True})} | "
            f"{emoji_parse({'profit': True})} | {emoji_parse({'without_solar_battery': True})} |",
            "|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|",
        ])

        month_keys = [k for k in total["charged_kwh"] if isinstance(k, datetime.datetime)]
        for month in sorted(month_keys):
            ck = total["charged_kwh"][month]
            dk = total["discharged_kwh"][month]
            month_name = short_month(t(f"ui.calendar.month_names.{month.strftime('%B').lower()}"))  # (shortened: the table has 8 columns)
            history.append(
                f"| {month_name}<br>{month.strftime('%Y')} | {ck:.1f} | -{dk:.1f} | {ck - dk:.1f} | "
                f"{_money('charge_cost', month)} | {_money('discharge_cost', month)} | {_money('savings', month)} | "
                f"{_bare_text(bare_by_month.get(month, [0.0, 0.0, False, 0, 0]))} |"
            )

        history.append(
            f"| **{t('ui.common.total')}** | **{ck_tot:.1f}** | **-{dk_tot:.1f}** | **{net_kwh:.1f}** | "
            f"**{_money('charge_cost', 'total')}** | **{_money('discharge_cost', 'total')}** | "
            f"**{_money('savings', 'total')}** | **{_bare_text(bare_total)}** |"
        )
        if unknown_blocks:
            history.append(f"\n{t('ui.history_csv.unknown_money', count=unknown_blocks)}\n")
        history.append("\n</details>\n")
        history.append("</center>")

        total_history_bytes_size = len("\n".join(history).encode("utf-8"))
        self.history_footer_bytes = total_history_bytes_size - current_history_bytes_size + 1000

        if not get_ending_byte_size:
            self.set_attr("charging_history", "history", "\n".join(history) if history else self.t("ui.reason.no_charging_history"))
            if combined_db != self.charging_history_db:
                self.charging_history_db = combined_db
                self.mark_dirty("charging_history")
            if combined_imported != imported_db:
                self.store_imported_history(combined_imported)
