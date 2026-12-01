from pdc.scoring import (RULES_CLASSIC, RULES_DAYS, MatchInfo, SessionInfo, compute)


def votes_for(mid, picks):
    """picks = {user: scelta}"""
    return [(mid, u, c) for u, c in picks.items()]


def test_classico():
    ms = [MatchInfo(1, 1, 1), MatchInfo(2, 1, 2, multi=True), MatchInfo(3, 1, None)]
    v = votes_for(1, {10: 1, 11: 2}) + votes_for(2, {10: 2, 11: 1}) + votes_for(3, {10: 1})
    sc = compute(ms, [SessionInfo(1, RULES_CLASSIC)], v, winner_points=2)
    assert (sc[10].points, sc[10].correct, sc[10].answered) == (3, 2, 2)
    assert (sc[11].points, sc[11].answered) == (0, 2)
    assert not sc[10].sensitivo and not sc[10].nine_dart


def test_giornate_punti_e_sensitivo():
    # partita 1: 1 voto su 5 per il vincitore (20% < 25%) -> Sensitivo
    ms = [MatchInfo(1, 1, 2), MatchInfo(2, 1, 1, kind="180"), MatchInfo(3, 1, 0)]
    v = votes_for(1, {10: 2, 11: 1, 12: 1, 13: 1, 14: 1}) + votes_for(2, {10: 1, 11: 2}) + votes_for(3, {10: 1})
    sc = compute(ms, [SessionInfo(1, RULES_DAYS)], v, winner_points=2)
    assert sc[10].points == 3 + 2 + 1 and sc[10].sensitivo == [1]
    assert sc[11].points == 0 and sc[12].points == 0
    assert sc[10].by_session == {1: 6}
    assert sc[10].answered == 2  # la non disputata non conta


def test_sensitivo_soglia_esatta():
    # 1 su 4 = 25%: non è "meno del 25%"
    ms = [MatchInfo(1, 1, 2)]
    v = votes_for(1, {10: 2, 11: 1, 12: 1, 13: 1})
    assert compute(ms, [SessionInfo(1, RULES_DAYS)], v, 2)[10].points == 3


def test_nine_dart_per_giornata():
    ms = [MatchInfo(i, 1 if i <= 10 else 2, 1) for i in range(1, 13)]
    v = [(i, 10, 1) for i in range(1, 13)] + [(i, 11, 1) for i in range(1, 9)]
    sess = [SessionInfo(1, RULES_DAYS), SessionInfo(2, RULES_DAYS, nine_dart=2)]
    sc = compute(ms, sess, v, 2)
    # 10 giuste nella 1 (>= 9) e 2 nella 2 (soglia 2): due bonus
    assert sc[10].nine_dart == [1, 2]
    assert sc[10].points == 12 * 3 + 2 * 5
    assert sc[11].nine_dart == [] and sc[11].points == 8 * 3


def test_medaglie_solo_giornate_concluse():
    # giornata 1 conclusa: 10 e 11 a pari merito (oro), 12 argento, 13 bronzo, 14 niente (0 punti)
    ms = [MatchInfo(1, 1, 1), MatchInfo(2, 1, 1), MatchInfo(3, 2, 1)]
    v = (votes_for(1, {10: 1, 11: 1, 12: 1, 13: 2, 14: 2}) + votes_for(2, {10: 1, 11: 1, 12: 2, 13: 2, 14: 2})
         + votes_for(3, {10: 1}))
    sess = [SessionInfo(1, RULES_DAYS, complete=True), SessionInfo(2, RULES_DAYS, complete=False)]
    sc = compute(ms, sess, v, 2)
    assert sc[10].medals == [1, 0, 0] and sc[11].medals == [1, 0, 0]
    assert sc[12].medals == [0, 1, 0]
    assert sc[13].medals == [0, 0, 0] and sc[14].medals == [0, 0, 0]
