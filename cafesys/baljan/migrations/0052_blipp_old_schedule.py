"""Put the dates that used to be in the code of the blipp in the schedule."""

from datetime import date

from django.db import migrations

OLD_SCHEDULE = (
    # theme, first day, last day, repeat
    ("christmas", "2026-12-01", "2026-12-31", "yearly"),
    ("valentine", "2026-02-14", "2026-02-14", "yearly"),
    ("semla", "2026-02-17", "2026-02-17", "easter"),
    ("pi", "2026-03-14", "2026-03-14", "yearly"),
    ("kanelbulle", "2026-10-05", "2026-10-05", "yearly"),
    ("BlippenWrapped", "2026-12-01", "2026-12-03", ""),
    ("styret-vt27", "2026-10-26", "2026-11-06", ""),
    ("kaffekort-på-nätet", "2026-09-28", "2026-10-02", ""),
    ("Lemans2026", "2026-09-23", "2026-09-26", ""),
    ("draget26", "2026-09-18", "2026-09-18", ""),
    ("UK2026", "2026-05-11", "2026-05-12", ""),
    ("UK2026", "2026-05-15", "2026-05-15", ""),
    ("olstopet26", "2026-05-13", "2026-05-13", ""),
    ("flamman2026", "2026-04-13", "2026-04-19", ""),
    ("recruiting", "2026-04-01", "2026-04-03", ""),
    ("easter", "2026-03-31", "2026-03-31", ""),
    ("VSR2026", "2026-02-02", "2026-02-08", ""),
    ("wrapped", "2025-12-14", "2025-12-19", ""),
    ("orange", "2025-11-25", "2025-11-25", ""),
    ("halloween", "2025-10-31", "2025-10-31", ""),
    ("jeblipp", "2025-10-22", "2025-10-22", ""),
    ("hardlabor", "2025-10-13", "2025-10-13", ""),
    ("kaffetsdag", "2025-10-01", "2025-10-01", ""),
    ("LeMans2025", "2025-09-23", "2025-09-23", ""),
    ("kafferepet", "2025-09-19", "2025-09-19", ""),
    ("ölstopet-2025", "2025-05-08", "2025-05-08", ""),
    ("recruiting-ht25", "2025-03-17", "2025-03-30", ""),
    ("dammsug", "2025-03-07", "2025-03-07", ""),
    ("donken", "2025-02-26", "2025-02-26", ""),
    ("VSR2025", "2025-02-04", "2025-02-06", ""),
    ("Skifte2024", "2024-04-29", "2024-04-29", ""),
    ("VSR2024", "2024-03-02", "2024-03-02", ""),
    ("player", "2023-11-24", "2023-11-27", ""),
    ("coffe", "2023-09-29", "2023-09-29", ""),
    ("chokladboll", "2023-05-11", "2023-05-11", ""),
    ("VSR2023", "2023-02-03", "2023-02-03", ""),
    ("turtle", "2022-02-04", "2022-02-04", ""),
    ("kaffekrok", "2021-11-18", "2021-11-18", ""),
)


def _rows():
    for theme, start, end, repeat in OLD_SCHEDULE:
        yield {
            "theme": theme,
            "start": date.fromisoformat(start),
            "end": date.fromisoformat(end),
            "repeat": repeat,
            "blipp": None,
        }


def forwards(apps, schema_editor):
    Schedule = apps.get_model("baljan", "BlippThemeSchedule")
    for row in _rows():
        if not Schedule.objects.filter(**row).exists():
            Schedule.objects.create(**row)


def backwards(apps, schema_editor):
    Schedule = apps.get_model("baljan", "BlippThemeSchedule")
    for row in _rows():
        Schedule.objects.filter(created_by=None, **row).delete()


class Migration(migrations.Migration):
    dependencies = [("baljan", "0051_blipp_schedule_repeat")]

    operations = [migrations.RunPython(forwards, backwards)]
