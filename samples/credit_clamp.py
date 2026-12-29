"""공식 일감용 예시 코드. 신용점수 상한이 잘못되어 있습니다."""


def clamp_score(score: int) -> int:
    if score < 0:
        return 0
    if score > 100:
        return 100
    return score
