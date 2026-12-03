"""通用时间转换。

本模块不读取配置，调用方显式提供时区偏移，避免业务模块互相依赖
内部实现。
"""

from __future__ import annotations

import datetime


def convert_to_local_timezone(
    utc_dt: datetime.datetime, offset_hours: int | float
) -> datetime.datetime:
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=datetime.timezone.utc)
    target = datetime.timezone(datetime.timedelta(hours=offset_hours))
    return utc_dt.astimezone(target)
