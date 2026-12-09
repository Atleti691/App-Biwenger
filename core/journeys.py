POSTPONED = {101: (1, 2), 106: (6, 5), 206: (6, 9),
             323: (23, 14), 108: (8, 15), 123: (23, 23)}


def included_through(number):
    """League fragments eligible for historical competition cutoffs."""
    independent = {323, 108, 123}
    return [code for code, (_, after) in POSTPONED.items() if after <= number and code not in independent]


def journey_label(number):
    if number in (None, ''):
        return 'Jornada sin asignar'
    try:
        number = int(number)
    except (TypeError, ValueError):
        return f'Jornada {number}'
    if number == 206:
        return 'Jornada 6AP2'
    if number == 323:
        return 'Jornada 23AD'
    if number == 123:
        return 'Jornada 23AP'
    if number == 108:
        return 'Jornada 8AP'
    return f'Jornada {POSTPONED[number][0]}AP' if number in POSTPONED else f'Jornada {number}'


def ordered_journeys():
    result = []
    for number in range(1, 39):
        result.append(number)
        result.extend(code for code, (_, after) in POSTPONED.items() if after == number)
    return result
