import json
import re
from importlib.resources import files
from pathlib import Path

import pandas as pd

MIN_DAILY_CALLS = 10
# per request time percentiles of a day; over several days the median of the daily values is used
PERCENTILES = ["median_time", "p75_time", "p90_time"]
# model method calls read better as model/method, which also sets them apart from plain /routes
RPC_PREFIX = re.compile(r"^/web/dataset/call_(kw|button)/")


def load(path: Path) -> pd.DataFrame:
    """Per (date, url) stats of a fetched request log, for urls called more than MIN_DAILY_CALLS times that day.
    hourly holds the url's server time in each hour of the day (0 to 23), by the time the request was logged."""
    df = pd.read_csv(
        path,
        sep=" ",
        header=None,
        names=["date", "time", "url", "query_count", "query_time", "remaining_time"],
        usecols=["date", "time", "url", "query_count", "query_time", "remaining_time"],
    )
    df["url"] = df["url"].str.split("?").str[0]
    df["total_time"] = df["query_time"] + df["remaining_time"]
    hours = df.groupby(["date", "url", df["time"].str[:2].astype(int)])["total_time"].sum().unstack(fill_value=0).reindex(columns=range(24), fill_value=0)
    groups = df.groupby(["date", "url"])
    daily = groups.agg(
        count=("url", "size"),
        query_count=("query_count", "sum"),
        query_time=("query_time", "sum"),
        remaining_time=("remaining_time", "sum"),
        total_time=("total_time", "sum"),
    ).join(groups["total_time"].quantile([0.5, 0.75, 0.9]).unstack().set_axis(PERCENTILES, axis=1)).join(
        pd.Series(hours.round(2).values.tolist(), index=hours.index, name="hourly")).reset_index()
    return daily[daily["count"] > MIN_DAILY_CALLS]


def summary(daily: pd.DataFrame) -> pd.DataFrame:
    """Per url stats over the whole period."""
    return daily.groupby("url").agg(
        count=("count", "sum"),
        total_time=("total_time", "sum"),
        query_time=("query_time", "sum"),
        remaining_time=("remaining_time", "sum"),
        query_count=("query_count", "sum"),
        **{p: (p, "median") for p in PERCENTILES},
    )


def between(daily: pd.DataFrame, start: str | None, end: str | None) -> pd.DataFrame:
    return daily[daily["date"].between(start or "0000", end or "9999")]


def route(url: str) -> str:
    return RPC_PREFIX.sub("", url)


def duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes}m {seconds:02d}s" if minutes < 60 else f"{minutes // 60}h {minutes % 60:02d}m"


def report(daily: pd.DataFrame, source: str, start: str | None, end: str | None) -> str:
    """Self-contained HTML report: the page aggregates the daily rows itself so it can be filtered."""
    columns = ["date", "url", "count", "query_count", "query_time", "remaining_time", *PERCENTILES, "hourly"]
    data = {"source": source, "start": start, "end": end, "minCalls": MIN_DAILY_CALLS, "columns": columns, "rows": daily[columns].round(4).values.tolist()}
    # "</" would let a crafted URL in the logs close the <script> tag
    payload = json.dumps(data).replace("</", "<\\/")
    return files(__package__).joinpath("report.html").read_text().replace("__DATA__", payload)
