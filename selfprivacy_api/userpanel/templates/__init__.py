import os
from typing import Optional
from datetime import datetime
from fastapi.templating import Jinja2Templates
from pytz import timezone


def format_datetime(
    value: Optional[datetime],
    format="%Y-%m-%d %H:%M:%S",
    tz_str: Optional[str] = None,
):
    if value is None:
        return ""
    if tz_str:
        tz = timezone(tz_str)
        value = value.astimezone(tz)
        return f"{value.strftime(format)} ({tz.zone})"

    return value.strftime(format)


class UserPanelTemplates(Jinja2Templates):
    def TemplateResponse(self, *args, **kwargs):
        response = super().TemplateResponse(*args, **kwargs)
        response.headers["Content-Security-Policy"] = (
            "script-src 'none'; img-src 'self' data:; object-src 'none'; base-uri 'none'"
        )
        return response


templates = UserPanelTemplates(directory=os.path.dirname(__file__))
templates.env.filters["format_datetime"] = format_datetime
