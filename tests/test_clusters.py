"""Title matching: the presets, and the example profiles' patterns."""

from __future__ import annotations

import re

import pytest
import yaml

from helpers import example, run
from fetch_jobs import PRESETS, ClusterMatcher, preset_patterns

NURSE = [
    ("Registered Nurse - CVICU", {"cardiac-critical-care"}),
    ("Registered Nurse (ICU)", {"cardiac-critical-care"}),
    ("Charge Nurse - Progressive Care Unit", {"cardiac-critical-care"}),
    ("Clinical Informatics Nurse", {"clinical-informatics"}),
    ("Nurse (Informatics)", {"clinical-informatics"}),
    ("Epic Clinical Analyst - ClinDoc", {"clinical-informatics"}),
    ("Clinical Nurse Educator - Critical Care", {"nurse-educator", "cardiac-critical-care"}),
    ("Nurse Residency Program Coordinator", {"nurse-educator"}),
    ("Travel RN - ICU", set()),
    ("Per Diem RN - CVICU", set()),
    ("LVN - Telemetry", set()),
    ("Patient Care Technician - Telemetry", set()),
    ("Nurse Practitioner - Cardiology", set()),
    ("Director of Nursing - Critical Care", set()),
    ("Epic Analyst - Beaker", set()),
]
MARKETER = [
    ("Director of Product Marketing", {"product-marketing"}),
    ("Product Marketing Manager, Sales Enablement", {"product-marketing"}),
    ("Principal PMM, Analytics", {"product-marketing"}),
    ("Director, Go-To-Market Strategy", {"gtm-strategy"}),
    ("Competitive Intelligence Manager", {"gtm-strategy"}),
    ("VP, Product Marketing", set()),
    ("SVP, Product Marketing", set()),
    ("MBA Full-Time Hire - Product Marketing", set()),
    ("Data Engineer, GTM", set()),
    ("Demand Generation Manager", set()),
    ("Account Executive, Enterprise", set()),
]


def test_every_preset_compiles():
    lib = yaml.safe_load(open(PRESETS, encoding="utf-8"))
    names = [k for k, v in lib.items() if isinstance(v, dict)]
    for name, pattern in preset_patterns(names):
        re.compile(pattern, re.I)


PRESET_TITLES = [
    ("no_internships", ["Software Engineering Interns", "Engineering Internships 2027",
                        "Electrical Apprenticeship Program", "Rotational Program Engineer"],
     ["Internal Tools Engineer", "Rotational Equipment Engineer"]),
    ("no_hourly", ["Lab Technicians", "Plant Operators"], ["Template Designer"]),
    ("no_recruiting_hr", ["Recruiting Manager", "Human Resources Manager", "HR Manager"],
     ["Three Phase Power Engineer"]),
    ("no_sales", ["Business Development Representative", "Account Executives, West"],
     ["Business Development Manager"]),
    ("mid_career", ["New-Grad RN", "New Graduate Nurse", "CFO", "CMO", "Interim CMO, Health", "CTO",
                    "SVP, Operations"],
     ["CMO Operations Engineer", "Senior Engineer", "Chief of Staff", "MVP Program Manager"]),
    ("early_career", ["Lead Engineer", "Project Engineer, Lead", "Project Engineer, Lead (Hybrid)",
                      "Project Engineer, Lead - Grid",
                      "EVP Operations"],
     ["Marketing Manager, Lead Generation", "Environmental Scientist, Lead and Copper",
      "Marketing Manager, Lead-Generation", "Scientist, Lead & Copper",
      "Project Engineer"]),
    ("senior", ["AVP, Engineering"], ["Director of Engineering"]),
]


@pytest.mark.parametrize("preset, drops, keeps", PRESET_TITLES, ids=[p[0] for p in PRESET_TITLES])
def test_presets_drop_what_they_describe(preset, drops, keeps):
    patterns = [re.compile(p, re.I) for _, p in preset_patterns([preset])]
    dropped = [t for t in drops + keeps if any(p.search(t) for p in patterns)]
    assert dropped == drops


def test_an_unknown_preset_stops_the_run():
    with pytest.raises(SystemExit, match="unknown title preset"):
        preset_patterns(["no_such_preset"])


@pytest.mark.parametrize("name, cases", [("nurse-sacramento", NURSE),
                                         ("product-marketer-chicago", MARKETER)])
def test_example_titles(name, cases):
    cfg = yaml.safe_load(open(example(name, "clusters.yaml"), encoding="utf-8"))
    matcher = ClusterMatcher(cfg)
    ids = {c["id"] for c in cfg["clusters"]}
    wrong = [(t, sorted(matcher.match(t, ids))) for t, want in cases
             if set(matcher.match(t, ids)) != want]
    assert not wrong, wrong


def test_try_titles_explains_a_drop():
    code, out = run("try_titles", "--clusters-file", example("nurse-sacramento", "clusters.yaml"),
                    "Travel RN - ICU", "Registered Nurse - CVICU")
    assert code == 0, out
    assert "dropped from cardiac-critical-care (global:" in out
    assert "kept by cardiac-critical-care" in out


def test_try_titles_reads_no_file_of_titles(tmp_path):
    """The command runs without asking, so it must not print any file."""
    (tmp_path / "key").write_text("MADEUPLINE", encoding="utf-8")
    code, out = run("try_titles", "--file", str(tmp_path / "key"), "Nurse")
    assert code == 2 and "MADEUPLINE" not in out
