from dataclasses import dataclass
from datetime import time


@dataclass(frozen=True)
class Plan:
    code: str = "baseline-panel"
    name: str = "Lifelong Panel"
    amount_cents: int = 14900
    visits_per_year: int = 2

    @property
    def price(self):
        return f"${self.amount_cents // 100}"


PLAN = Plan()


@dataclass(frozen=True)
class DrawCenter:
    name: str
    area: str
    distance: str
    slot_times: tuple[time, ...]


DEFAULT_DRAW_CENTER_CODE = "alder"
DRAW_CENTERS = {
    "alder": DrawCenter("Alder Draw Center", "Alder Quarter", "3.2 mi", (time(9), time(10, 30), time(14))),
    "juniper": DrawCenter("Juniper Draw Center", "Juniper Commons", "5.6 mi", (time(8, 30), time(11), time(15))),
    "harbor": DrawCenter("Harbor Draw Center", "Harbor Row", "8.4 mi", (time(9, 30), time(13), time(15, 30))),
}
DRAW_TIMEZONE = "America/Los_Angeles"
DRAW_PREP = "Bring your appointment confirmation and follow the draw center’s visit instructions."
CONSENT_VERSION = "demo-v1"
CONSENT_TEXT = (
    "I agree to store the fictional details I enter in this local demo "
    "and to create a simulated purchase and lab order."
)
INTAKE_QUESTIONS = {
    "goal": (
        "What brings you to Lifelong?",
        {
            "establish_baseline": "Establish a first baseline",
            "track_changes": "Track changes over time",
            "explore_demo": "Explore the demo",
        },
    ),
    "prior_testing": (
        "Have you done routine bloodwork in the past year?",
        {"yes": "Yes", "no": "No", "unsure": "Not sure"},
    ),
}

TEST_GROUPS = (
    ("heart", "Heart health", "Total cholesterol, LDL, HDL and triglycerides"),
    ("metabolic", "Blood sugar", "Glucose and hemoglobin A1c"),
    ("organ", "Liver & kidney", "ALT, AST, creatinine and eGFR"),
    ("blood", "Blood & iron", "Complete blood count and ferritin"),
    ("thyroid", "Thyroid & nutrients", "TSH and vitamin D"),
)
