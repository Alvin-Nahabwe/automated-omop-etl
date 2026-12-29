"""Values that read like a person's name or a long number of theirs (omop_agent/lookalike.py)."""

import pytest

from omop_agent.lookalike import birth_date_name, looks_like, mostly_names, place_column


@pytest.mark.parametrize("value", [
    "Zawadi Nyambura", "GRACE ACHIENG", "Otieno, James", "Mary W. Kamau", "Dr Otieno", "Sr. Agnes", "Mwangi Peter K",
    "Fatuma binti Said", "Priya Sharma", "John Smith", "Mrs. O'Brien", "zawadi.nyambura", "Nyambura/Zawadi",
    "Zawadi_Nyambura", "Zawadi Nyambura 34", "Otieno J.", "Mary W.Kamau", "Amina; Hassan", "Zawadi Nyambura (34)",
    "محمد علي", "فاطمة أحمد", "علي كرار", "على كرار", "محمد على",
])
def test_names(value):
    assert looks_like(value) == "name"


@pytest.mark.parametrize("value", [
    "Malaria", "Grace Hospital", "St Mary Health Centre", "Down syndrome", "Bell palsy", "Isolation 9", "OPD",
    "Artemether lumefantrine", "Kisumu", "Victoria ward", "Whipple disease", "Paracetamol 500mg", "Not known", "F",
    "Male", "Haemoglobin", "Grace", "Christian", "Dr", "Blood group", "Rose bengal test", "Abdominal pain",
    "Ferrous sulphate", "Amoxicillin", "Mental health", "Vitamin K", "Lake Victoria", "Rose 34", "I/V", "Q.D.",
    "Grace_Hospital", "Charity ward 3", "b/l", "P.V.", "ملاريا", "مستشفى محمد علي",
    "ألم على البطن", "ضغط على الصدر", "وليد خديج", "هالة الثدي", "على الريق",
])
def test_not_names(value):
    assert looks_like(value) != "name"


@pytest.mark.parametrize("value", ["12345678", "KE-2938 4756", "0712 345 678", "A0012345678", "27-1234567-8"])
def test_long_numbers(value):
    assert looks_like(value) == "number"


@pytest.mark.parametrize("value", ["B54", "2023-04-05", "05/04/2023", "2023-04-05 10:11:12", "123456", "12.5", "5000.123456",
                                   "0.12345678", "20230405", "718-7", "ABCDEFGH1", "+03:00"])
def test_not_long_numbers(value):
    assert looks_like(value) is None


def test_a_column_of_names_is_told_by_a_part_of_them():
    assert mostly_names(["Akoth", "Wanjiru", "Kiptoo", "Zz Qx", "Bbbb"])
    assert mostly_names(["Nakato Sarah", "Mugisha Brian", "Xx Yyyy", "Abc Def", "Kato Paul"])
    assert not mostly_names(["Malaria", "Pneumonia", "Typhoid", "Grace", "Asthma", "Diarrhoea", "Anaemia"])
    assert not mostly_names(["Akoth", "Wanjiru"])  # too few to judge by


@pytest.mark.parametrize("column", ["dob", "date_of_birth", "birth_date", "birthdate", "patient_dob", "DateOfBirth",
                                    "born_on", "tarehe_ya_kuzaliwa", "birthday", "mother_dob", "date_birth"])
def test_birth_date_columns(column):
    assert birth_date_name(column)


@pytest.mark.parametrize("column", ["birth_weight", "place_of_birth", "birth_order", "birth_place", "visit_date",
                                    "year_of_birth", "birth_facility", "adobe", "birth_type"])
def test_other_columns(column):
    assert not birth_date_name(column)


@pytest.mark.parametrize("column", ["village", "home_village", "sub_county", "facility", "villageName", "ward_name", "kijiji"])
def test_place_columns(column):
    assert place_column(column)


@pytest.mark.parametrize("column", ["villager", "patient_name", "forward", "name", "steward"])
def test_columns_that_are_not_places(column):
    assert not place_column(column)


def test_places_named_like_people_are_not_taken_for_people():
    from omop_agent.config import PrivacyConfig
    from omop_agent.privacy import detect_pii

    places = ["Tumaini", "Neema", "Mwangaza", "Upendo", "Baraka", "Amani"]
    assert detect_pii("individuals", "village", places, PrivacyConfig()) is None
    assert "names" in detect_pii("individuals", "jina", places, PrivacyConfig())
    people = ["Grace Achieng", "John Kamau", "Mary Wanjiru", "Peter Otieno", "Akinyi Rose"]
    assert "names" in detect_pii("individuals", "village", people, PrivacyConfig())
