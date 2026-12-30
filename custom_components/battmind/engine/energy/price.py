"""The database of the price of the energy in the battery."""
from __future__ import annotations

import datetime
import logging
from copy import deepcopy

from ...prices.intervals import hourly_price_averages
from ...utils.helpers import average, day_of_week

_LOGGER = logging.getLogger(__name__)


class EnergyPrice:
    """The database of the price of the energy in the battery."""

    def load_kwh_prices(self, database) -> None:
        if database is not None:
            database = deepcopy(database) if isinstance(database, dict) else {}
            database.pop("version", None)
            self.kwh_avg_prices_db = database
        db = self.kwh_avg_prices_db
        for name in ("history", "history_sell"):
            for hour in range(24):
                for dow in range(7):
                    db.setdefault(name, {}).setdefault(hour, {}).setdefault(dow, [])
        for name in ("max", "mean", "min"):
            db.setdefault(name, [])
        # the tariffs of the last complete Energi Data Service read (a damaged entry gives none): a read without tariffs is completed with them
        provider = getattr(self, "price_provider", None)
        if provider is not None:
            provider.load_tariff_memory(db.get("tariffs"))
            provider.load_kept_prices(db.get("kept_prices"))

    def keep_tariff_memory(self) -> None:
        """The tariffs of the last complete Energi Data Service read, in the price database under "tariffs" (kept over a restart)."""
        provider = getattr(self, "price_provider", None)
        if provider is None or "history" not in self.kwh_avg_prices_db:
            return  # an empty database is set up first (append_kwh_prices); the next read is kept
        memory = provider.tariff_memory_for_store()
        if memory is not None and self.kwh_avg_prices_db.get("tariffs") != memory:
            self.kwh_avg_prices_db["tariffs"] = memory
            self.mark_dirty("kwh_avg_prices")
        kept = provider.kept_prices_for_store()
        if kept and self.kwh_avg_prices_db.get("kept_prices") != kept:
            self.kwh_avg_prices_db["kept_prices"] = kept
            self.mark_dirty("kwh_avg_prices")

    def append_kwh_prices(self) -> None:
        """Store today's prices once a day (needs at least 23 hours)."""
        if not self.kwh_avg_prices_db:
            self.load_kwh_prices({})
        db = self.kwh_avg_prices_db
        today = self.now().date()
        if isinstance(db.get("last_save"), datetime.datetime) and db["last_save"].date() == today:
            return
        provider = self.price_provider
        refund = provider.refund if provider else 0.0
        # only the provider's real prices - never a forecast (a market without published prices stores nothing), and the
        # hours filled from the history must not be stored again
        # one price per hour: the average over time of its price intervals, never the price of one of them
        grid = {ts.hour: price for ts, price in hourly_price_averages(provider.get_buy_real_prices() if provider else {}).items() if ts.date() == today}
        sell = {ts.hour: price for ts, price in hourly_price_averages(provider.get_sell_real_prices() if provider else {}).items() if ts.date() == today}
        if len(grid) < 23:
            _LOGGER.warning("Missing hours in today's prices (buy %s, sell %s), not saving the price history", len(grid), len(sell))
            return
        if len(sell) < 23:
            # a day with missing sell hours only stores the buy prices (sell prices are stored also
            # without solar panels - the battery sells too)
            sell = {}

        keep = self.config["database"]["kwh_avg_prices_db_data_to_save"]
        prices = [price - refund for price in grid.values()]
        db["max"] = [max(prices), *db["max"]][:keep]
        db["mean"] = [round(average(prices), 3), *db["mean"]][:keep]
        db["min"] = [min(prices), *db["min"]][:keep]
        dow = day_of_week(self.now())
        for hour, price in grid.items():
            db["history"][hour][dow] = [price - refund, *db["history"][hour][dow]][:keep]
            if hour in sell:
                db["history_sell"][hour][dow] = [round(sell[hour], 3), *db["history_sell"][hour][dow]][:keep]
        db["last_save"] = self.now()
        self.mark_dirty("kwh_avg_prices")
