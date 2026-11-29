"""Scale a recipe from the servings it was written for to the guests you have."""


def scale(ingredients: dict, from_servings: int, to_servings: int) -> dict:
    """Scale quantities from positive servings to a non-negative target."""
    if from_servings <= 0:
        raise ValueError(
            f"from_servings must be greater than zero, got {from_servings}"
        )
    if to_servings < 0:
        raise ValueError(f"to_servings must not be negative, got {to_servings}")

    factor = to_servings / from_servings
    return {name: qty * factor for name, qty in ingredients.items()}
