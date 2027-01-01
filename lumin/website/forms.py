"""What people send with the forms. Nothing in here is trusted until it's checked."""

import re
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from lumin.matching.profile import clean_words
from lumin.schedule import SUNDAY, Frequency, Schedule
from lumin.website.timezones import find_zone

MAX_EMAIL = 254
_NAME = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
_EMAIL = re.compile(
    rf"{_NAME}(\.{_NAME})*@([a-z0-9]([a-z0-9-]{{0,61}}[a-z0-9])?\.)+[a-z][a-z0-9-]{{0,61}}[a-z0-9]"
)

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# What a form says next to the field that needs another look.
BAD_EMAIL = "Check your email address. It should look like name@example.com."
NO_TIMEZONE = "Choose your time zone, so your email arrives in the morning."
NO_FREQUENCY = "Choose how often you want your email."


class WordsForm(BaseModel):
    wants: Annotated[str, AfterValidator(clean_words)] = ""
    avoids: Annotated[str, AfterValidator(clean_words)] = ""


class ScheduleForm(BaseModel):
    frequency: str = Frequency.DAILY.value
    weekly_day: str = str(SUNDAY)
    timezone: str = ""
    name: str = ""

    def schedule(self) -> Schedule | None:
        zone = find_zone(self.timezone)
        if zone is None or self.frequency not in list(Frequency):
            return None
        day = int(self.weekly_day) if re.fullmatch("[0-6]", self.weekly_day) else SUNDAY
        return Schedule(Frequency(self.frequency), zone.name, day)

    def problems(self) -> dict[str, str]:
        """What to say, by the name of the field."""
        found = {}
        if self.frequency not in list(Frequency):
            found["frequency"] = NO_FREQUENCY
        if find_zone(self.timezone) is None:
            found["timezone"] = NO_TIMEZONE
        return found


class SignupForm(WordsForm, ScheduleForm):
    email: str = ""
    reading: str = ""  # what Lumin understood, signed
    person: str = Field("", alias="cf-turnstile-response")  # added by the bot check

    @property
    def address(self) -> str | None:
        email = self.email.strip().lower()
        return email if len(email) <= MAX_EMAIL and _EMAIL.fullmatch(email) else None

    def problems(self) -> dict[str, str]:
        found = super().problems()
        return found if self.address else {"email": BAD_EMAIL} | found


class SettingsForm(WordsForm, ScheduleForm):
    # Unticking something that Lumin misunderstood takes it out of `kept`.
    shown: list[str] = []
    kept: list[str] = []
    big_news: bool = False
    trends: bool = False
