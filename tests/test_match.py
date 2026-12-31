from datetime import date, timedelta

import pytest

from getajob.core.jobs.models import Job
from getajob.core.match.fit import evaluate, matched_skills, plausible, title_match
from getajob.core.match.level import level_fit, title_level, years_wanted
from getajob.core.match.mode import maybe_remote, work_mode
from getajob.core.match.places import covered_by, display_place, location_fit
from getajob.core.search.schema import JobSearch


def search(**fields):
    base = {"id": "s", "name": "s", "request": "r", "roles": ["Data Analyst"]}
    return JobSearch.model_validate(base | fields)


def job(**fields):
    base = {
        "id": 1, "title": "Data Analyst", "company": "Acme", "locations": ["Leeds, UK"],
        "employment_types": [], "description": "Analyse sales data.", "posted_at": date.today(),
    }  # fmt: skip
    return Job(**base | fields)


@pytest.mark.parametrize(
    ("place", "mode", "wanted", "status"),
    [
        ("DL, India", None, ["Delhi, India"], "match"),
        ("New Delhi", None, ["Delhi, India"], "match"),
        ("Bangalore", None, ["Bengaluru, India"], "match"),
        ("Pune, Chennai, Gurugram, India", None, ["Chennai"], "match"),
        ("Bengaluru", None, ["Delhi, India"], "elsewhere"),
        ("San Francisco, CA", None, ["California"], "match"),
        ("Austin, TX", None, ["California"], "elsewhere"),
        ("Toronto, ON", None, ["Canada"], "match"),
        ("US-NYC", None, ["Germany"], "elsewhere"),
        ("München", None, ["Munich, Germany"], "match"),
        ("Remote - USA", None, ["Berlin, Germany"], "elsewhere"),
        ("Remote - Germany", None, ["Berlin, Germany"], "match"),
        ("Remote", None, ["Berlin, Germany"], "match"),
        ("Zone 7 campus", None, ["Berlin, Germany"], "unknown"),
        ("N/A", None, ["Berlin, Germany"], "unknown"),
        ("na", None, ["Berlin, Germany"], "unknown"),
        ("LOCATION", None, ["Berlin, Germany"], "unknown"),
        ("Oslo", "onsite", [], "match"),
    ],
)
def test_locations(place, mode, wanted, status):
    s = search(locations={"values": wanted})
    assert location_fit([place], mode, s).status == status


def test_place_helpers():
    assert display_place("DL, India") == "Delhi, India"
    assert display_place("Leeds, UK") == "Leeds, UK"
    assert covered_by(["France"], ["Lyon"]) and not covered_by(["Lyon"], ["France"])


@pytest.mark.parametrize(
    ("title", "roles", "level"),
    [
        ("Senior Data Analyst", ["Data Analyst"], "senior"),
        ("Staff Software Engineer", ["Software Engineer"], "lead"),
        ("Staff Accountant", ["Accountant"], None),
        ("Product Manager", ["Product Manager"], None),
        ("Senior Product Manager", ["Product Manager"], "senior"),
        ("SDE IV - Engineering", ["SDE"], "senior"),
        ("Engineer II", ["Engineer"], "mid"),
        ("IV Therapy Nurse", ["Nurse"], None),
        ("Lead Generation Executive", ["Marketing"], None),
        ("International Sales", ["Sales"], None),
        ("Finance Intern", ["Accountant"], "student"),
    ],
)
def test_title_levels(title, roles, level):
    assert title_level(title, roles) == level


@pytest.mark.parametrize(
    ("text", "minimum"),
    [
        ("You need 5+ years of professional experience.", 5),
        ("**3-5 years** of relevant experience", 3),
        ("Experience: 2 to 4 years", 2),
        ("5+ years in software or ML engineering", 5),
        ("Vesting takes 4 years in total.", None),
        ("Our company has 25 years of experience in retail.", None),
        ("We offer 4 years of vesting.", None),
        ("Freshers welcome", None),
        ("Four or more years of analytics experience in retail", 4),
        ("7 or more years’ experience in designing systems", 7),
        ("Two to four years of relevant experience", 2),
        ("At least three (3) years of nursing experience", 3),
        ("Open to anyone with up to two years of experience", 0),
        ("Up to 2 years of experience", 0),
        ("We are a ten-year-old firm with experience in retail", None),
        ("One of our clients needs experience in retail", None),
    ],
)
def test_years_from_text(text, minimum):
    demand = years_wanted(None, "Analyst", text)
    assert (demand.minimum if demand else None) == minimum


def test_level_against_the_search():
    entry = search(seniority={"values": ["entry"]})
    assert level_fit(entry, "Analyst", "0-1 years", None).status == "ok"
    assert level_fit(entry, "Analyst", "3+ years", None).status == "stretch"
    assert level_fit(entry, "Analyst (6-10 Years)", None, None).status == "too_senior"
    assert level_fit(entry, "Analyst", None, None).status == "unknown"
    senior = search(seniority={"values": ["senior"]})
    assert level_fit(senior, "Analyst Intern", None, None).status == "too_junior"
    assert level_fit(senior, "Senior Analyst", "6+ years", None).status == "ok"


PAY = {
    "minimum": 40000, "currency": "GBP", "period": "year", "strength": "must",
    "except_locations": ["Leeds, UK"], "except_work_modes": ["remote"],
}  # fmt: skip


@pytest.mark.parametrize(
    ("fields", "blocked", "unknown"),
    [
        ({"salary_max": 30000}, False, False),  # the minimum does not apply in Leeds
        ({"locations": ["York, UK"], "salary_max": 30000}, True, False),
        ({"locations": ["York, UK"], "salary_max": 45000}, False, False),
        ({"locations": ["York, UK"], "salary_max": 4000, "salary_period": "month"}, False, False),
        ({"locations": ["York, UK"]}, False, True),  # unknown pay is labelled, never hidden
        ({"locations": ["York, UK"], "salary_max": 9, "salary_currency": "USD"}, False, True),
        ({"locations": ["York, UK"], "work_mode": "remote", "salary_max": 20000}, False, False),
    ],
)
def test_pay_minimum_that_depends_on_place(fields, blocked, unknown):
    pay = {"salary_currency": "GBP", "salary_period": "year"}
    fit = evaluate(job(**pay | fields), search(salary=PAY), [])
    assert bool(fit.blockers) == blocked
    assert any("pay not stated" in u for u in fit.unknown) == unknown


def test_only_stated_rules_block():
    away = job(locations=["Paris, France"], title="Senior Data Analyst")
    soft = evaluate(away, search(locations={"values": ["UK"]}, seniority={"values": ["entry"]}), [])
    assert not soft.blockers and len(soft.ruled_out) == 2 and not soft.eligible
    firm = evaluate(away, search(locations={"values": ["UK"], "strength": "must"}), [])
    assert firm.blockers
    assert evaluate(job(), search(exclude_companies=["ACME Ltd"]), []).blockers
    assert evaluate(job(), search(exclude_keywords=["sales data"]), []).blockers
    contract = search(employment_types={"values": ["contract"], "strength": "must"})
    assert evaluate(job(employment_types=["full_time"]), contract, []).blockers
    assert "employment type not stated" in evaluate(job(), contract, []).unknown


def test_missing_facts_do_not_lift_a_job():
    skills = ["Excel", "SQL", "R"]
    full = job(description="Excel and SQL and R every day, using Excel, SQL.")
    bare = job(description=None)
    assert evaluate(full, search(), skills).score > evaluate(bare, search(), skills).score
    old = job(posted_at=date.today() - timedelta(90))
    assert any("may be filled" in u for u in evaluate(old, search(), []).unknown)


def test_skills_match_whole_terms():
    found = matched_skills(["C", "C++", "Java", "SQL", "Go"], "C++ and JavaScript, go with sql")
    assert found == ["C++", "SQL"]


def test_plausible_keeps_doubtful_jobs():
    s = search(locations={"values": ["UK"]})
    assert plausible("Junior Data Analyst", ["Leeds, UK"], None, [s])
    assert plausible("Data Analyst", ["Site 4"], None, [s])
    assert not plausible("Data Analyst", ["Paris, France"], None, [s])
    assert not plausible("Legal Counsel", ["Leeds, UK"], None, [s])


def test_sharing_only_a_level_word_is_no_match():
    assert title_match("Digital Marketing Intern", ["Data Intern", "Junior Nurse"]) == 0
    assert title_match("Data Science Intern", ["Data Intern"]) == 1
    assert title_match("Graduate Trainee", ["Graduate Trainee"]) == 1
    assert title_match("Personal Assistant", ["Executive Assistant"]) == 0.5


def test_an_odd_title_does_not_rule_a_job_out():
    assert evaluate(job(title="Insights Associate"), search(), []).eligible


@pytest.mark.parametrize(
    ("text", "mode", "maybe"),
    [
        ("**Work Mode:** Remote", "remote", False),
        ("Work Location: Hybrid remote in Leeds", "hybrid", False),
        ("Work mode: Remote (with occasional office visits)", "hybrid", False),
        ("Work Location: In person", "onsite", False),
        ("Work type: no remote work", None, False),
        ("This role can be remote.", None, True),
        ("Onsite internship (No remote options)", None, False),
        ("Implement remote diagnostics for pumps.", None, False),
    ],
)
def test_work_mode_from_the_advert(text, mode, maybe):
    advert = job(description=f"Intro.\n{text}\nMore.", work_mode=None)
    assert work_mode(advert) == mode
    assert bool(maybe_remote(advert)) == maybe
    assert work_mode(job(description=text, work_mode="onsite")) == "onsite"


def test_a_nearby_town_counts_unless_the_user_was_firm():
    def fit(town, strength):
        wish = {"name": "x", "request": "x", "roles": ["Teacher"]}
        wish["locations"] = {"values": ["Leeds, UK"], "strength": strength}
        return location_fit([town], None, JobSearch.model_validate(wish)).status

    assert fit("Bradford, ENG, UK", "prefer") == "match"
    assert fit("Bradford, ENG, UK", "must") == "elsewhere"
    assert fit("London, UK", "prefer") == "elsewhere"


def test_an_area_is_its_city_and_the_towns_around_it():
    def status(job_place, wanted="Delhi NCR, India", strength="prefer"):
        wish = search(locations={"values": [wanted], "strength": strength})
        return location_fit([job_place], None, wish).status

    for strength in ("prefer", "must"):
        assert status("Gurugram, India", strength=strength) == "match"
        assert status("Chennai, India", strength=strength) == "elsewhere"
    assert status("Greater Delhi Area", "Delhi, India") == "match"
    assert status("HR, India") == "unknown"  # a state next to Delhi, without the town
    assert status("Oakland, USA", "Bay Area, USA") == "unknown"  # never all of the USA


def test_stated_years_say_more_than_a_word_in_the_title():
    entry = search(seniority={"values": ["entry"]})
    assert level_fit(entry, "Trainer cum Centre Lead", "0-1 years", None).status == "ok"
    assert level_fit(entry, "Team Lead", "0-8 years", None).status == "too_senior"


@pytest.mark.parametrize(
    ("roles", "title", "text", "stays"),
    [
        (["AI Engineer"], "Accounting Intern", "Keep the books. Maintain records.", False),
        (["AI Engineer"], "Intern", "You will train AI models.", True),
        (["Data Scientist", "Data Science Intern"], "Accountant", "Enter data daily.", False),
        (["Data Scientist", "Data Science Intern"], "Associate", "Join our data scientists.", True),
        (["Marketing Manager"], "Growth Hacker", "Own our marketing.", True),
        (["Staff Nurse"], "Ward Night Cover", "We need a nurse.", True),
        (["Staff Nurse"], "Barista", "Make coffee.", False),
        (["Intern"], "Barista", "Make coffee.", True),
        (["AI Engineer"], "Barista", None, True),
    ],
)
def test_an_advert_silent_on_the_field_is_ruled_out(roles, title, text, stays):
    fit = evaluate(job(title=title, description=text), search(roles=roles), [])
    assert fit.eligible == stays


def test_an_advert_naming_the_users_skills_is_never_other_work():
    advert = job(title="Developer", description="Python, SQL and Docker.")
    wish = search(roles=["AI Engineer"])
    assert not evaluate(advert, wish, ["Python", "SQL"]).eligible
    assert evaluate(advert, wish, ["Python", "SQL", "Docker"]).eligible


def test_places_can_differ_by_type_of_job():
    wish = search(
        locations={"values": ["Leeds, UK", "Lyon, France"], "strength": "must"},
        places_by_type=[{"types": ["internship"], "values": ["Leeds, UK"]}],
    )

    def fits(place, title="Data Analyst", **more):
        return evaluate(job(title=title, locations=[place], **more), wish, []).eligible

    assert fits("Lyon, France") and fits("Leeds, UK", "Data Analyst Intern")
    assert not fits("Lyon, France", "Data Analyst Intern")
    # A board's "full-time" does not undo a title, but a mixed offer is not only an internship.
    assert not fits("Lyon, France", "Data Analyst Intern", employment_types=["full_time"])
    assert not fits("Lyon, France", employment_types=["internship"])
    assert fits("Lyon, France", employment_types=["internship", "full_time"])
    assert fits("Bristol, UK", "Data Analyst Intern", work_mode="remote")
    assert not plausible("Data Analyst Intern", ["Lyon, France"], None, [wish])
