"""Scale a recipe from the servings it was written for to the guests you have."""


def scale(ingredients: dict, from_servings: int, to_servings: int) -> dict:
    """Multiply every quantity by to_servings / from_servings."""
    factor = to_servings / from_servings
    return {name: qty * factor for name, qty in ingredients.items()}
