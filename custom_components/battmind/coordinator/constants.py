"""Timings and keys shared by the coordinator modules."""
STATISTICS_REFRESH_SECONDS = 300
SETTINGS_DEBOUNCE_SECONDS = 5
FORECAST_TIMEOUT = 30
# the statistics the analysis reads once: tried this many times (at the start and after each hour) before it is left to the next start
BACKFILL_TRIES = 24
# the wind gusts for the storm warning: read again after this long, and sooner when the last read gave none
GUST_REFRESH_SECONDS = 1800
GUST_RETRY_SECONDS = 300
