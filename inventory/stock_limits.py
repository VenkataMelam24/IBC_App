"""The one rule for a product's stock limits (minimum, reorder point, maximum), in packs.

Used by the product form, the Excel import and anything else that sets them.
"""


def stock_limits_error(minimum, reorder_point, maximum):
    """A message saying what is wrong with these limits, or None if they are fine. Empty is allowed."""
    for value, label in ((minimum, "Minimum stock"), (reorder_point, "Reorder point"), (maximum, "Maximum stock")):
        if value is not None and value < 0:
            return f"{label} cannot be negative."
    if minimum is not None and reorder_point is not None and reorder_point < minimum:
        return "The reorder point should not be below the minimum stock."
    if maximum is not None and any(value is not None and value > maximum for value in (minimum, reorder_point)):
        return "The maximum stock must be at least the minimum and the reorder point."
    return None
