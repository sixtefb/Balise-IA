from balise.config import ranking_exclusion_reason


def test_paris_is_excluded_with_reason():
    reason = ranking_exclusion_reason("75056")
    assert reason and "département" in reason


def test_overseas_collectivities_are_excluded():
    for code in ("98735", "98818", "97701", "97801"):  # Papeete, Nouméa, Saint-Barthélemy, Saint-Martin
        assert ranking_exclusion_reason(code)


def test_regular_communes_and_overseas_departments_are_ranked():
    for code in ("27681", "13055", "97411", "97611"):  # Vernon, Marseille, Saint-Denis (Réunion), Mamoudzou
        assert ranking_exclusion_reason(code) is None
